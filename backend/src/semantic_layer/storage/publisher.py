from __future__ import annotations

import difflib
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


class DomainTenantForbiddenError(PublishError, PermissionError):
    """Raised when attempting to publish a domain owned by a different tenant."""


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


class ModelVersionDetail(ModelVersionSummary):
    """Full version payload including lossless YAML files and compiled IR."""

    domain: str
    tenant_id: str | None = None
    files: dict[str, str] = Field(default_factory=dict)
    compiled_ir: dict[str, Any] = Field(default_factory=dict)


class ModelDraftResult(BaseModel):
    """Summary returned after saving a draft model version."""

    model_config = ConfigDict(frozen=True)

    domain: str
    version_id: str
    version_num: int
    status: str = "draft"
    checksum_sha256: str
    validation: dict[str, Any]


class SemanticSectionDiff(BaseModel):
    """Added/removed/modified names within one semantic asset section."""

    model_config = ConfigDict(frozen=True)

    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)


class ModelVersionDiff(BaseModel):
    """Unified YAML file diffs and structured semantic diffs between two versions."""

    model_config = ConfigDict(frozen=True)

    domain: str
    from_version: int
    to_version: int
    file_diffs: dict[str, str] = Field(default_factory=dict)
    entities: SemanticSectionDiff = Field(default_factory=SemanticSectionDiff)
    metrics: SemanticSectionDiff = Field(default_factory=SemanticSectionDiff)
    relationships: SemanticSectionDiff = Field(default_factory=SemanticSectionDiff)
    glossary: SemanticSectionDiff = Field(default_factory=SemanticSectionDiff)
    verified_queries: SemanticSectionDiff = Field(default_factory=SemanticSectionDiff)


class VersionNotFoundError(PublishError, LookupError):
    """Raised when a requested model version number does not exist."""


def _diff_mapping_section(
    old_map: Mapping[str, Any], new_map: Mapping[str, Any]
) -> SemanticSectionDiff:
    old_keys = set(old_map.keys())
    new_keys = set(new_map.keys())
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    modified = sorted(
        key
        for key in (old_keys & new_keys)
        if json.dumps(old_map[key], sort_keys=True, default=str)
        != json.dumps(new_map[key], sort_keys=True, default=str)
    )
    return SemanticSectionDiff(added=added, removed=removed, modified=modified)


def _extract_bundle_list_map(
    files: Mapping[str, str], section: str, key_field: str
) -> dict[str, Any]:
    try:
        loaded = _load_yaml_files(files)
    except YAMLSyntaxValidationError:
        return {}
    entries = getattr(loaded.bundle, section, ()) or ()
    result: dict[str, Any] = {}
    for entry in entries:
        data = entry.model_dump(mode="json") if hasattr(entry, "model_dump") else dict(entry)
        k = data.get(key_field)
        if k is not None:
            result[str(k)] = data
    return result


def _extract_relationship_map(compiled_ir: Mapping[str, Any]) -> dict[str, Any]:
    edges = compiled_ir.get("edges") or []
    result: dict[str, Any] = {}
    if isinstance(edges, list):
        for edge in edges:
            if not isinstance(edge, Mapping):
                continue
            if edge.get("is_reverse"):
                continue
            key = f"{edge.get('source_entity', '')}.{edge.get('name', '')}->{edge.get('target_entity', '')}"
            result[key] = edge
    return result


