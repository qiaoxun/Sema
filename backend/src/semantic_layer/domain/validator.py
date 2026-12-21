from __future__ import annotations

import math
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol

import sqlglot
from pydantic import ValidationError
from sqlglot import exp
from sqlglot.errors import ParseError

from semantic_layer.compiler.ast_guard import validate_virtual_view_sql
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.domain.dsl_schema import DSLValidationError, SemanticQueryDSL
from semantic_layer.domain.dsl_validator import DSLValidator, ValidatedDSL
from semantic_layer.domain.ir import (
    DomainIR,
    EntityIR,
    _canonicalize_entity_ref,
    build_domain_ir,
)
from semantic_layer.domain.yaml_loader import LineIndex, LoadedYAMLBundle, PathKey
from semantic_layer.domain.yaml_schema import (
    DomainBundle,
    EntityDef,
    MetricDef,
    RelationshipDef,
)

Severity = Literal["ERROR", "WARN"]

_AGGREGATE_FUNC_NAMES = frozenset({"SUM", "COUNT", "AVG", "MIN", "MAX", "COUNT_DISTINCT"})
_SCALAR_WHITELIST_FUNCTIONS = frozenset(
    {
        "ABS",
        "CASE",
        "CAST",
        "CEIL",
        "CEILING",
        "COALESCE",
        "CONCAT",
        "DATE_FORMAT",
        "DATE_TRUNC",
        "DAY",
        "EXTRACT",
        "FLOOR",
        "GREATEST",
        "IF",
        "LEAST",
        "LENGTH",
        "LOWER",
        "MONTH",
        "NULLIF",
        "ROUND",
        "SUBSTR",
        "SUBSTRING",
        "TRIM",
        "TRY_CAST",
        "UPPER",
        "YEAR",
    }
)
_ALLOWED_METRIC_FUNCTIONS = _AGGREGATE_FUNC_NAMES | _SCALAR_WHITELIST_FUNCTIONS

PLATFORM_EXPLORATORY_LIMITS: dict[str, int] = {
    "max_range_days": 366,
    "max_aggregations": 50,
    "max_dimensions": 50,
    "max_filters": 100,
    "max_aggregation_filters": 50,
    "max_having": 50,
    "max_join_depth": 8,
    "max_limit": 5_000,
}

_SUBQUERY_NODES = (exp.Select, exp.Subquery, exp.Union, exp.With, exp.Exists, exp.Intersect, exp.Except)
_SAFE_CARDINALITIES = frozenset({"one_to_one", "many_to_one"})
_COMPOSITE_ALLOWED_FUNC_TYPES = (exp.Case, exp.If, exp.Coalesce, exp.Nullif)
_COMPOSITE_ALLOWED_NODE_TYPES = (
    exp.Column,
    exp.Identifier,
    exp.Literal,
    exp.Boolean,
    exp.Null,
    exp.Paren,
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.Neg,
    exp.Case,
    exp.If,
    exp.Coalesce,
    exp.Nullif,
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.And,
    exp.Or,
    exp.Not,
    exp.Is,
    exp.In,
    exp.Between,
    exp.Tuple,
)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """Single static model validation finding (FR-203)."""

    rule_id: str
    severity: Severity
    message: str
    file_path: str | None = None
    line: int | None = None
    asset_id: str | None = None
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "message": self.message,
            "file_path": self.file_path,
            "line": self.line,
            "asset_id": self.asset_id,
            "remediation": self.remediation,
        }


@dataclass(slots=True)
class ValidationResult:
    """Aggregate result of running StaticModelValidator on a domain bundle."""

    valid: bool
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "ERROR"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "WARN"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "issues": [issue.to_dict() for issue in self.issues],
        }


class SchemaSnapshotProvider(Protocol):
    """Provides crawled physical column metadata for datasource tables."""

    def get_table_columns(self, datasource: str, table: str) -> Collection[str] | None: ...


class ImportedDomainProvider(Protocol):
    """Provides compiled DomainIR for active published imported domains."""

    def get_published_domain(self, domain: str) -> DomainIR | None: ...


@dataclass(slots=True)
class _ValidationContext:
    loaded: LoadedYAMLBundle
    bundle: DomainBundle
    schema_provider: SchemaSnapshotProvider | None
    imported_irs: dict[str, DomainIR]
    imports_map: dict[str, str]
    entities_by_name: dict[str, tuple[int, EntityDef]]
    metrics_by_name: dict[str, tuple[int, MetricDef]]
    crawled_columns: dict[str, set[str] | None] = field(default_factory=dict)
    issues: list[ValidationIssue] = field(default_factory=list)
    dialect: DialectName = "postgresql"

    def add_issue(
        self,
        rule_id: str,
        severity: Severity,
        message: str,
        path: PathKey,
        *,
        asset_id: str | None = None,
        remediation: str | None = None,
    ) -> None:
        file_path, line = _locate(self.loaded.line_index, path)
        self.issues.append(
            ValidationIssue(
                rule_id=rule_id,
                severity=severity,
                message=message,
                file_path=file_path,
                line=line,
                asset_id=asset_id,
                remediation=remediation,
            )
        )


def _locate(line_index: LineIndex, path: PathKey) -> tuple[str | None, int | None]:
    try:
        loc = line_index.locate(path)
        return loc.file_path, loc.line
    except KeyError:
        return None, None


def _add_raw_issue(
    issues: list[ValidationIssue],
    line_index: LineIndex,
    rule_id: str,
    message: str,
    path: PathKey,
    *,
    asset_id: str | None = None,
    remediation: str | None = None,
) -> None:
    file_path, line = _locate(line_index, path)
    issues.append(
        ValidationIssue(
            rule_id=rule_id,
            severity="ERROR",
            message=message,
            file_path=file_path,
            line=line,
            asset_id=asset_id,
            remediation=remediation,
        )
    )


def _wrap_loaded(loaded: LoadedYAMLBundle | DomainBundle) -> LoadedYAMLBundle:
    if isinstance(loaded, LoadedYAMLBundle):
        return loaded
    return LoadedYAMLBundle(
        data=loaded.model_dump(mode="python"),
        raw_files={},
        line_index=LineIndex(),
    )


def _lookup_imported_domain(
    provider: ImportedDomainProvider | Mapping[str, DomainIR] | None,
    domain: str,
) -> DomainIR | None:
    if provider is None:
        return None
    if isinstance(provider, Mapping):
        return provider.get(domain)
    return provider.get_published_domain(domain)


def _func_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).upper()
    if isinstance(node, exp.Func):
        return str(node.sql_name()).upper()
    return ""


def _parse_single_sql(sql_text: str) -> exp.Expression:
    statements = [stmt for stmt in sqlglot.parse(sql_text) if stmt is not None]
    if len(statements) != 1:
        raise ParseError("Expected a single SQL expression or statement")
    return statements[0]


