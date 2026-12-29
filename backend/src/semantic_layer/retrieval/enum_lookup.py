from __future__ import annotations

from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher
from typing import Any, Protocol, runtime_checkable

from sqlglot import exp

from semantic_layer.auth.cls import evaluate_cls_access
from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.ast_guard import ASTGuard
from semantic_layer.compiler.cte_builder import GrainSubPlan, _table_expr_for_node
from semantic_layer.compiler.dialect import (
    BindContext,
    DialectName,
    render_query,
    sqlglot_dialect,
)
from semantic_layer.compiler.join_planner import JoinPathPlanner, JoinPlan, JoinTreeNode
from semantic_layer.compiler.pipeline import CompiledQuery, OutputColumnSpec
from semantic_layer.compiler.rls_injector import RLSInjector
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.domain.ir import DomainIR, EntityIR
from semantic_layer.domain.yaml_schema import DimensionDef
from semantic_layer.execution.executor import (
    AsyncSQLAdapter,
    QueryExecutor,
    QueryTimeoutError,
    ReadOnlyViolation,
)
from semantic_layer.retrieval.model_details import (
    DomainIRResolver,
    raise_validation_error,
    suggest_close_matches,
)
from semantic_layer.retrieval.models import (
    EnumMatchItem,
    LookupDimensionValuesRequest,
    LookupDimensionValuesResponse,
)
from semantic_layer.retrieval.rate_limiter import RateLimiter, RateLimitExceeded
from semantic_layer.retrieval.tokenizer import tokenize_to_list
from semantic_layer.storage.ir_cache import DomainIRCache

_MIN_MATCH_CONFIDENCE = 0.35
_LIVE_FLOOR_CONFIDENCE = 0.5
_CAST_STRING_TYPE: dict[DialectName, str] = {
    "postgresql": "TEXT",
    "mysql": "CHAR",
    "doris": "VARCHAR",
}


@runtime_checkable
class EnumSampleStore(Protocol):
    """Async store returning cached sample values for a semantic dimension."""

    async def get_samples(
        self,
        *,
        domain: str,
        entity: str,
        dimension: str,
    ) -> list[str]: ...


@runtime_checkable
class WarehouseAdapterResolver(Protocol):
    """Resolves a datasource name into ``(adapter, dialect, grants)`` for execution."""

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]: ...


def _score_candidate_strings(keyword: str, candidates: Sequence[str]) -> float:
    kw_norm = keyword.strip().casefold()
    if not kw_norm:
        return 1.0

    kw_tokens = set(tokenize_to_list(keyword))
    best = 0.0
    for raw in candidates:
        cand_norm = raw.strip().casefold()
        if not cand_norm:
            continue
        if cand_norm == kw_norm:
            return 1.0

        score = 0.0
        len_ratio = min(len(kw_norm), len(cand_norm)) / max(len(kw_norm), len(cand_norm))
        if cand_norm.startswith(kw_norm) or kw_norm.startswith(cand_norm):
            score = max(score, 0.90 + 0.05 * len_ratio)
        elif kw_norm in cand_norm or cand_norm in kw_norm:
            score = max(score, 0.80 + 0.08 * len_ratio)

        cand_tokens = set(tokenize_to_list(raw))
        if kw_tokens and cand_tokens:
            overlap = kw_tokens & cand_tokens
            if overlap:
                jaccard = len(overlap) / len(kw_tokens | cand_tokens)
                score = max(score, 0.45 + 0.45 * jaccard)

        seq_ratio = SequenceMatcher(None, kw_norm, cand_norm).ratio()
        score = max(score, 0.75 * seq_ratio)
        best = max(best, score)

    return round(min(1.0, max(0.0, best)), 4)