def _domain_visible_to_tenant(
    domain_tenant_id: str | None,
    tenant_id: str,
) -> bool:
    return domain_tenant_id == tenant_id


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

    def update_embedding_client(self, embedding_client: EmbeddingClient | None) -> None:
        """Hot-update the embedding client used when publishing models."""
        self._embedding_client = embedding_client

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

        resolved_tenant = (
            tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else "default"
        )
        domain_ir = build_domain_ir(bundle, tenant_id=resolved_tenant)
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

            await cur.execute(
                "SELECT id, tenant_id FROM domains WHERE name = %s FOR UPDATE",
                (domain,),
            )
            existing_dom = await cur.fetchone()
            if existing_dom is not None:
                existing_tenant = str(existing_dom[1]) if existing_dom[1] else "default"
                if existing_tenant != resolved_tenant:
                    raise DomainTenantForbiddenError(
                        f"Domain '{domain}' belongs to another tenant."
                    )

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
                    display_name = EXCLUDED.display_name,
                    datasource_id = EXCLUDED.datasource_id,
                    updated_at = now()
                RETURNING id
                """,
                (candidate_domain_id, domain, resolved_tenant, bundle.display_name, ds_id),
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
            d.updated_at
        FROM domains d
        LEFT JOIN datasources ds ON ds.id = d.datasource_id
        LEFT JOIN model_versions mv ON mv.id = d.published_version_id
        """
        if tenant_id is not None:
            sql = base_sql + "\nWHERE d.tenant_id = %s\nORDER BY d.name\n"
            params: tuple[Any, ...] = (tenant_id,)
        else:
            sql = base_sql + "\nORDER BY d.name\n"
            params = ()

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()

        summaries: list[DomainSummary] = []
        for row in rows:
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
                updated_at=row[8],
            )
            if tenant_id is not None and not _domain_visible_to_tenant(
                summary.tenant_id, tenant_id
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

    async def get_version(self, domain: str, version_num: int) -> ModelVersionDetail:
        """Fetch full YAML bundle and compiled IR for a specific domain version."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT
                    mv.id, mv.version_num, mv.status, mv.checksum_sha256,
                    mv.created_by, mv.published_at, mv.created_at,
                    mv.yaml_bundle, mv.compiled_ir, d.tenant_id
                FROM domains d
                JOIN model_versions mv ON mv.domain_id = d.id
                WHERE d.name = %s AND mv.version_num = %s
                """,
                (domain, version_num),
            )
            row = await cur.fetchone()

        if row is None:
            raise VersionNotFoundError(
                f"Version {version_num} for domain '{domain}' was not found."
            )

        raw_files = row[7]
        raw_ir = row[8]
        files = json.loads(raw_files) if isinstance(raw_files, str) else dict(raw_files or {})
        compiled_ir = json.loads(raw_ir) if isinstance(raw_ir, str) else dict(raw_ir or {})
        return ModelVersionDetail(
            id=row[0] if isinstance(row[0], UUID) else UUID(str(row[0])),
            domain=domain,
            tenant_id=row[9],
            version_num=int(row[1]),
            status=str(row[2]),
            checksum_sha256=str(row[3]),
            created_by=str(row[4]),
            published_at=row[5],
            created_at=row[6],
            files=files,
            compiled_ir=compiled_ir,
        )

    async def save_draft(
        self,
        domain: str,
        files: Mapping[str, str],
        *,
        created_by: str,
        tenant_id: str | None = None,
        datasource_id: UUID | str | None = None,
    ) -> ModelDraftResult:
        """Persist a draft model version without affecting the active published IR."""
        loaded, validation = self._parse_and_validate(files)
        resolved_tenant = (
            tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else "default"
        )
        compiled_ir_dict: dict[str, Any] = {}
        display_name: str | None = None
        bundle_datasource: str | None = None
        if loaded is not None and validation.valid and loaded.bundle.domain == domain:
            domain_ir = build_domain_ir(loaded.bundle, tenant_id=resolved_tenant)
            compiled_ir_dict = domain_ir.to_dict()
            display_name = loaded.bundle.display_name
            bundle_datasource = loaded.bundle.datasource
        elif loaded is not None:
            display_name = loaded.bundle.display_name
            bundle_datasource = loaded.bundle.datasource

        checksum_sha256 = _compute_bundle_checksum(files)
        yaml_bundle_json = json.dumps(dict(files), ensure_ascii=False)
        compiled_ir_json = json.dumps(compiled_ir_dict, ensure_ascii=False)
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
            await cur.execute(
                "SELECT id, tenant_id, datasource_id FROM domains WHERE name = %s FOR UPDATE",
                (domain,),
            )
            existing_dom = await cur.fetchone()
            if existing_dom is not None:
                existing_tenant = str(existing_dom[1]) if existing_dom[1] else "default"
                if existing_tenant != resolved_tenant:
                    raise DomainTenantForbiddenError(
                        f"Domain '{domain}' belongs to another tenant."
                    )
                domain_id = (
                    existing_dom[0]
                    if isinstance(existing_dom[0], UUID)
                    else UUID(str(existing_dom[0]))
                )
            else:
                if explicit_ds_id is not None:
                    ds_id = explicit_ds_id
                elif bundle_datasource:
                    await cur.execute(
                        "SELECT id FROM datasources WHERE name = %s",
                        (bundle_datasource,),
                    )
                    ds_row = await cur.fetchone()
                    if ds_row is None:
                        raise PublishDatasourceNotFoundError(
                            f"Datasource '{bundle_datasource}' not found"
                        )
                    ds_id = ds_row[0] if isinstance(ds_row[0], UUID) else UUID(str(ds_row[0]))
                else:
                    raise PublishDatasourceNotFoundError(
                        "Datasource is required to create a new draft domain."
                    )
                await cur.execute(
                    """
                    INSERT INTO domains (id, name, tenant_id, display_name, datasource_id)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (candidate_domain_id, domain, resolved_tenant, display_name, ds_id),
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
                INSERT INTO model_versions (
                    id, domain_id, version_num, status, yaml_bundle, compiled_ir,
                    checksum_sha256, created_by, published_at
                )
                VALUES (%s, %s, %s, 'draft', %s::jsonb, %s::jsonb, %s, %s, NULL)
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

        return ModelDraftResult(
            domain=domain,
            version_id=str(version_id),
            version_num=version_num,
            checksum_sha256=checksum_sha256,
            validation=validation.to_dict(),
        )

    async def publish_draft(
        self,
        domain: str,
        version_num: int,
        *,
        created_by: str,
        tenant_id: str | None = None,
    ) -> PublishResult:
        """Validate and publish a stored draft version."""
        detail = await self.get_version(domain, version_num)
        if detail.status != "draft":
            raise PublishError(
                f"Version {version_num} of domain '{domain}' is '{detail.status}', not 'draft'."
            )
        result = await self.publish(
            domain,
            detail.files,
            created_by=created_by,
            tenant_id=tenant_id or detail.tenant_id,
        )
        async with (
            self._db.pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute(
                "UPDATE model_versions SET status = 'archived' WHERE id = %s AND status = 'draft'",
                (detail.id,),
            )
        return result

    async def diff_versions(
        self,
        domain: str,
        from_version: int,
        to_version: int,
    ) -> ModelVersionDiff:
        """Compute unified YAML file diffs and structured semantic diffs."""
        left = await self.get_version(domain, from_version)
        right = await self.get_version(domain, to_version)

        all_paths = sorted(set(left.files.keys()) | set(right.files.keys()))
        file_diffs: dict[str, str] = {}
        for path in all_paths:
            old_text = left.files.get(path, "")
            new_text = right.files.get(path, "")
            if old_text == new_text:
                continue
            diff_lines = list(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"v{from_version}/{path}",
                    tofile=f"v{to_version}/{path}",
                )
            )
            file_diffs[path] = "".join(diff_lines)

        left_entities = dict(left.compiled_ir.get("entities") or {})
        right_entities = dict(right.compiled_ir.get("entities") or {})
        left_metrics = dict(left.compiled_ir.get("metrics") or {})
        right_metrics = dict(right.compiled_ir.get("metrics") or {})

        return ModelVersionDiff(
            domain=domain,
            from_version=from_version,
            to_version=to_version,
            file_diffs=file_diffs,
            entities=_diff_mapping_section(left_entities, right_entities),
            metrics=_diff_mapping_section(left_metrics, right_metrics),
            relationships=_diff_mapping_section(
                _extract_relationship_map(left.compiled_ir),
                _extract_relationship_map(right.compiled_ir),
            ),
            glossary=_diff_mapping_section(
                _extract_bundle_list_map(left.files, "glossary", "term"),
                _extract_bundle_list_map(right.files, "glossary", "term"),
            ),
            verified_queries=_diff_mapping_section(
                _extract_bundle_list_map(left.files, "verified_queries", "question"),
                _extract_bundle_list_map(right.files, "verified_queries", "question"),
            ),
        )

    async def rollback(
        self,
        domain: str,
        target_version_num: int,
        *,
        acted_by: str,
        tenant_id: str | None = None,
    ) -> PublishResult:
        """Atomically promote a prior version to active published state (re-indexing only if needed)."""
        resolved_tenant = (
            tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else "default"
        )
        detail = await self.get_version(domain, target_version_num)
        if detail.status == "draft":
            raise PublishError(
                f"Cannot roll back to draft version {target_version_num}; publish the draft instead."
            )
        if detail.tenant_id and detail.tenant_id != resolved_tenant:
            raise DomainTenantForbiddenError(f"Domain '{domain}' belongs to another tenant.")

        warnings: list[str] = []
        precomputed_cards: list[SemanticAssetCard] | None = None
        precomputed_embeddings: list[list[float] | None] | None = None

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM semantic_assets WHERE version_id = %s",
                (detail.id,),
            )
            cnt_row = await cur.fetchone()
            asset_count = int(cnt_row[0]) if cnt_row is not None else 0

        if asset_count == 0:
            loaded, validation = self._parse_and_validate(detail.files)
            if loaded is None or not validation.valid:
                raise PublishValidationError(validation)
            domain_ir = build_domain_ir(loaded.bundle, tenant_id=detail.tenant_id or resolved_tenant)
            precomputed_cards = _enrich_cards_with_enum_values(
                build_asset_cards(loaded.bundle, domain_ir), loaded.bundle
            )
            precomputed_embeddings, warnings = await self._compute_card_embeddings(
                precomputed_cards
            )

        async with (
            self._db.pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (domain,))
            await cur.execute(
                "SELECT id, tenant_id FROM domains WHERE name = %s FOR UPDATE",
                (domain,),
            )
            dom_row = await cur.fetchone()
            if dom_row is None:
                raise DomainNotFoundError(f"Domain '{domain}' was not found.")
            existing_tenant = str(dom_row[1]) if dom_row[1] else "default"
            if existing_tenant != resolved_tenant:
                raise DomainTenantForbiddenError(f"Domain '{domain}' belongs to another tenant.")
            domain_id = dom_row[0] if isinstance(dom_row[0], UUID) else UUID(str(dom_row[0]))

            if precomputed_cards is not None and precomputed_embeddings is not None:
                for card, vec in zip(precomputed_cards, precomputed_embeddings, strict=True):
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
                            detail.id,
                            card.asset_type,
                            card.asset_name,
                            json.dumps(card.metadata_json, ensure_ascii=False),
                            card.search_text,
                            card.tokenized_text,
                            vec_literal,
                        ),
                    )
                asset_count = len(precomputed_cards)

            await cur.execute(
                """
                UPDATE model_versions
                SET status = 'archived'
                WHERE domain_id = %s AND status = 'published' AND id <> %s
                """,
                (domain_id, detail.id),
            )
            await cur.execute(
                """
                UPDATE model_versions
                SET status = 'published', published_at = now()
                WHERE id = %s
                """,
                (detail.id,),
            )
            await cur.execute(
                """
                UPDATE domains
                SET published_version_id = %s, updated_at = now()
                WHERE id = %s
                """,
                (detail.id, domain_id),
            )
            await cur.execute(
                "SELECT pg_notify(%s, %s)",
                (self._ir_cache_channel, domain),
            )

        return PublishResult(
            domain=domain,
            version_id=str(detail.id),
            version_num=detail.version_num,
            checksum_sha256=detail.checksum_sha256,
            assets_indexed=asset_count,
            warnings=[*warnings, f"Rolled back by {acted_by} to version {detail.version_num}."],
        )


__all__ = [
    "DomainNotFoundError",
    "DomainSummary",
    "ModelDraftResult",
    "ModelPublisher",
    "ModelVersionDetail",
    "ModelVersionDiff",
    "ModelVersionSummary",
    "PublishDatasourceNotFoundError",
    "PublishError",
    "PublishResult",
    "PublishValidationError",
    "SemanticSectionDiff",
    "VersionNotFoundError",
]