def _check_val_001_raw_and_schema(
    loaded: LoadedYAMLBundle,
) -> tuple[DomainBundle | None, list[ValidationIssue]]:
    issues: list[ValidationIssue] = []
    data = loaded.data
    line_index = loaded.line_index

    if isinstance(data, dict):
        # Duplicate imports
        seen_import_aliases: set[str] = set()
        raw_imports = data.get("imports")
        if isinstance(raw_imports, list):
            for idx, item in enumerate(raw_imports):
                if not isinstance(item, dict):
                    continue
                domain_val = item.get("domain")
                alias_val = item.get("alias") or domain_val
                if isinstance(alias_val, str) and alias_val:
                    if alias_val in seen_import_aliases:
                        key = "alias" if item.get("alias") else "domain"
                        _add_raw_issue(
                            issues,
                            line_index,
                            "VAL-001",
                            f"Duplicate import alias or domain '{alias_val}'.",
                            ("imports", idx, key),
                            asset_id=alias_val,
                        )
                    seen_import_aliases.add(alias_val)

        # Duplicate entities and nested dimensions / measures / relationship roles
        seen_entities: set[str] = set()
        raw_entities = data.get("entities")
        if isinstance(raw_entities, list):
            for e_idx, ent in enumerate(raw_entities):
                if not isinstance(ent, dict):
                    continue
                ent_name = ent.get("name")
                if isinstance(ent_name, str) and ent_name:
                    if ent_name in seen_entities:
                        _add_raw_issue(
                            issues,
                            line_index,
                            "VAL-001",
                            f"Duplicate entity name '{ent_name}'.",
                            ("entities", e_idx, "name"),
                            asset_id=ent_name,
                        )
                    seen_entities.add(ent_name)

                seen_dims: set[str] = set()
                raw_dims = ent.get("dimensions")
                if isinstance(raw_dims, list):
                    for d_idx, dim in enumerate(raw_dims):
                        if not isinstance(dim, dict):
                            continue
                        d_name = dim.get("name")
                        if isinstance(d_name, str) and d_name:
                            if d_name in seen_dims:
                                _add_raw_issue(
                                    issues,
                                    line_index,
                                    "VAL-001",
                                    f"Duplicate dimension name '{d_name}' on entity '{ent_name}'.",
                                    ("entities", e_idx, "dimensions", d_idx, "name"),
                                    asset_id=f"{ent_name}.{d_name}",
                                )
                            seen_dims.add(d_name)

                seen_measures: set[str] = set()
                raw_measures = ent.get("measures")
                if isinstance(raw_measures, list):
                    for m_idx, meas in enumerate(raw_measures):
                        if not isinstance(meas, dict):
                            continue
                        m_name = meas.get("name")
                        if isinstance(m_name, str) and m_name:
                            if m_name in seen_measures:
                                _add_raw_issue(
                                    issues,
                                    line_index,
                                    "VAL-001",
                                    f"Duplicate measure name '{m_name}' on entity '{ent_name}'.",
                                    ("entities", e_idx, "measures", m_idx, "name"),
                                    asset_id=f"{ent_name}.{m_name}",
                                )
                            elif m_name in seen_dims:
                                _add_raw_issue(
                                    issues,
                                    line_index,
                                    "VAL-001",
                                    f"Measure '{m_name}' collides with dimension of the same name on entity '{ent_name}'.",
                                    ("entities", e_idx, "measures", m_idx, "name"),
                                    asset_id=f"{ent_name}.{m_name}",
                                )
                            seen_measures.add(m_name)

                seen_roles: set[str] = set()
                raw_rels = ent.get("relationships")
                if isinstance(raw_rels, list):
                    for r_idx, rel in enumerate(raw_rels):
                        if not isinstance(rel, dict):
                            continue
                        r_name = rel.get("name")
                        if isinstance(r_name, str) and r_name:
                            if r_name in seen_roles:
                                _add_raw_issue(
                                    issues,
                                    line_index,
                                    "VAL-001",
                                    f"Duplicate relationship role '{r_name}' on entity '{ent_name}'.",
                                    ("entities", e_idx, "relationships", r_idx, "name"),
                                    asset_id=f"{ent_name}.{r_name}",
                                )
                            seen_roles.add(r_name)

        # Duplicate metrics
        seen_metrics: set[str] = set()
        raw_metrics = data.get("metrics")
        if isinstance(raw_metrics, list):
            for m_idx, met in enumerate(raw_metrics):
                if not isinstance(met, dict):
                    continue
                m_name = met.get("name")
                if isinstance(m_name, str) and m_name:
                    if m_name in seen_metrics:
                        _add_raw_issue(
                            issues,
                            line_index,
                            "VAL-001",
                            f"Duplicate metric name '{m_name}'.",
                            ("metrics", m_idx, "name"),
                            asset_id=m_name,
                        )
                    seen_metrics.add(m_name)

    try:
        bundle = DomainBundle.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            loc = tuple(p for p in err.get("loc", ()) if isinstance(p, (str, int)))
            _add_raw_issue(
                issues,
                line_index,
                "VAL-001",
                f"Schema validation error: {err.get('msg', 'invalid value')}",
                loc,
            )
        return None, issues

    return bundle, issues


def _resolve_imports(
    loaded: LoadedYAMLBundle,
    bundle: DomainBundle,
    import_provider: ImportedDomainProvider | Mapping[str, DomainIR] | None,
    issues: list[ValidationIssue],
) -> tuple[dict[str, DomainIR], dict[str, str]]:
    imported_irs: dict[str, DomainIR] = {}
    imports_map: dict[str, str] = {}

    for idx, imp in enumerate(bundle.imports):
        alias_key = imp.alias or imp.domain
        imports_map[alias_key] = imp.domain
        if imp.domain == bundle.domain:
            _add_raw_issue(
                issues,
                loaded.line_index,
                "VAL-012",
                f"Domain '{bundle.domain}' cannot import itself.",
                ("imports", idx, "domain"),
                asset_id=imp.domain,
            )
            continue

        imp_ir = _lookup_imported_domain(import_provider, imp.domain)
        if imp_ir is None:
            _add_raw_issue(
                issues,
                loaded.line_index,
                "VAL-012",
                f"Imported domain '{imp.domain}' does not exist or has no active published version.",
                ("imports", idx, "domain"),
                asset_id=imp.domain,
                remediation="Publish the imported domain first or remove it from imports.",
            )
            continue

        imported_irs[imp.domain] = imp_ir
        if imp_ir.datasource != bundle.datasource:
            _add_raw_issue(
                issues,
                loaded.line_index,
                "VAL-003",
                (
                    f"Imported domain '{imp.domain}' uses datasource '{imp_ir.datasource}', "
                    f"which mismatches current domain datasource '{bundle.datasource}'."
                ),
                ("imports", idx, "domain"),
                asset_id=imp.domain,
                remediation="All cross-domain imports must share the exact same datasource.",
            )

    return imported_irs, imports_map


def _entity_field_names(entity: EntityDef) -> set[str]:
    fields = {d.name for d in entity.dimensions} | {m.name for m in entity.measures}
    if entity.primary_key.strip():
        fields.add(entity.primary_key.strip())
    return fields


def _entity_ir_field_names(entity: EntityIR) -> set[str]:
    fields = set(entity.dimensions.keys()) | set(entity.measures.keys())
    if entity.primary_key.strip():
        fields.add(entity.primary_key.strip())
    return fields


def _validate_exploratory_policy(ctx: _ValidationContext) -> None:
    policy = ctx.bundle.exploratory_queries
    for limit_name, platform_cap in PLATFORM_EXPLORATORY_LIMITS.items():
        configured = getattr(policy, limit_name)
        if configured is not None and configured > platform_cap:
            ctx.add_issue(
                "VAL-013",
                "ERROR",
                (
                    f"exploratory_queries.{limit_name} must not exceed platform cap "
                    f"{platform_cap} (got {configured})."
                ),
                ("exploratory_queries", limit_name),
                remediation="Use a value at or below the platform cap.",
            )

    for e_idx, entity in enumerate(ctx.bundle.entities):
        field_types = {
            dimension.name: dimension.type for dimension in entity.dimensions
        } | {measure.name: measure.type for measure in entity.measures}
        for f_idx, mandatory_filter in enumerate(entity.exploratory.mandatory_filters):
            path = ("entities", e_idx, "exploratory", "mandatory_filters", f_idx)
            field_type = field_types.get(mandatory_filter.field)
            if field_type is None:
                ctx.add_issue(
                    "VAL-013",
                    "ERROR",
                    (
                        f"Entity '{entity.name}' mandatory filter '{mandatory_filter.name}' "
                        f"references unknown semantic field '{mandatory_filter.field}'."
                    ),
                    (*path, "field"),
                    asset_id=entity.name,
                    remediation="Reference a modeled dimension or measure on the entity.",
                )
                continue
            if not _mandatory_filter_value_is_compatible(
                mandatory_filter.operator, mandatory_filter.value, field_type
            ):
                ctx.add_issue(
                    "VAL-013",
                    "ERROR",
                    (
                        f"Entity '{entity.name}' mandatory filter '{mandatory_filter.name}' "
                        f"has a value incompatible with field '{mandatory_filter.field}' "
                        f"of type '{field_type}'."
                    ),
                    (*path, "value"),
                    asset_id=entity.name,
                    remediation="Use a value and operator compatible with the modeled field type.",
                )