def _escape_like_pattern(keyword: str) -> str:
    escaped = (
        keyword.strip()
        .casefold()
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"%{escaped}%"


def _extract_row_value(row: dict[str, Any], column_name: str) -> str | None:
    if column_name in row:
        val = row[column_name]
    else:
        lowered = column_name.casefold()
        val = next((v for k, v in row.items() if k.casefold() == lowered), None)
        if val is None and row:
            val = next(iter(row.values()))
    if val is None:
        return None
    text = str(val)
    return text if text != "" else None


class EnumLookupService:
    """Two-tier enum value lookup (dictionary/sample cache + RLS-injected live warehouse)."""

    def __init__(
        self,
        *,
        ir_cache: DomainIRCache,
        sample_store: EnumSampleStore | None = None,
        rate_limiter: RateLimiter | None = None,
        adapter_resolver: WarehouseAdapterResolver | None = None,
        query_executor: QueryExecutor | None = None,
        ast_guard: ASTGuard | None = None,
        rls_injector: RLSInjector | None = None,
    ) -> None:
        self._resolver = DomainIRResolver(ir_cache)
        self._sample_store = sample_store
        self._rate_limiter = rate_limiter
        self._adapter_resolver = adapter_resolver
        self._query_executor = query_executor or QueryExecutor(query_timeout_seconds=3.0)
        self._ast_guard = ast_guard or ASTGuard()
        self._rls_injector = rls_injector or RLSInjector()

    def _resolve_target(
        self,
        request: LookupDimensionValuesRequest,
        caller: CallerContext,
    ) -> tuple[DomainIR, str, EntityIR, DimensionDef]:
        visible_irs = self._resolver.resolve_visible_domains(request.domain, caller)
        if request.domain is None:
            self._resolver.check_qualified_domain_access(request.entity, caller)

        matched_entities: list[tuple[DomainIR, str, EntityIR]] = []
        for ir in visible_irs:
            ent_key = ir.resolve_entity_key(request.entity)
            if ent_key is None:
                continue
            ent = ir.resolve_entity(ent_key)
            if ent is not None:
                matched_entities.append((ir, ent_key, ent))

        if not matched_entities:
            candidates = [
                name
                for ir in visible_irs
                for name in (*ir.entities.keys(), *(f"{ir.domain}.{k}" for k in ir.entities))
            ]
            suggestions = suggest_close_matches(request.entity, candidates)
            raise_validation_error(
                "UNKNOWN_ENTITY",
                f"Entity '{request.entity}' was not found in visible domains.",
                details={"entity": request.entity, "suggested_matches": suggestions},
                suggested_fix=(
                    f"Did you mean: {', '.join(suggestions)}?"
                    if suggestions
                    else "Verify entity names via get_model_details."
                ),
            )

        if len(matched_entities) > 1:
            with_dim = [
                item
                for item in matched_entities
                if (dim := item[2].dimensions.get(request.dimension)) is not None and not dim.hidden
            ]
            if len(with_dim) == 1:
                matched_entities = with_dim
            else:
                domains = sorted({item[0].domain for item in matched_entities})
                raise_validation_error(
                    "UNKNOWN_DOMAIN",
                    f"Entity '{request.entity}' exists in multiple domains ({', '.join(domains)}).",
                    details={"entity": request.entity, "candidate_domains": domains},
                    suggested_fix=f"Specify 'domain' explicitly (one of: {', '.join(domains)}).",
                )

        domain_ir, entity_key, entity_ir = matched_entities[0]
        dim = entity_ir.dimensions.get(request.dimension)
        if dim is None or dim.hidden:
            visible_dim_names = [d.name for d in entity_ir.dimensions.values() if not d.hidden]
            suggestions = suggest_close_matches(request.dimension, visible_dim_names)
            raise_validation_error(
                "UNKNOWN_DIMENSION",
                f"Dimension '{request.dimension}' does not exist on entity '{entity_ir.name}'.",
                details={
                    "entity": entity_ir.name,
                    "dimension": request.dimension,
                    "suggested_matches": suggestions,
                },
                suggested_fix=(
                    f"Did you mean: {', '.join(suggestions)}?"
                    if suggestions
                    else "Inspect accessible dimensions via get_model_details."
                ),
            )
        assert dim is not None
        action, _ = evaluate_cls_access(
            caller,
            sensitivity=dim.sensitivity,
            cls_policy=dim.cls_policy,
        )
        if action != "allow_raw":
            raise_validation_error(
                "FIELD_ACCESS_DENIED",
                f"Dimension value lookup for '{request.dimension}' is disabled by column-level security.",
                http_status=403,
                retryable_by_agent=False,
                suggested_fix="Choose a non-sensitive dimension for value lookup.",
            )
        return domain_ir, entity_key, entity_ir, dim

    async def _tier1_matches(
        self,
        *,
        domain_ir: DomainIR,
        entity: EntityIR,
        dim: DimensionDef,
        keyword: str,
        limit: int,
    ) -> list[EnumMatchItem]:
        has_keyword = bool(keyword.strip())
        by_value: dict[str, EnumMatchItem] = {}

        for code, aliases in dim.enum_mapping.items():
            code_str = str(code)
            alias_list = [str(a) for a in aliases]
            score = (
                _score_candidate_strings(keyword, [code_str, *alias_list])
                if has_keyword
                else 1.0
            )
            if has_keyword and score < _MIN_MATCH_CONFIDENCE:
                continue
            by_value[code_str] = EnumMatchItem(
                value=code_str,
                aliases=alias_list,
                confidence=score,
                source="dictionary",
            )

        if self._sample_store is not None:
            samples = await self._sample_store.get_samples(
                domain=domain_ir.domain,
                entity=entity.name,
                dimension=dim.name,
            )
            for raw_sample in samples:
                sample_val = str(raw_sample)
                if not sample_val or sample_val in by_value:
                    continue
                score = _score_candidate_strings(keyword, [sample_val]) if has_keyword else 0.9
                if has_keyword and score < _MIN_MATCH_CONFIDENCE:
                    continue
                by_value[sample_val] = EnumMatchItem(
                    value=sample_val,
                    aliases=[],
                    confidence=score,
                    source="sample_cache",
                )

        ranked = sorted(by_value.values(), key=lambda item: (-item.confidence, item.value))
        return ranked[:limit]

    def _compile_live_lookup_query(
        self,
        *,
        domain_ir: DomainIR,
        entity_key: str,
        entity_ir: EntityIR,
        dim: DimensionDef,
        keyword: str,
        limit: int,
        dialect: DialectName,
        caller: CallerContext,
    ) -> CompiledQuery:
        root_alias = JoinPathPlanner._make_alias((), root_entity=entity_key)
        root_node = JoinTreeNode(entity_key=entity_key, entity=entity_ir, alias=root_alias)
        join_plan = JoinPlan(root_entity=entity_key, root=root_node)
        grain_plan = GrainSubPlan(entity_key=entity_key, join_plan=join_plan)

        bind_ctx = BindContext()
        injected_plans = self._rls_injector.inject(
            grain_plans=[grain_plan],
            domain_ir=domain_ir,
            bind_ctx=bind_ctx,
            caller_context=caller,
        )
        rls_predicates = list(injected_plans[0].where_predicates)

        vv_ctes: dict[str, exp.Expression] = {}
        from_table = _table_expr_for_node(root_node, vv_ctes, dialect).as_(root_alias)

        col_expr = exp.column(dim.column, table=root_alias)
        cast_type = exp.DataType.build(_CAST_STRING_TYPE[dialect], dialect=sqlglot_dialect(dialect))
        lower_col = exp.Lower(this=exp.cast(col_expr.copy(), cast_type))
        like_expr = exp.Escape(
            this=exp.Like(this=lower_col, expression=bind_ctx.add_param(_escape_like_pattern(keyword))),
            expression=exp.Literal.string("\\"),
        )
        where_predicates: list[exp.Expression] = [
            *rls_predicates,
            exp.Paren(this=like_expr) if rls_predicates else like_expr,
        ]

        query: exp.Select = (
            exp.select(col_expr)
            .distinct()
            .from_(from_table)
            .where(*where_predicates)
            .limit(bind_ctx.add_param(limit))
        )
        for cte_name, cte_ast in vv_ctes.items():
            query = query.with_(cte_name, as_=cte_ast)

        validated_ast = self._ast_guard.validate(query, dialect=dialect)
        sql, bind_params, lineage_sql = render_query(validated_ast, bind_ctx, dialect)

        return CompiledQuery(
            sql=sql,
            bind_params=bind_params,
            lineage_sql=lineage_sql,
            dialect=dialect,
            datasource=domain_ir.datasource,
            effective_limit=limit,
            columns=[
                OutputColumnSpec(
                    name=dim.column,
                    type=dim.type,
                    role="dimension",
                )
            ],
            ast=validated_ast,
        )

    async def _tier2_live_matches(
        self,
        *,
        domain_ir: DomainIR,
        entity_key: str,
        entity_ir: EntityIR,
        dim: DimensionDef,
        keyword: str,
        limit: int,
        caller: CallerContext,
        seen_values: set[str],
    ) -> list[EnumMatchItem]:
        if self._adapter_resolver is None:
            return []

        adapter, dialect, grants = await self._adapter_resolver.resolve_adapter(
            domain_ir.datasource
        )
        try:
            compiled = self._compile_live_lookup_query(
                domain_ir=domain_ir,
                entity_key=entity_key,
                entity_ir=entity_ir,
                dim=dim,
                keyword=keyword,
                limit=limit,
                dialect=dialect,
                caller=caller,
            )

            if self._rate_limiter is not None:
                rate_key = f"{caller.tenant_id}:{domain_ir.datasource}:{caller.user_id}"
                try:
                    await self._rate_limiter.consume(rate_key)
                except RateLimitExceeded as exc:
                    raise_validation_error(
                        "RATE_LIMITED",
                        "Live dimension value lookup rate limit exceeded.",
                        http_status=429,
                        retryable_by_agent=True,
                        details={"retry_after_sec": round(exc.retry_after_sec, 3)},
                        suggested_fix=(
                            f"Wait {exc.retry_after_sec:.1f}s before retrying or use a cached/dictionary value."
                        ),
                    )

            try:
                result = await self._query_executor.execute(compiled, adapter, grants=grants)
            except QueryTimeoutError as exc:
                raise_validation_error(
                    "QUERY_TIMEOUT",
                    "Live dimension value lookup timed out.",
                    http_status=504,
                    retryable_by_agent=True,
                    details={"entity": entity_ir.name, "dimension": dim.name},
                    suggested_fix="Provide a more specific keyword or rely on cached enum values.",
                )
                raise AssertionError("unreachable") from exc
            except ReadOnlyViolation as exc:
                raise_validation_error(
                    "WAREHOUSE_EXECUTION_ERROR",
                    "Datasource credentials failed read-only execution validation.",
                    http_status=502,
                    retryable_by_agent=False,
                    details={"datasource": domain_ir.datasource, "error_type": type(exc).__name__},
                    suggested_fix="Contact an administrator to verify datasource privileges.",
                )
                raise AssertionError("unreachable") from exc
            except DSLValidationError:
                raise
            except Exception as exc:
                raise_validation_error(
                    "WAREHOUSE_EXECUTION_ERROR",
                    "Live dimension value lookup failed due to a warehouse execution error.",
                    http_status=502,
                    retryable_by_agent=True,
                    details={"datasource": domain_ir.datasource, "error_type": type(exc).__name__},
                    suggested_fix="Retry with a narrower keyword or contact an administrator.",
                )
                raise AssertionError("unreachable") from exc
        finally:
            release = getattr(adapter, "release", None)
            if release is not None:
                await release()

        has_keyword = bool(keyword.strip())
        live_items: list[EnumMatchItem] = []
        for row in result.get("rows", ()):
            val = _extract_row_value(row, dim.column)
            if val is None or val in seen_values:
                continue
            seen_values.add(val)
            score = (
                max(_LIVE_FLOOR_CONFIDENCE, _score_candidate_strings(keyword, [val]))
                if has_keyword
                else 0.8
            )
            live_items.append(
                EnumMatchItem(
                    value=val,
                    aliases=[],
                    confidence=score,
                    source="live",
                )
            )
        live_items.sort(key=lambda item: (-item.confidence, item.value))
        return live_items

    async def lookup(
        self,
        request: LookupDimensionValuesRequest,
        caller: CallerContext,
    ) -> LookupDimensionValuesResponse:
        """Resolve dimension values using Tier 1 metadata/samples and opt-in Tier 2 live SQL."""
        domain_ir, entity_key, entity_ir, dim = self._resolve_target(request, caller)

        tier1 = await self._tier1_matches(
            domain_ir=domain_ir,
            entity=entity_ir,
            dim=dim,
            keyword=request.keyword,
            limit=request.limit,
        )

        if not dim.allow_live_lookup or len(tier1) >= request.limit:
            return LookupDimensionValuesResponse(
                entity=request.entity,
                dimension=request.dimension,
                matches=tier1,
            )

        seen_values = {item.value for item in tier1}
        remaining = request.limit - len(tier1)
        live_items = await self._tier2_live_matches(
            domain_ir=domain_ir,
            entity_key=entity_key,
            entity_ir=entity_ir,
            dim=dim,
            keyword=request.keyword,
            limit=request.limit,
            caller=caller,
            seen_values=seen_values,
        )
        merged = [*tier1, *live_items[:remaining]]
        merged.sort(key=lambda item: (-item.confidence, item.value))
        return LookupDimensionValuesResponse(
            entity=request.entity,
            dimension=request.dimension,
            matches=merged[: request.limit],
        )


__all__ = [
    "EnumLookupService",
    "EnumSampleStore",
    "WarehouseAdapterResolver",
]
