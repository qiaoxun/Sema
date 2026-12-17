from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.validator import (
    StaticModelValidator,
    ValidationIssue,
    ValidationResult,
)
from semantic_layer.domain.yaml_loader import (
    _MERGE_DIRS,
    _MERGE_FILES,
    LineIndex,
    LoadedYAMLBundle,
    PathKey,
    SourceLocation,
    YAMLSyntaxValidationError,
    _construct_with_lines,
    _extract_error_line,
    _LineLoader,
    _merge_list_section,
)
from semantic_layer.domain.yaml_schema import DimensionDef, DomainBundle, EntityDef
from semantic_layer.retrieval.assets import SemanticAssetCard, build_asset_cards
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.retrieval.search import _format_pgvector_literal
from semantic_layer.storage.db import MetadataDB


class PublishError(RuntimeError):
    """Base error raised by ModelPublisher operations."""


class PublishValidationError(PublishError):
    """Raised when bundle validation fails during publish."""

    def __init__(self, validation_result: ValidationResult) -> None:
        self.validation_result = validation_result
        first = validation_result.errors[0] if validation_result.errors else None
        detail = first.message if first is not None else "Model validation failed"
        super().__init__(detail)


class DomainNotFoundError(PublishError, LookupError):
    """Raised when a requested published domain does not exist."""


class PublishDatasourceNotFoundError(PublishError, LookupError):
    """Raised when the bundle's referenced datasource does not exist in metadata DB."""


class PublishResult(BaseModel):
    """Summary returned after a synchronous transactional model publish."""

    model_config = ConfigDict(frozen=True)

    domain: str
    version_id: str
    version_num: int
    checksum_sha256: str
    assets_indexed: int
    warnings: list[str] = Field(default_factory=list)


class DomainSummary(BaseModel):
    """Summary metadata for a registered or published semantic domain."""

    model_config = ConfigDict(frozen=True)

    domain: str
    display_name: str | None = None
    tenant_id: str | None = None
    datasource_id: UUID
    datasource_name: str | None = None
    published_version_id: UUID | None = None
    version_num: int | None = None
    checksum_sha256: str | None = None
    allowed_tenants: list[str] = Field(default_factory=list)
    updated_at: datetime | None = None