def _mandatory_filter_value_is_compatible(
    operator: str, value: Any, field_type: str
) -> bool:
    if operator in {"is_null", "is_not_null"}:
        return value is None
    if operator == "between":
        return isinstance(value, list) and len(value) == 2 and all(
            _value_matches_field_type(item, field_type) for item in value
        )
    if operator in {"in", "not_in"}:
        return isinstance(value, list) and bool(value) and all(
            _value_matches_field_type(item, field_type) for item in value
        )
    if operator == "like":
        return field_type == "string" and isinstance(value, str)
    return _value_matches_field_type(value, field_type)


def _value_matches_field_type(value: Any, field_type: str) -> bool:
    if field_type == "boolean":
        return isinstance(value, bool)
    if field_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if field_type == "decimal":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if field_type == "string":
        return isinstance(value, str)
    if field_type == "date":
        return _is_valid_iso_date(value)
    if field_type == "datetime":
        return _is_valid_iso_datetime(value)
    if field_type == "timestamptz":
        return _is_valid_iso_timestamptz(value)
    return False


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_valid_iso_datetime(value: Any) -> bool:
    return _parse_iso_datetime(value) is not None


def _is_valid_iso_timestamptz(value: Any) -> bool:
    parsed = _parse_iso_datetime(value)
    return parsed is not None and parsed.tzinfo is not None and parsed.utcoffset() is not None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or ("T" not in value and " " not in value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _validate_entities(ctx: _ValidationContext) -> None:
    for e_idx, entity in enumerate(ctx.bundle.entities):
        phys = entity.physical_source
        crawled: set[str] | None = None
        if phys is not None and phys.table is not None:
            if ctx.schema_provider is None:
                ctx.add_issue(
                    "VAL-004",
                    "WARN",
                    f"No schema snapshot provider configured; skipped physical column check for '{phys.table}'.",
                    ("entities", e_idx, "physical_source", "table"),
                    asset_id=entity.name,
                )
            else:
                raw_cols = ctx.schema_provider.get_table_columns(ctx.bundle.datasource, phys.table)
                if raw_cols is None:
                    ctx.add_issue(
                        "VAL-004",
                        "WARN",
                        f"Table '{phys.table}' on datasource '{ctx.bundle.datasource}' has not been crawled yet.",
                        ("entities", e_idx, "physical_source", "table"),
                        asset_id=entity.name,
                    )
                else:
                    crawled = set(raw_cols)
        ctx.crawled_columns[entity.name] = crawled

        # VAL-002: primary_key presence in entity fields or crawled columns
        pk = entity.primary_key.strip()
        declared_fields = {d.name for d in entity.dimensions} | {m.name for m in entity.measures}
        if not pk or (pk not in declared_fields and (crawled is None or pk not in crawled)):
            ctx.add_issue(
                "VAL-002",
                "ERROR",
                f"Entity '{entity.name}' primary_key '{entity.primary_key}' does not exist in dimensions, measures, or crawled columns.",
                ("entities", e_idx, "primary_key"),
                asset_id=entity.name,
                remediation="Add a matching dimension/measure or ensure primary_key matches a physical column.",
            )

        # VAL-004: physical column checks against crawled snapshot
        if crawled is not None:
            for m_idx, meas in enumerate(entity.measures):
                if meas.column not in crawled:
                    ctx.add_issue(
                        "VAL-004",
                        "ERROR",
                        f"Measure '{meas.name}' column '{meas.column}' not found in '{phys.table}'.",
                        ("entities", e_idx, "measures", m_idx, "column"),
                        asset_id=f"{entity.name}.{meas.name}",
                    )
            for d_idx, dim in enumerate(entity.dimensions):
                if dim.column not in crawled:
                    ctx.add_issue(
                        "VAL-004",
                        "ERROR",
                        f"Dimension '{dim.name}' column '{dim.column}' not found in '{phys.table}'.",
                        ("entities", e_idx, "dimensions", d_idx, "column"),
                        asset_id=f"{entity.name}.{dim.name}",
                    )

        # VAL-005: virtual_view AST read-only check
        if phys is not None and phys.virtual_view is not None:
            _validate_virtual_view(
                ctx,
                e_idx,
                entity,
                phys.virtual_view,
                required_rls_columns={policy.column for policy in entity.rls_policies},
                dialect=ctx.dialect,
            )

        # VAL-010: partition & RLS validity
        _validate_partition_and_rls(ctx, e_idx, entity, crawled)


def _validate_virtual_view(
    ctx: _ValidationContext,
    e_idx: int,
    entity: EntityDef,
    view_sql: str,
    *,
    required_rls_columns: Collection[str] = (),
    dialect: DialectName = "postgresql",
) -> None:
    path: PathKey = ("entities", e_idx, "physical_source", "virtual_view")
    try:
        validate_virtual_view_sql(
            view_sql,
            dialect=dialect,
            required_rls_columns=required_rls_columns,
        )
    except DSLValidationError as exc:
        ctx.add_issue(
            "VAL-010" if exc.error.details.get("violation") == "rls_projection" else "VAL-005",
            "ERROR",
            f"Entity '{entity.name}' virtual_view validation failed: {exc.error.message}",
            path,
            asset_id=entity.name,
            remediation=exc.error.suggested_fix or None,
        )


def _validate_partition_and_rls(
    ctx: _ValidationContext,
    e_idx: int,
    entity: EntityDef,
    crawled: set[str] | None,
) -> None:
    phys = entity.physical_source
    dim_names = {d.name for d in entity.dimensions}
    declared_phys_cols = {d.column for d in entity.dimensions} | {m.column for m in entity.measures}

    if phys is not None and phys.partition is not None:
        part = phys.partition
        if part.max_range_days <= 0:
            ctx.add_issue(
                "VAL-010",
                "ERROR",
                f"Entity '{entity.name}' partition.max_range_days must be > 0 (got {part.max_range_days}).",
                ("entities", e_idx, "physical_source", "partition", "max_range_days"),
                asset_id=entity.name,
            )
        if part.dimension not in dim_names:
            ctx.add_issue(
                "VAL-010",
                "ERROR",
                f"Entity '{entity.name}' partition.dimension '{part.dimension}' does not exist in dimensions.",
                ("entities", e_idx, "physical_source", "partition", "dimension"),
                asset_id=entity.name,
            )
        if part.derived_from is not None and part.derived_from.dimension not in dim_names:
            ctx.add_issue(
                "VAL-010",
                "ERROR",
                (
                    f"Entity '{entity.name}' partition.derived_from.dimension "
                    f"'{part.derived_from.dimension}' does not exist in dimensions."
                ),
                ("entities", e_idx, "physical_source", "partition", "derived_from", "dimension"),
                asset_id=entity.name,
            )
        if part.require_filter:
            if crawled is not None and part.column not in crawled:
                ctx.add_issue(
                    "VAL-010",
                    "ERROR",
                    f"Entity '{entity.name}' partition.column '{part.column}' not found in crawled columns.",
                    ("entities", e_idx, "physical_source", "partition", "column"),
                    asset_id=entity.name,
                )
            elif crawled is None and phys.table is not None and part.column not in declared_phys_cols:
                ctx.add_issue(
                    "VAL-010",
                    "ERROR",
                    f"Entity '{entity.name}' partition.column '{part.column}' is not mapped to any field column.",
                    ("entities", e_idx, "physical_source", "partition", "column"),
                    asset_id=entity.name,
                )

    for r_idx, pol in enumerate(entity.rls_policies):
        if pol.context_key not in {"tenant_id", "user_id", "org_scopes"}:
            ctx.add_issue(
                "VAL-010",
                "ERROR",
                f"RLS policy '{pol.name}' has unsupported context_key '{pol.context_key}'.",
                ("entities", e_idx, "rls_policies", r_idx, "context_key"),
                asset_id=f"{entity.name}.{pol.name}",
            )
        if not pol.column.strip():
            ctx.add_issue(
                "VAL-010",
                "ERROR",
                f"RLS policy '{pol.name}' must specify a non-empty column.",
                ("entities", e_idx, "rls_policies", r_idx, "column"),
                asset_id=f"{entity.name}.{pol.name}",
            )
            continue
        if crawled is not None and pol.column not in crawled:
            ctx.add_issue(
                "VAL-010",
                "ERROR",
                f"RLS policy '{pol.name}' column '{pol.column}' not found in '{phys.table if phys else entity.name}'.",
                ("entities", e_idx, "rls_policies", r_idx, "column"),
                asset_id=f"{entity.name}.{pol.name}",
            )


def _resolve_target_entity_info(
    ctx: _ValidationContext,
    raw_target: str,
) -> tuple[str, str, set[str] | None, bool]:
    """Return (canonical_key, bare_name, crawled_cols, is_cross_domain_resolved)."""
    if "." not in raw_target:
        ent_entry = ctx.entities_by_name.get(raw_target)
        if ent_entry is None:
            return raw_target, raw_target, None, False
        return raw_target, raw_target, ctx.crawled_columns.get(raw_target), True

    if raw_target.count(".") > 1:
        return raw_target, raw_target, None, False

    prefix, sym = raw_target.split(".", 1)
    if prefix == ctx.bundle.domain:
        if sym in ctx.entities_by_name:
            return sym, sym, ctx.crawled_columns.get(sym), True
        return raw_target, sym, None, False

    target_domain = ctx.imports_map.get(prefix)
    if target_domain is None and prefix in ctx.imports_map.values():
        target_domain = prefix
    if target_domain is None:
        return raw_target, sym, None, False

    imp_ir = ctx.imported_irs.get(target_domain)
    if imp_ir is None:
        return f"{target_domain}.{sym}", sym, None, True

    imp_ent = imp_ir.entities.get(sym)
    if imp_ent is None:
        return f"{target_domain}.{sym}", sym, None, False

    target_crawled: set[str] | None = None
    if ctx.schema_provider is not None and imp_ent.physical_source and imp_ent.physical_source.table:
        raw_cols = ctx.schema_provider.get_table_columns(
            imp_ir.datasource, imp_ent.physical_source.table
        )
        if raw_cols is not None:
            target_crawled = set(raw_cols)

    return f"{target_domain}.{sym}", sym, target_crawled, True


def _split_and_conjuncts(node: exp.Expression) -> list[exp.Expression]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _split_and_conjuncts(node.left) + _split_and_conjuncts(node.right)
    return [node]


def _is_constant_literal(node: exp.Expression) -> bool:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.Literal, exp.Boolean, exp.Null)):
        return True
    return isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal)


def _classify_join_column(
    col: exp.Column,
    source_entity: str,
    local_domain: str,
    target_bare: str,
    target_canonical: str,
    raw_target: str,
    rel_name: str,
) -> tuple[Literal["source", "target", "both", "unknown"], str]:
    parts = [p.name for p in col.parts]
    if len(parts) < 2:
        return "unknown", col.name
    qualifier = ".".join(parts[:-1])
    col_name = parts[-1]

    source_quals = {source_entity, f"{local_domain}.{source_entity}"}
    target_quals = {target_bare, target_canonical, raw_target, rel_name}

    is_self = target_canonical == source_entity
    if is_self:
        if qualifier == rel_name and rel_name != source_entity:
            return "target", col_name
        if qualifier in source_quals:
            return "both", col_name
        return "unknown", col_name

    if qualifier in source_quals:
        return "source", col_name
    if qualifier in target_quals:
        return "target", col_name
    return "unknown", col_name


def _validate_relationships(ctx: _ValidationContext) -> None:
    safe_adj: dict[str, list[tuple[str, int, int, str]]] = {}

    for e_idx, entity in enumerate(ctx.bundle.entities):
        seen_defaults: set[str] = set()
        seen_pairs: set[tuple[str, str]] = set()
        src_crawled = ctx.crawled_columns.get(entity.name)

        for r_idx, rel in enumerate(entity.relationships):
            rel_path: PathKey = ("entities", e_idx, "relationships", r_idx)
            target_path: PathKey = (*rel_path, "target_entity")
            join_path: PathKey = (*rel_path, "join_on")

            is_cross_domain = "." in rel.target_entity
            canonical_target, target_bare, tgt_crawled, target_resolved = _resolve_target_entity_info(
                ctx, rel.target_entity
            )
            if not target_resolved:
                rule_id = "VAL-012" if is_cross_domain else "VAL-008"
                ctx.add_issue(
                    rule_id,
                    "ERROR",
                    f"Relationship '{entity.name}.{rel.name}' references unresolvable target_entity '{rel.target_entity}'.",
                    target_path,
                    asset_id=f"{entity.name}.{rel.name}",
                )

            norm_join = " ".join(rel.join_on.split()).lower()
            pair_key = (canonical_target, norm_join)
            if pair_key in seen_pairs:
                ctx.add_issue(
                    "VAL-008",
                    "ERROR",
                    f"Duplicate relationship on '{entity.name}' to '{canonical_target}' with identical join_on.",
                    rel_path,
                    asset_id=f"{entity.name}.{rel.name}",
                )
            seen_pairs.add(pair_key)

            if rel.is_default:
                if canonical_target in seen_defaults:
                    ctx.add_issue(
                        "VAL-008",
                        "ERROR",
                        f"Multiple is_default=true relationships from '{entity.name}' to '{canonical_target}'.",
                        (*rel_path, "is_default"),
                        asset_id=f"{entity.name}.{rel.name}",
                    )
                seen_defaults.add(canonical_target)

            _validate_join_on_ast(
                ctx,
                e_idx,
                r_idx,
                entity,
                rel,
                canonical_target,
                target_bare,
                src_crawled,
                tgt_crawled,
                join_path,
            )

            # VAL-009: self-join and safe-subgraph tracking
            if canonical_target == entity.name:
                if not (rel.exclude_from_auto_path or rel.max_depth is not None):
                    ctx.add_issue(
                        "VAL-009",
                        "ERROR",
                        (
                            f"Self-referencing relationship '{entity.name}.{rel.name}' requires "
                            f"exclude_from_auto_path: true or explicit max_depth."
                        ),
                        rel_path,
                        asset_id=f"{entity.name}.{rel.name}",
                    )
            elif rel.cardinality in _SAFE_CARDINALITIES and not rel.exclude_from_auto_path:
                safe_adj.setdefault(entity.name, []).append(
                    (canonical_target, e_idx, r_idx, rel.name)
                )

    # Include imported safe forward edges for cross-domain cycle checks
    for imp_domain, imp_ir in ctx.imported_irs.items():
        for edge in imp_ir.edges:
            if edge.is_reverse or edge.exclude_from_auto_path:
                continue
            if edge.cardinality not in _SAFE_CARDINALITIES:
                continue
            src = (
                f"{imp_domain}.{edge.source_entity}"
                if edge.source_entity in imp_ir.entities
                else edge.source_entity
            )
            tgt = (
                f"{imp_domain}.{edge.target_entity}"
                if edge.target_entity in imp_ir.entities
                else edge.target_entity
            )
            if src != tgt:
                safe_adj.setdefault(src, []).append((tgt, -1, -1, edge.name))

    _detect_safe_subgraph_cycles(ctx, safe_adj)