class ModelVersionSummary(BaseModel):
    """Version history metadata entry for a semantic domain."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    version_num: int
    status: str
    checksum_sha256: str
    created_by: str
    published_at: datetime | None = None
    created_at: datetime | None = None


def _domain_visible_to_tenant(
    domain_tenant_id: str | None,
    allowed_tenants: Sequence[str],
    tenant_id: str,
) -> bool:
    if domain_tenant_id is not None:
        return domain_tenant_id == tenant_id
    return not allowed_tenants or tenant_id in allowed_tenants


def _normalize_bundle_path(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        raise YAMLSyntaxValidationError(raw_path, 1, "Empty file path in YAML bundle.")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        raise YAMLSyntaxValidationError(
            raw_path, 1, f"Invalid relative path in YAML bundle: {raw_path!r}"
        )
    return posix.as_posix()


def _parse_yaml_text(
    file_path: str, text: str
) -> tuple[dict[str, Any], dict[PathKey, SourceLocation]]:
    locations: dict[PathKey, SourceLocation] = {}
    loader = _LineLoader(text)
    try:
        root_node = loader.get_single_node()
        if root_node is None:
            locations[()] = SourceLocation(file_path, 1)
            return {}, locations
        if not isinstance(root_node, yaml.MappingNode):
            raise YAMLSyntaxValidationError(
                file_path,
                root_node.start_mark.line + 1,
                "Top-level YAML document must be a mapping.",
            )
        data = _construct_with_lines(loader, root_node, file_path, (), locations)
        return data, locations
    except yaml.YAMLError as exc:
        line = _extract_error_line(exc, text)
        raise YAMLSyntaxValidationError(file_path, line, str(exc)) from exc
    finally:
        loader.dispose()


def _load_yaml_files(files: Mapping[str, str]) -> LoadedYAMLBundle:
    if not files:
        raise YAMLSyntaxValidationError("<bundle>", 1, "YAML bundle must contain at least one file.")

    normalized: dict[str, str] = {}
    for raw_path, content in files.items():
        norm_path = _normalize_bundle_path(raw_path)
        normalized[norm_path] = content

    if len(normalized) == 1 and "domain.yaml" not in normalized:
        only_path, only_text = next(iter(normalized.items()))
        data, locations = _parse_yaml_text(only_path, only_text)
        return LoadedYAMLBundle(
            data=data,
            raw_files={only_path: only_text},
            line_index=LineIndex(locations),
        )

    if "domain.yaml" not in normalized:
        raise YAMLSyntaxValidationError(
            "domain.yaml", 1, "Missing required domain.yaml in multi-file bundle."
        )

    merged_data, merged_locations = _parse_yaml_text("domain.yaml", normalized["domain.yaml"])
    raw_files: dict[str, str] = {"domain.yaml": normalized["domain.yaml"]}

    for subdir_name, section in _MERGE_DIRS:
        prefix = f"{subdir_name}/"
        part_paths = sorted(
            path
            for path in normalized
            if path.startswith(prefix)
            and "/" not in path[len(prefix) :]
            and path.endswith(".yaml")
        )
        for part_path in part_paths:
            part_text = normalized[part_path]
            part_data, part_locations = _parse_yaml_text(part_path, part_text)
            raw_files[part_path] = part_text
            _merge_list_section(
                merged_data, merged_locations, part_data, part_locations, section
            )

    for filename, section in _MERGE_FILES:
        if filename not in normalized:
            continue
        part_text = normalized[filename]
        part_data, part_locations = _parse_yaml_text(filename, part_text)
        raw_files[filename] = part_text
        _merge_list_section(
            merged_data, merged_locations, part_data, part_locations, section
        )

    return LoadedYAMLBundle(
        data=merged_data,
        raw_files=raw_files,
        line_index=LineIndex(merged_locations),
    )


def _extract_dim_enum_values(dim: DimensionDef) -> list[str]:
    values: list[str] = [
        str(key).strip()
        for key in dim.enum_mapping
        if key is not None and str(key).strip()
    ]
    for attr in ("enum_values", "sample_values", "samples"):
        extra = getattr(dim, attr, None)
        if isinstance(extra, (list, tuple)):
            for item in extra:
                if item is not None and str(item).strip():
                    values.append(str(item).strip())
    return list(dict.fromkeys(values))


def _enrich_cards_with_enum_values(
    cards: Sequence[SemanticAssetCard],
    bundle: DomainBundle,
) -> list[SemanticAssetCard]:
    entities_by_name: dict[str, EntityDef] = {ent.name: ent for ent in bundle.entities}
    enriched: list[SemanticAssetCard] = []

    for card in cards:
        if card.asset_type != "entity":
            enriched.append(card)
            continue

        entity_def = entities_by_name.get(card.asset_name)
        if entity_def is None:
            enriched.append(card)
            continue

        dims_by_name = {dim.name: dim for dim in entity_def.dimensions}
        meta = dict(card.metadata_json)
        raw_dims = meta.get("dimensions")
        if isinstance(raw_dims, list):
            updated_dims: list[Any] = []
            for item in raw_dims:
                if not isinstance(item, dict):
                    updated_dims.append(item)
                    continue
                dim_copy = dict(item)
                dim_def = dims_by_name.get(str(dim_copy.get("name", "")))
                if dim_def is not None:
                    enum_values = _extract_dim_enum_values(dim_def)
                    if enum_values:
                        dim_copy["enum_values"] = enum_values
                updated_dims.append(dim_copy)
            meta["dimensions"] = updated_dims

        enriched.append(card.model_copy(update={"metadata_json": meta}))

    return enriched


def _compute_bundle_checksum(files: Mapping[str, str]) -> str:
    canonical = json.dumps(
        {str(k): str(v) for k, v in sorted(files.items())},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ModelPublisher:
    """Synchronous transactional publisher compiling DomainIR and indexing semantic assets."""

    def __init__(
        self,
        meta_db: MetadataDB,
        embedding_client: EmbeddingClient | None = None,
        ir_cache_channel: str = "domain_published",
    ) -> None:
        self._db = meta_db
        self._embedding_client = embedding_client
        self._ir_cache_channel = ir_cache_channel

    def _parse_and_validate(
        self, files: Mapping[str, str]
    ) -> tuple[LoadedYAMLBundle | None, ValidationResult]:
        try:
            loaded = _load_yaml_files(files)
        except YAMLSyntaxValidationError as exc:
            issue = ValidationIssue(
                rule_id="VAL-001",
                severity="ERROR",
                message=exc.message,
                file_path=exc.file_path,
                line=exc.line,
            )
            return None, ValidationResult(valid=False, issues=[issue])

        result = StaticModelValidator().validate(loaded)
        return loaded, result

    def validate_bundle(self, files: Mapping[str, str]) -> ValidationResult:
        """Parse an in-memory YAML bundle and run FR-203 static model validation."""
        _, result = self._parse_and_validate(files)
        return result

    async def _compute_card_embeddings(
        self, cards: Sequence[SemanticAssetCard]
    ) -> tuple[list[list[float] | None], list[str]]:
        if not cards:
            return [], []

        if self._embedding_client is None:
            return [None] * len(cards), [
                "EmbeddingClient is not configured; published assets without vector embeddings (lexical fallback active)."
            ]

        texts = [card.search_text or card.asset_name for card in cards]
        warnings: list[str] = []
        try:
            raw_vectors = await self._embedding_client.embed_documents(texts)
        except Exception as exc:  # noqa: BLE001 — publish must degrade to NULL embeddings on embed failure
            warnings.append(
                f"Embedding generation failed ({type(exc).__name__}); published assets with NULL embeddings (lexical fallback active)."
            )
            return [None] * len(cards), warnings

        if len(raw_vectors) != len(cards):
            warnings.append(
                "Embedding count mismatch; published assets with NULL embeddings (lexical fallback active)."
            )
            return [None] * len(cards), warnings

        vectors: list[list[float] | None] = []
        missing_count = 0
        for vec in raw_vectors:
            if vec is None:
                vectors.append(None)
                missing_count += 1
            else:
                vectors.append(list(vec))

        if missing_count:
            warnings.append(
                f"{missing_count} of {len(cards)} semantic asset(s) had no embedding vector; stored NULL embedding (lexical fallback active)."
            )
        return vectors, warnings

    async def publish(
        self,
        domain: str,
        files: Mapping[str, str],
        *,
        created_by: str,
        tenant_id: str | None = None,
        datasource_id: str | UUID | None = None,
    ) -> PublishResult:
        """Validate, compile, embed outside transaction, and atomically publish a domain."""
        loaded, validation = self._parse_and_validate(files)
        if not validation.valid or loaded is None:
            raise PublishValidationError(validation)

        bundle = DomainBundle.model_validate(loaded.data)
        if bundle.domain != domain:
            file_path, line = ("domain.yaml", 1)
            try:
                loc = loaded.line_index.locate(("domain",))
                file_path, line = loc.file_path, loc.line
            except KeyError:
                pass
            mismatch_result = ValidationResult(
                valid=False,
                issues=[
                    *validation.issues,
                    ValidationIssue(
                        rule_id="VAL-001",
                        severity="ERROR",
                        message=(
                            f"Bundle domain '{bundle.domain}' does not match target domain '{domain}'."
                        ),
                        file_path=file_path,
                        line=line,
                        asset_id=bundle.domain,
                    ),
                ],
            )
            raise PublishValidationError(mismatch_result)

        domain_ir = build_domain_ir(bundle)
        cards = _enrich_cards_with_enum_values(build_asset_cards(bundle, domain_ir), bundle)
        embeddings, warnings = await self._compute_card_embeddings(cards)

        checksum_sha256 = _compute_bundle_checksum(files)
        yaml_bundle_json = json.dumps(dict(files), ensure_ascii=False)
        compiled_ir_json = json.dumps(domain_ir.to_dict(), ensure_ascii=False)
        version_id = uuid.uuid4()
        candidate_domain_id = uuid.uuid4()
        explicit_ds_id = (
            datasource_id
            if isinstance(datasource_id, UUID)
            else (UUID(str(datasource_id)) if datasource_id is not None else None)
        )

        async with (
            self._db.pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (domain,))

            if explicit_ds_id is not None:
                ds_id = explicit_ds_id
            else:
                await cur.execute(
                    "SELECT id FROM datasources WHERE name = %s",
                    (bundle.datasource,),
                )
                ds_row = await cur.fetchone()
                if ds_row is None:
                    raise PublishDatasourceNotFoundError(
                        f"Datasource '{bundle.datasource}' not found"
                    )
                ds_id = ds_row[0] if isinstance(ds_row[0], UUID) else UUID(str(ds_row[0]))

            await cur.execute(
                """
                INSERT INTO domains (id, name, tenant_id, display_name, datasource_id)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (name) DO UPDATE SET
                    tenant_id = COALESCE(EXCLUDED.tenant_id, domains.tenant_id),
                    display_name = EXCLUDED.display_name,
                    datasource_id = EXCLUDED.datasource_id,
                    updated_at = now()
                RETURNING id
                """,
                (candidate_domain_id, domain, tenant_id, bundle.display_name, ds_id),
            )
            dom_row = await cur.fetchone()
            assert dom_row is not None
            domain_id = dom_row[0] if isinstance(dom_row[0], UUID) else UUID(str(dom_row[0]))

            await cur.execute(
                """
                SELECT COALESCE(MAX(version_num), 0) + 1
                FROM model_versions
                WHERE domain_id = %s
                """,
                (domain_id,),
            )
            ver_row = await cur.fetchone()
            version_num = int(ver_row[0]) if ver_row is not None else 1

            await cur.execute(
                """
                UPDATE model_versions
                SET status = 'archived'
                WHERE domain_id = %s AND status = 'published'
                """,
                (domain_id,),
            )

            await cur.execute(
                """
                INSERT INTO model_versions (
                    id, domain_id, version_num, status, yaml_bundle, compiled_ir,
                    checksum_sha256, created_by, published_at
                )
                VALUES (%s, %s, %s, 'published', %s::jsonb, %s::jsonb, %s, %s, now())
                """,
                (
                    version_id,
                    domain_id,
                    version_num,
                    yaml_bundle_json,
                    compiled_ir_json,
                    checksum_sha256,
                    created_by,
                ),
            )

            await cur.execute(
                "DELETE FROM semantic_assets WHERE domain_id = %s",
                (domain_id,),
            )

            for card, vec in zip(cards, embeddings, strict=True):
                vec_literal = _format_pgvector_literal(vec) if vec is not None else None
                await cur.execute(
                    """
                    INSERT INTO semantic_assets (
                        id, domain_id, version_id, asset_type, asset_name,
                        metadata_json, search_text, tsv, embedding
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s::jsonb, %s, to_tsvector('simple', %s), %s::vector
                    )
                    """,
                    (
                        uuid.uuid4(),
                        domain_id,
                        version_id,
                        card.asset_type,
                        card.asset_name,
                        json.dumps(card.metadata_json, ensure_ascii=False),
                        card.search_text,
                        card.tokenized_text,
                        vec_literal,
                    ),
                )

            await cur.execute(
                """
                UPDATE domains
                SET published_version_id = %s, updated_at = now()
                WHERE id = %s
                """,
                (version_id, domain_id),
            )

            await cur.execute(
                "SELECT pg_notify(%s, %s)",
                (self._ir_cache_channel, domain),
            )

        return PublishResult(
            domain=domain,
            version_id=str(version_id),
            version_num=version_num,
            checksum_sha256=checksum_sha256,
            assets_indexed=len(cards),
            warnings=warnings,
        )

    async def export_domain(self, domain: str) -> dict[str, Any]:
        """Export the lossless YAML bundle for the currently published domain version."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT d.name, mv.version_num, mv.checksum_sha256, d.tenant_id, mv.yaml_bundle
                FROM domains d
                JOIN model_versions mv ON mv.id = d.published_version_id
                WHERE d.name = %s
                  AND d.published_version_id IS NOT NULL
                """,
                (domain,),
            )
            row = await cur.fetchone()

        if row is None:
            raise DomainNotFoundError(f"Published domain '{domain}' was not found.")

        raw_files = row[4]
        files = json.loads(raw_files) if isinstance(raw_files, str) else dict(raw_files)
        return {
            "domain": str(row[0]),
            "version_num": int(row[1]),
            "checksum_sha256": str(row[2]),
            "tenant_id": row[3],
            "files": files,
        }

    async def list_domains(self, *, tenant_id: str | None = None) -> list[DomainSummary]:
        """List registered domains with published metadata, optionally scoped to a tenant."""
        base_sql = """
        SELECT
            d.name,
            d.display_name,
            d.tenant_id,
            d.datasource_id,
            ds.name AS datasource_name,
            d.published_version_id,
            mv.version_num,
            mv.checksum_sha256,
            mv.compiled_ir,
            d.updated_at
        FROM domains d
        LEFT JOIN datasources ds ON ds.id = d.datasource_id
        LEFT JOIN model_versions mv ON mv.id = d.published_version_id
        """
        if tenant_id is not None:
            sql = (
                base_sql
                + """
                WHERE (
                    d.tenant_id = %s
                    OR (
                        d.tenant_id IS NULL
                        AND (
                            COALESCE(jsonb_array_length(mv.compiled_ir -> 'allowed_tenants'), 0) = 0
                            OR (mv.compiled_ir -> 'allowed_tenants') ? %s
                        )
                    )
                )
                ORDER BY d.name
                """
            )
            params: tuple[Any, ...] = (tenant_id, tenant_id)
        else:
            sql = base_sql + "\nORDER BY d.name\n"
            params = ()

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()

        summaries: list[DomainSummary] = []
        for row in rows:
            compiled_ir = row[8]
            if isinstance(compiled_ir, str):
                compiled_ir = json.loads(compiled_ir)
            raw_allowed = (
                compiled_ir.get("allowed_tenants", ())
                if isinstance(compiled_ir, Mapping)
                else ()
            )
            allowed_tenants = [
                str(item) for item in raw_allowed if isinstance(item, str) and item
            ]
            summary = DomainSummary(
                domain=str(row[0]),
                display_name=row[1],
                tenant_id=row[2],
                datasource_id=row[3] if isinstance(row[3], UUID) else UUID(str(row[3])),
                datasource_name=row[4],
                published_version_id=(
                    row[5]
                    if row[5] is None or isinstance(row[5], UUID)
                    else UUID(str(row[5]))
                ),
                version_num=int(row[6]) if row[6] is not None else None,
                checksum_sha256=row[7],
                allowed_tenants=allowed_tenants,
                updated_at=row[9],
            )
            if tenant_id is not None and not _domain_visible_to_tenant(
                summary.tenant_id, summary.allowed_tenants, tenant_id
            ):
                continue
            summaries.append(summary)
        return summaries

    async def list_versions(self, domain: str) -> list[ModelVersionSummary]:
        """Return version metadata history for a domain ordered newest-first."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM domains WHERE name = %s",
                (domain,),
            )
            dom_row = await cur.fetchone()
            if dom_row is None:
                raise DomainNotFoundError(f"Domain '{domain}' was not found.")
            domain_id = dom_row[0] if isinstance(dom_row[0], UUID) else UUID(str(dom_row[0]))

            await cur.execute(
                """
                SELECT id, version_num, status, checksum_sha256, created_by, published_at, created_at
                FROM model_versions
                WHERE domain_id = %s
                ORDER BY version_num DESC
                """,
                (domain_id,),
            )
            rows = await cur.fetchall()

        return [
            ModelVersionSummary(
                id=row[0] if isinstance(row[0], UUID) else UUID(str(row[0])),
                version_num=int(row[1]),
                status=str(row[2]),
                checksum_sha256=str(row[3]),
                created_by=str(row[4]),
                published_at=row[5],
                created_at=row[6],
            )
            for row in rows
        ]


__all__ = [
    "DomainNotFoundError",
    "DomainSummary",
    "ModelPublisher",
    "ModelVersionSummary",
    "PublishDatasourceNotFoundError",
    "PublishError",
    "PublishResult",
    "PublishValidationError",
]