def _validate_join_on_ast(
    ctx: _ValidationContext,
    e_idx: int,
    r_idx: int,
    entity: EntityDef,
    rel: RelationshipDef,
    canonical_target: str,
    target_bare: str,
    src_crawled: set[str] | None,
    tgt_crawled: set[str] | None,
    join_path: PathKey,
) -> None:
    try:
        tree = _parse_single_sql(rel.join_on)
    except ParseError as exc:
        ctx.add_issue(
            "VAL-008",
            "ERROR",
            f"Relationship '{entity.name}.{rel.name}' join_on failed SQL parsing: {exc}",
            join_path,
            asset_id=f"{entity.name}.{rel.name}",
        )
        return

    for node in tree.walk():
        if isinstance(node, _SUBQUERY_NODES):
            ctx.add_issue(
                "VAL-008",
                "ERROR",
                f"Relationship '{entity.name}.{rel.name}' join_on cannot contain subqueries.",
                join_path,
                asset_id=f"{entity.name}.{rel.name}",
            )
            return
        if isinstance(node, exp.Or):
            ctx.add_issue(
                "VAL-008",
                "ERROR",
                f"Relationship '{entity.name}.{rel.name}' join_on cannot contain OR predicates.",
                join_path,
                asset_id=f"{entity.name}.{rel.name}",
            )
            return

    equi_count = 0
    for conjunct in _split_and_conjuncts(tree):
        if not isinstance(conjunct, exp.EQ):
            ctx.add_issue(
                "VAL-008",
                "ERROR",
                f"Relationship '{entity.name}.{rel.name}' join_on only supports AND-chained equality predicates.",
                join_path,
                asset_id=f"{entity.name}.{rel.name}",
            )
            return

        lhs, rhs = conjunct.left, conjunct.right
        while isinstance(lhs, exp.Paren):
            lhs = lhs.this
        while isinstance(rhs, exp.Paren):
            rhs = rhs.this

        if isinstance(lhs, exp.Column) and isinstance(rhs, exp.Column):
            side_l, col_l = _classify_join_column(
                lhs, entity.name, ctx.bundle.domain, target_bare, canonical_target, rel.target_entity, rel.name
            )
            side_r, col_r = _classify_join_column(
                rhs, entity.name, ctx.bundle.domain, target_bare, canonical_target, rel.target_entity, rel.name
            )
            valid_pair = (
                (side_l == "source" and side_r == "target")
                or (side_l == "target" and side_r == "source")
                or ("both" in (side_l, side_r) and side_l != "unknown" and side_r != "unknown")
            )
            if not valid_pair:
                ctx.add_issue(
                    "VAL-008",
                    "ERROR",
                    f"Relationship '{entity.name}.{rel.name}' join_on predicate must equate source and target entity columns.",
                    join_path,
                    asset_id=f"{entity.name}.{rel.name}",
                )
                return
            equi_count += 1
            _check_join_column_exists(ctx, entity.name, rel.name, side_l, col_l, src_crawled, tgt_crawled, join_path)
            _check_join_column_exists(ctx, entity.name, rel.name, side_r, col_r, src_crawled, tgt_crawled, join_path)
            continue

        # Optional constant target-side discriminator
        col_node: exp.Column | None = None
        if isinstance(lhs, exp.Column) and _is_constant_literal(rhs):
            col_node = lhs
        elif isinstance(rhs, exp.Column) and _is_constant_literal(lhs):
            col_node = rhs

        if col_node is None:
            ctx.add_issue(
                "VAL-008",
                "ERROR",
                f"Relationship '{entity.name}.{rel.name}' join_on contains invalid predicate '{conjunct.sql()}'.",
                join_path,
                asset_id=f"{entity.name}.{rel.name}",
            )
            return

        side, col_name = _classify_join_column(
            col_node, entity.name, ctx.bundle.domain, target_bare, canonical_target, rel.target_entity, rel.name
        )
        if side not in {"target", "both"}:
            ctx.add_issue(
                "VAL-008",
                "ERROR",
                f"Constant discriminator in join_on for '{entity.name}.{rel.name}' must target '{target_bare}'.",
                join_path,
                asset_id=f"{entity.name}.{rel.name}",
            )
            return
        _check_join_column_exists(ctx, entity.name, rel.name, side, col_name, src_crawled, tgt_crawled, join_path)

    if equi_count == 0:
        ctx.add_issue(
            "VAL-008",
            "ERROR",
            f"Relationship '{entity.name}.{rel.name}' join_on must include at least one source-to-target equi-join.",
            join_path,
            asset_id=f"{entity.name}.{rel.name}",
        )


def _check_join_column_exists(
    ctx: _ValidationContext,
    entity_name: str,
    rel_name: str,
    side: Literal["source", "target", "both", "unknown"],
    col_name: str,
    src_crawled: set[str] | None,
    tgt_crawled: set[str] | None,
    join_path: PathKey,
) -> None:
    if side == "source" and src_crawled is not None and col_name not in src_crawled:
        ctx.add_issue(
            "VAL-004",
            "ERROR",
            f"join_on column '{col_name}' not found in source entity '{entity_name}' physical table.",
            join_path,
            asset_id=f"{entity_name}.{rel_name}",
        )
    elif side == "target" and tgt_crawled is not None and col_name not in tgt_crawled:
        ctx.add_issue(
            "VAL-004",
            "ERROR",
            f"join_on column '{col_name}' not found in target entity physical table for '{entity_name}.{rel_name}'.",
            join_path,
            asset_id=f"{entity_name}.{rel_name}",
        )
    elif side == "both" and src_crawled is not None and col_name not in src_crawled:
        ctx.add_issue(
            "VAL-004",
            "ERROR",
            f"join_on column '{col_name}' not found in self-join entity '{entity_name}' physical table.",
            join_path,
            asset_id=f"{entity_name}.{rel_name}",
        )


def _detect_safe_subgraph_cycles(
    ctx: _ValidationContext,
    safe_adj: dict[str, list[tuple[str, int, int, str]]],
) -> None:
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    reported_edges: set[tuple[int, int]] = set()

    def dfs(node: str) -> None:
        state[node] = 1
        for nxt, e_idx, r_idx, rel_name in safe_adj.get(node, ()):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                if e_idx >= 0 and (e_idx, r_idx) not in reported_edges:
                    reported_edges.add((e_idx, r_idx))
                    ctx.add_issue(
                        "VAL-009",
                        "ERROR",
                        (
                            f"Safe-subgraph (1:1/N:1) cycle detected through relationship "
                            f"'{node}.{rel_name}' -> '{nxt}'."
                        ),
                        ("entities", e_idx, "relationships", r_idx),
                        asset_id=f"{node}.{rel_name}",
                        remediation="Break the cycle by setting exclude_from_auto_path: true on one relationship.",
                    )
            elif nxt_state == 0:
                dfs(nxt)
        state[node] = 2

    for start in list(safe_adj.keys()):
        if state.get(start, 0) == 0:
            dfs(start)


def _resolve_metric_ref(
    ctx: _ValidationContext,
    ref: str,
) -> tuple[bool, bool, str | None]:
    """Return (resolved, is_cross_domain, anchor_entity_name)."""
    if "." not in ref:
        entry = ctx.metrics_by_name.get(ref)
        if entry is None:
            return False, False, None
        return True, False, _resolve_metric_anchor_entity(ctx, entry[1], set())

    if ref.count(".") > 1:
        return False, True, None

    prefix, sym = ref.split(".", 1)
    if prefix == ctx.bundle.domain:
        entry = ctx.metrics_by_name.get(sym)
        if entry is None:
            return False, True, None
        return True, True, _resolve_metric_anchor_entity(ctx, entry[1], set())

    target_domain = ctx.imports_map.get(prefix)
    if target_domain is None and prefix in ctx.imports_map.values():
        target_domain = prefix
    if target_domain is None:
        return False, True, None

    imp_ir = ctx.imported_irs.get(target_domain)
    if imp_ir is None:
        return True, True, None
    imp_met = imp_ir.metrics.get(sym)
    if imp_met is None:
        return False, True, None
    return True, True, f"{target_domain}.{imp_met.entity}" if imp_met.entity else None


def _resolve_metric_anchor_entity(
    ctx: _ValidationContext,
    metric: MetricDef,
    seen: set[str],
) -> str | None:
    if metric.name in seen:
        return None
    seen.add(metric.name)
    if metric.entity is not None:
        return metric.entity
    if metric.base_metric is not None:
        if "." not in metric.base_metric:
            base = ctx.metrics_by_name.get(metric.base_metric)
            if base is not None:
                return _resolve_metric_anchor_entity(ctx, base[1], seen)
        else:
            _, _, anchor = _resolve_metric_ref(ctx, metric.base_metric)
            return anchor
    return None


def _build_reachability_graph(
    ctx: _ValidationContext,
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, set[str]]]:
    """Build directed graph of (target_key, cardinality) edges and entity field map."""
    adj: dict[str, list[tuple[str, str]]] = {}
    fields_by_entity: dict[str, set[str]] = {}

    for entity in ctx.bundle.entities:
        fields_by_entity[entity.name] = _entity_field_names(entity)
        for rel in entity.relationships:
            target = _canonicalize_entity_ref(rel.target_entity, ctx.bundle.domain, ctx.imports_map)
            adj.setdefault(entity.name, []).append((target, rel.cardinality))
            rev_card = {
                "one_to_one": "one_to_one",
                "many_to_one": "one_to_many",
                "one_to_many": "many_to_one",
                "many_to_many": "many_to_many",
            }[rel.cardinality]
            adj.setdefault(target, []).append((entity.name, rev_card))

    for imp_domain, imp_ir in ctx.imported_irs.items():
        for ent_name, ent_ir in imp_ir.entities.items():
            fields_by_entity[f"{imp_domain}.{ent_name}"] = _entity_ir_field_names(ent_ir)
        for edge in imp_ir.edges:
            src = (
                f"{imp_domain}.{edge.source_entity}"
                if edge.source_entity in imp_ir.entities
                else edge.source_entity
            )
            tgt = (
                f"{imp_domain}.{edge.target_entity}"
                if edge.target_entity in imp_ir.entities
                else edge.target_entity
            )
            adj.setdefault(src, []).append((tgt, edge.cardinality))

    return adj, fields_by_entity


def _is_safe_reachable(
    adj: dict[str, list[tuple[str, str]]],
    start: str,
    target: str,
) -> Literal["safe", "unsafe", "unreachable"]:
    if start == target:
        return "safe"

    # BFS over safe edges (1:1, N:1)
    safe_visited = {start}
    q: deque[str] = deque([start])
    while q:
        cur = q.popleft()
        for nxt, card in adj.get(cur, ()):
            if card not in _SAFE_CARDINALITIES:
                continue
            if nxt == target:
                return "safe"
            if nxt not in safe_visited:
                safe_visited.add(nxt)
                q.append(nxt)

    # BFS over all edges to see if target is only reachable via 1:N / M:N
    all_visited = {start}
    q_all: deque[str] = deque([start])
    while q_all:
        cur = q_all.popleft()
        for nxt, _ in adj.get(cur, ()):
            if nxt == target:
                return "unsafe"
            if nxt not in all_visited:
                all_visited.add(nxt)
                q_all.append(nxt)

    return "unreachable"


def _validate_metrics(ctx: _ValidationContext) -> None:
    adj, fields_by_entity = _build_reachability_graph(ctx)
    composite_deps: dict[str, list[str]] = {}
    derived_deps: dict[str, str] = {}

    for m_idx, metric in enumerate(ctx.bundle.metrics):
        if metric.type == "atomic":
            _validate_atomic_or_base_expr(
                ctx,
                m_idx,
                metric,
                metric.entity or "",
                metric.expression or "",
                ("metrics", m_idx, "expression"),
            )
        elif metric.type == "derived":
            anchor_entity: str | None = metric.entity
            if metric.base_expression is not None:
                _validate_atomic_or_base_expr(
                    ctx,
                    m_idx,
                    metric,
                    metric.entity or "",
                    metric.base_expression,
                    ("metrics", m_idx, "base_expression"),
                )
            elif metric.base_metric is not None:
                resolved, is_cross, resolved_anchor = _resolve_metric_ref(ctx, metric.base_metric)
                if not resolved:
                    ctx.add_issue(
                        "VAL-012" if is_cross else "VAL-006",
                        "ERROR",
                        f"Derived metric '{metric.name}' references unknown base_metric '{metric.base_metric}'.",
                        ("metrics", m_idx, "base_metric"),
                        asset_id=metric.name,
                    )
                else:
                    if "." not in metric.base_metric:
                        derived_deps[metric.name] = metric.base_metric
                    anchor_entity = resolved_anchor

            for f_idx, flt_sql in enumerate(metric.filters):
                _validate_derived_filter(
                    ctx,
                    m_idx,
                    f_idx,
                    metric,
                    anchor_entity,
                    flt_sql,
                    adj,
                    fields_by_entity,
                )
        elif metric.type == "composite":
            deps = _validate_composite_expr(ctx, m_idx, metric)
            composite_deps[metric.name] = deps

    # VAL-006: Cycle detection for derived base_metric chains and composite metrics
    _detect_metric_cycles(ctx, derived_deps, composite_deps)


def _validate_atomic_or_base_expr(
    ctx: _ValidationContext,
    m_idx: int,
    metric: MetricDef,
    entity_name: str,
    expr_sql: str,
    expr_path: PathKey,
) -> None:
    ent_entry = ctx.entities_by_name.get(entity_name)
    if ent_entry is None:
        ctx.add_issue(
            "VAL-006",
            "ERROR",
            f"Metric '{metric.name}' references unknown entity '{entity_name}'.",
            ("metrics", m_idx, "entity"),
            asset_id=metric.name,
        )
        return

    entity_def = ent_entry[1]
    allowed_fields = _entity_field_names(entity_def)

    try:
        tree = _parse_single_sql(expr_sql)
    except ParseError as exc:
        ctx.add_issue(
            "VAL-006",
            "ERROR",
            f"Metric '{metric.name}' expression failed SQL parsing: {exc}",
            expr_path,
            asset_id=metric.name,
        )
        return

    has_aggregate = False
    for node in tree.walk():
        if isinstance(node, _SUBQUERY_NODES):
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Metric '{metric.name}' expression cannot contain subqueries.",
                expr_path,
                asset_id=metric.name,
            )
            return
        if isinstance(node, (exp.Anonymous, exp.Func)):
            fname = _func_name(node)
            if fname not in _ALLOWED_METRIC_FUNCTIONS:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Metric '{metric.name}' calls non-whitelisted function '{fname}'.",
                    expr_path,
                    asset_id=metric.name,
                )
                return
            if fname in _AGGREGATE_FUNC_NAMES:
                has_aggregate = True

    for col in tree.find_all(exp.Column):
        parts = [p.name for p in col.parts]
        if len(parts) == 1:
            if parts[0] not in allowed_fields:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Metric '{metric.name}' references unresolved field '{parts[0]}' on entity '{entity_name}'.",
                    expr_path,
                    asset_id=metric.name,
                )
        elif len(parts) == 2:
            if parts[0] != entity_name or parts[1] not in allowed_fields:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Metric '{metric.name}' references unresolved field '{col.sql()}' on entity '{entity_name}'.",
                    expr_path,
                    asset_id=metric.name,
                )
        else:
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Metric '{metric.name}' references unsupported qualified identifier '{col.sql()}'.",
                expr_path,
                asset_id=metric.name,
            )

    if not has_aggregate:
        ctx.add_issue(
            "VAL-007",
            "ERROR",
            f"Metric '{metric.name}' must contain at least one aggregate function (SUM, COUNT, AVG, MIN, MAX, COUNT_DISTINCT).",
            expr_path,
            asset_id=metric.name,
        )


def _validate_derived_filter(
    ctx: _ValidationContext,
    m_idx: int,
    f_idx: int,
    metric: MetricDef,
    anchor_entity: str | None,
    flt_sql: str,
    adj: dict[str, list[tuple[str, str]]],
    fields_by_entity: dict[str, set[str]],
) -> None:
    flt_path: PathKey = ("metrics", m_idx, "filters", f_idx)
    try:
        tree = _parse_single_sql(flt_sql)
    except ParseError as exc:
        ctx.add_issue(
            "VAL-006",
            "ERROR",
            f"Derived metric '{metric.name}' filter failed SQL parsing: {exc}",
            flt_path,
            asset_id=metric.name,
        )
        return

    for node in tree.walk():
        if isinstance(node, _SUBQUERY_NODES):
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Derived metric '{metric.name}' filter cannot contain subqueries.",
                flt_path,
                asset_id=metric.name,
            )
            return
        if isinstance(node, (exp.Anonymous, exp.Func)):
            fname = _func_name(node)
            if fname not in _ALLOWED_METRIC_FUNCTIONS:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Derived metric '{metric.name}' filter calls non-whitelisted function '{fname}'.",
                    flt_path,
                    asset_id=metric.name,
                )
                return

    if anchor_entity is None:
        return

    anchor_fields = fields_by_entity.get(anchor_entity, set())
    anchor_def_entry = ctx.entities_by_name.get(anchor_entity)
    anchor_rels = (
        {rel.name: rel for rel in anchor_def_entry[1].relationships}
        if anchor_def_entry is not None
        else {}
    )

    for col in tree.find_all(exp.Column):
        parts = [p.name for p in col.parts]
        if len(parts) == 1:
            if parts[0] not in anchor_fields:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Derived metric '{metric.name}' filter references unresolved field '{parts[0]}' on '{anchor_entity}'.",
                    flt_path,
                    asset_id=metric.name,
                )
            continue

        field_name = parts[-1]
        prefix = ".".join(parts[:-1])
        if prefix == anchor_entity:
            if field_name not in anchor_fields:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Derived metric '{metric.name}' filter references unresolved field '{col.sql()}'.",
                    flt_path,
                    asset_id=metric.name,
                )
            continue

        # Check direct relationship role name on anchor entity
        if len(parts) == 2 and prefix in anchor_rels:
            rel = anchor_rels[prefix]
            if rel.cardinality not in _SAFE_CARDINALITIES:
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Derived metric '{metric.name}' filter cannot traverse {rel.cardinality} relationship '{prefix}'.",
                    flt_path,
                    asset_id=metric.name,
                )
                continue
            target_key = _canonicalize_entity_ref(rel.target_entity, ctx.bundle.domain, ctx.imports_map)
            if field_name not in fields_by_entity.get(target_key, set()):
                ctx.add_issue(
                    "VAL-006",
                    "ERROR",
                    f"Derived metric '{metric.name}' filter references unresolved field '{col.sql()}'.",
                    flt_path,
                    asset_id=metric.name,
                )
            continue

        # Check target entity reference (bare or domain/alias-qualified)
        target_key = _canonicalize_entity_ref(prefix, ctx.bundle.domain, ctx.imports_map)
        if target_key not in fields_by_entity:
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Derived metric '{metric.name}' filter references unresolved entity/field '{col.sql()}'.",
                flt_path,
                asset_id=metric.name,
            )
            continue

        reach = _is_safe_reachable(adj, anchor_entity, target_key)
        if reach == "unsafe":
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Derived metric '{metric.name}' filter traverses 1:N/M:N relationship to '{target_key}'.",
                flt_path,
                asset_id=metric.name,
            )
        elif reach == "unreachable":
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Derived metric '{metric.name}' filter entity '{target_key}' is not reachable from '{anchor_entity}'.",
                flt_path,
                asset_id=metric.name,
            )
        elif field_name not in fields_by_entity[target_key]:
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Derived metric '{metric.name}' filter references unresolved field '{col.sql()}'.",
                flt_path,
                asset_id=metric.name,
            )


def _validate_composite_expr(
    ctx: _ValidationContext,
    m_idx: int,
    metric: MetricDef,
) -> list[str]:
    expr_path: PathKey = ("metrics", m_idx, "expression")
    deps: list[str] = []

    try:
        tree = _parse_single_sql(metric.expression or "")
    except ParseError as exc:
        ctx.add_issue(
            "VAL-006",
            "ERROR",
            f"Composite metric '{metric.name}' expression failed SQL parsing: {exc}",
            expr_path,
            asset_id=metric.name,
        )
        return deps

    for node in tree.walk():
        if isinstance(node, _SUBQUERY_NODES):
            ctx.add_issue(
                "VAL-006",
                "ERROR",
                f"Composite metric '{metric.name}' expression cannot contain subqueries.",
                expr_path,
                asset_id=metric.name,
            )
            return deps
        if isinstance(node, exp.Anonymous):
            ctx.add_issue(
                "VAL-007",
                "ERROR",
                f"Composite metric '{metric.name}' cannot call unsupported function '{node.name}'.",
                expr_path,
                asset_id=metric.name,
            )
            return deps
        if isinstance(node, exp.Func) and not isinstance(node, _COMPOSITE_ALLOWED_FUNC_TYPES):
            ctx.add_issue(
                "VAL-007",
                "ERROR",
                f"Composite metric '{metric.name}' cannot call unsupported function '{_func_name(node)}'.",
                expr_path,
                asset_id=metric.name,
            )
            return deps
        if not isinstance(node, _COMPOSITE_ALLOWED_NODE_TYPES):
            ctx.add_issue(
                "VAL-007",
                "ERROR",
                f"Composite metric '{metric.name}' uses unsupported operator/expression '{type(node).__name__}'.",
                expr_path,
                asset_id=metric.name,
            )
            return deps

    for col in tree.find_all(exp.Column):
        ref_name = ".".join(p.name for p in col.parts)
        resolved, is_cross, _ = _resolve_metric_ref(ctx, ref_name)
        if not resolved:
            ctx.add_issue(
                "VAL-012" if is_cross else "VAL-006",
                "ERROR",
                f"Composite metric '{metric.name}' references unknown metric '{ref_name}'.",
                expr_path,
                asset_id=metric.name,
            )
        elif "." not in ref_name:
            deps.append(ref_name)

    return deps


def _detect_metric_cycles(
    ctx: _ValidationContext,
    derived_deps: dict[str, str],
    composite_deps: dict[str, list[str]],
) -> None:
    graph: dict[str, list[str]] = {name: [target] for name, target in derived_deps.items()}
    for name, targets in composite_deps.items():
        graph.setdefault(name, []).extend(targets)

    state: dict[str, int] = {}
    reported: set[str] = set()

    def dfs(node: str, stack: list[str]) -> None:
        state[node] = 1
        stack.append(node)
        for dep in graph.get(node, ()):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                cycle_start = stack.index(dep)
                for member in stack[cycle_start:]:
                    if member in reported or member not in ctx.metrics_by_name:
                        continue
                    reported.add(member)
                    m_idx, met_def = ctx.metrics_by_name[member]
                    field_key = "expression" if met_def.type == "composite" else "base_metric"
                    ctx.add_issue(
                        "VAL-006",
                        "ERROR",
                        f"Cyclic metric dependency detected involving '{member}' ({' -> '.join([*stack[cycle_start:], dep])}).",
                        ("metrics", m_idx, field_key),
                        asset_id=member,
                    )
            elif dep_state == 0 and dep in graph:
                dfs(dep, stack)
        stack.pop()
        state[node] = 2

    for metric_name in list(graph.keys()):
        if state.get(metric_name, 0) == 0:
            dfs(metric_name, [])


def _parse_iso_date(value: str) -> date:
    text = value.strip()
    if len(text) == 10:
        return date.fromisoformat(text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).date()


def _has_finite_join_path(domain_ir: DomainIR, start: str, target: str) -> bool:
    if start == target:
        return True
    visited = {start}
    q: deque[str] = deque([start])
    while q:
        cur = q.popleft()
        for edge in domain_ir.edges_from(cur):
            if math.isinf(edge.weight):
                continue
            if edge.target_entity == target:
                return True
            if edge.target_entity not in visited:
                visited.add(edge.target_entity)
                q.append(edge.target_entity)
    return False


def _validate_verified_queries(ctx: _ValidationContext) -> None:
    if not ctx.bundle.verified_queries:
        return

    candidate_ir = build_domain_ir(ctx.bundle, imported_irs=ctx.imported_irs)

    for vq_idx, vq in enumerate(ctx.bundle.verified_queries):
        dsl_path: PathKey = ("verified_queries", vq_idx, "dsl")
        try:
            parsed_dsl = SemanticQueryDSL.model_validate(vq.dsl)
        except ValidationError as exc:
            ctx.add_issue(
                "VAL-011",
                "ERROR",
                f"Verified query '{vq.id}' failed DSL schema validation: {exc.errors()[0].get('msg', exc)}",
                dsl_path,
                asset_id=vq.id,
            )
            continue

        try:
            validated = DSLValidator.validate(parsed_dsl, candidate_ir)
        except DSLValidationError as exc:
            ctx.add_issue(
                "VAL-011",
                "ERROR",
                f"Verified query '{vq.id}' failed semantic validation: {exc.error.message}",
                dsl_path,
                asset_id=vq.id,
                remediation=exc.error.suggested_fix or None,
            )
            continue

        _validate_vq_joins_and_partitions(ctx, vq.id, dsl_path, validated, candidate_ir)


def _validate_vq_joins_and_partitions(
    ctx: _ValidationContext,
    vq_id: str,
    dsl_path: PathKey,
    validated: ValidatedDSL,
    candidate_ir: DomainIR,
) -> None:
    anchor_entities: list[str] = []
    for metric in validated.resolved_metrics.values():
        resolved_ent = _resolve_metric_anchor_entity_ir(candidate_ir, metric, set())
        if resolved_ent is not None and resolved_ent not in anchor_entities:
            anchor_entities.append(resolved_ent)

    referenced_entities: set[str] = set(anchor_entities)
    dim_refs = list(validated.resolved_dimensions.values())
    if validated.time_spec is not None:
        dim_refs.append(validated.time_spec)
    for wf in validated.where_filters:
        if wf.dimension_ref is not None:
            dim_refs.append(wf.dimension_ref)

    for dref in dim_refs:
        referenced_entities.add(dref.entity_key)
        if not anchor_entities:
            continue
        if any(_has_finite_join_path(candidate_ir, anchor, dref.entity_key) for anchor in anchor_entities):
            continue
        ctx.add_issue(
            "VAL-011",
            "ERROR",
            f"Verified query '{vq_id}' dimension '{dref.raw}' on '{dref.entity_key}' has no valid join path from anchor entities.",
            dsl_path,
            asset_id=vq_id,
        )

    for ent_key in referenced_entities:
        ent_ir = candidate_ir.resolve_entity(ent_key)
        if ent_ir is None or ent_ir.physical_source is None or ent_ir.physical_source.partition is None:
            continue
        part = ent_ir.physical_source.partition
        if not part.require_filter:
            continue

        accepted_dims = {part.dimension}
        if part.derived_from is not None:
            accepted_dims.add(part.derived_from.dimension)

        covered = False
        if (
            validated.time_spec is not None
            and validated.time_spec.entity_key == ent_key
            and validated.time_spec.dimension.name in accepted_dims
            and validated.time_spec.date_range is not None
        ):
            covered = True
            start_d = _parse_iso_date(validated.time_spec.date_range[0])
            end_d = _parse_iso_date(validated.time_spec.date_range[1])
            if (end_d - start_d).days > part.max_range_days:
                ctx.add_issue(
                    "VAL-011",
                    "ERROR",
                    f"Verified query '{vq_id}' exceeds partition max_range_days ({part.max_range_days}) on '{ent_key}'.",
                    dsl_path,
                    asset_id=vq_id,
                )
                return

        if not covered:
            for wf in validated.where_filters:
                if (
                    wf.dimension_ref is not None
                    and wf.dimension_ref.entity_key == ent_key
                    and wf.dimension_ref.dimension.name in accepted_dims
                ):
                    covered = True
                    break

        if not covered:
            ctx.add_issue(
                "VAL-011",
                "ERROR",
                f"Verified query '{vq_id}' misses required partition filter on '{ent_key}.{part.dimension}'.",
                dsl_path,
                asset_id=vq_id,
            )


def _resolve_metric_anchor_entity_ir(
    domain_ir: DomainIR,
    metric: Any,
    seen: set[str],
) -> str | None:
    if metric.name in seen:
        return None
    seen.add(metric.name)
    if metric.entity is not None:
        return domain_ir.resolve_entity_key(metric.entity) or metric.entity
    if metric.base_metric is not None:
        base = domain_ir.resolve_metric(metric.base_metric)
        if base is not None:
            return _resolve_metric_anchor_entity_ir(domain_ir, base, seen)
    return None


class StaticModelValidator:
    """FR-203 static model validator executing rules VAL-001 through VAL-012."""

    def validate(
        self,
        loaded: LoadedYAMLBundle | DomainBundle,
        schema_provider: SchemaSnapshotProvider | None = None,
        import_provider: ImportedDomainProvider | Mapping[str, DomainIR] | None = None,
        dialect: DialectName | None = None,
    ) -> ValidationResult:
        """Validate a LoadedYAMLBundle (or DomainBundle) against VAL-001..VAL-012."""
        wrapped = _wrap_loaded(loaded)
        bundle, issues = _check_val_001_raw_and_schema(wrapped)
        if bundle is None:
            return ValidationResult(valid=False, issues=issues)

        imported_irs, imports_map = _resolve_imports(wrapped, bundle, import_provider, issues)

        ctx = _ValidationContext(
            loaded=wrapped,
            bundle=bundle,
            schema_provider=schema_provider,
            imported_irs=imported_irs,
            imports_map=imports_map,
            entities_by_name={e.name: (idx, e) for idx, e in enumerate(bundle.entities)},
            metrics_by_name={m.name: (idx, m) for idx, m in enumerate(bundle.metrics)},
            issues=issues,
            dialect=dialect or "postgresql",
        )

        _validate_entities(ctx)
        _validate_exploratory_policy(ctx)
        _validate_relationships(ctx)
        _validate_metrics(ctx)
        _validate_verified_queries(ctx)

        has_errors = any(issue.severity == "ERROR" for issue in ctx.issues)
        return ValidationResult(valid=not has_errors, issues=ctx.issues)
