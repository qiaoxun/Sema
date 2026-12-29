from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.domain.dsl_schema import SelfHealingError
from semantic_layer.retrieval.assets import AssetType


class _StrictAgentRequest(BaseModel):
    """Base model forbidding undeclared properties on agent-facing requests."""

    model_config = ConfigDict(extra="forbid")


class SearchAssetsRequest(_StrictAgentRequest):
    """Input schema for search_semantic_assets (zero auth fields)."""

    query: str = Field(min_length=1, max_length=500)
    domain: str | None = None
    asset_types: list[AssetType] | None = None
    top_k: int = Field(default=5, ge=1, le=50)


class SearchEntityHit(BaseModel):
    """Compact entity match returned by search_semantic_assets."""

    domain: str
    name: str
    display_name: str | None = None
    summary: str | None = None
    caveats: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    score: float = 0.0


class SearchMetricHit(BaseModel):
    """Compact metric match returned by search_semantic_assets."""

    domain: str
    name: str
    display_name: str | None = None
    entity: str | None = None
    type: str | None = None
    description: str | None = None
    unit: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    score: float = 0.0


class SearchGlossaryHit(BaseModel):
    """Compact glossary entry returned by search_semantic_assets."""

    domain: str
    term: str
    synonyms: list[str] = Field(default_factory=list)
    definition: str | None = None
    mapped_metrics: list[str] = Field(default_factory=list)
    score: float = 0.0


class SearchVerifiedQueryHit(BaseModel):
    """Compact verified query hit returned by search_semantic_assets."""

    domain: str
    id: str
    question: str
    metrics: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    dsl: dict[str, Any] = Field(default_factory=dict)
    score: float = 0.0


class SearchAssetsResponse(BaseModel):
    """Grouped hybrid retrieval output for search_semantic_assets."""

    entities: list[SearchEntityHit] = Field(default_factory=list)
    metrics: list[SearchMetricHit] = Field(default_factory=list)
    glossary: list[SearchGlossaryHit] = Field(default_factory=list)
    verified_queries: list[SearchVerifiedQueryHit] = Field(default_factory=list)
    search_mode: Literal["hybrid", "lexical_fallback"] = "hybrid"
    degraded: bool = False


class GetModelDetailsRequest(_StrictAgentRequest):
    """Input schema for get_model_details (zero auth fields)."""

    entity_names: list[str] | None = None
    metric_names: list[str] | None = None
    domain: str | None = None


class EnumPreviewItem(BaseModel):
    """Single enum value and its aliases shown in dimension detail previews."""

    value: str
    aliases: list[str] = Field(default_factory=list)


class DimensionDetailModel(BaseModel):
    """Accessible dimension metadata excluding hidden dimensions and physical secrets."""

    name: str
    type: str
    description: str | None = None
    granularity: list[str] = Field(default_factory=list)
    allow_live_lookup: bool = False
    sensitivity: str | None = None
    masked: bool = False
    mask_strategy: str | None = None
    enum_preview: list[EnumPreviewItem] = Field(default_factory=list)
    enum_truncated: bool = False


class PartitionRequirementModel(BaseModel):
    """Partition filter requirement and range constraint for an entity."""

    required: bool = False
    column: str | None = None
    dimension: str | None = None
    max_range_days: int | None = None
    time_unit: str | None = None


class RelationshipPathModel(BaseModel):
    """Role-qualified join edge path exported to guide unambiguous DSL generation."""

    edge_name: str
    source_entity: str
    target_entity: str
    cardinality: str
    join_type: str = "left"
    role_prefix: str
    description: str | None = None


class EntityDetailModel(BaseModel):
    """Detailed entity metadata returned by get_model_details."""

    domain: str
    name: str
    display_name: str | None = None
    description: str | None = None
    primary_key: str
    default_time_dimension: str | None = None
    partition: PartitionRequirementModel | None = None
    caveats: list[str] = Field(default_factory=list)
    dimensions: list[DimensionDetailModel] = Field(default_factory=list)
    relationships: list[RelationshipPathModel] = Field(default_factory=list)


class MetricDetailModel(BaseModel):
    """Detailed metric metadata returned by get_model_details."""

    domain: str
    name: str
    display_name: str | None = None
    type: str
    entity: str | None = None
    expression: str | None = None
    base_metric: str | None = None
    base_expression: str | None = None
    filters: list[str] = Field(default_factory=list)
    non_additive: bool = False
    unit: str | None = None
    description: str | None = None


class DomainSummaryModel(BaseModel):
    """Compact domain overview returned by get_model_details."""

    domain: str
    display_name: str | None = None
    datasource: str
    timezone: str = "UTC"
    entities: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)


class ExploratoryDimensionCapabilityModel(BaseModel):
    """A non-sensitive dimension and its server-derived exploratory operations."""

    name: str
    type: str
    functions: list[str] = Field(default_factory=list)


class ExploratoryMeasureCapabilityModel(BaseModel):
    """An enabled measure and its server-derived exploratory aggregations."""

    name: str
    type: str
    functions: list[str] = Field(default_factory=list)


class ExploratoryEntityCapabilityModel(BaseModel):
    """An entity effectively available to an authorized exploratory caller."""

    name: str
    available: Literal[True] = True
    dimensions: list[ExploratoryDimensionCapabilityModel] = Field(default_factory=list)
    measures: list[ExploratoryMeasureCapabilityModel] = Field(default_factory=list)


class ExploratoryDomainCapabilityModel(BaseModel):
    """Effective policy limits and entity capabilities for one visible domain."""

    domain: str
    entities: list[ExploratoryEntityCapabilityModel] = Field(default_factory=list)
    limits: dict[str, int] = Field(default_factory=dict)


class ExploratoryMetadataModel(BaseModel):
    """Authorized, advisory exploratory-query metadata derived from published IR."""

    domains: list[ExploratoryDomainCapabilityModel] = Field(default_factory=list)


class GetModelDetailsResponse(BaseModel):
    """Output schema for get_model_details."""

    domains: list[DomainSummaryModel] = Field(default_factory=list)
    entities: list[EntityDetailModel] = Field(default_factory=list)
    metrics: list[MetricDetailModel] = Field(default_factory=list)
    exploratory: ExploratoryMetadataModel | None = None


class LookupDimensionValuesRequest(_StrictAgentRequest):
    """Input schema for lookup_dimension_values (zero auth fields)."""

    entity: str = Field(min_length=1)
    dimension: str = Field(min_length=1)
    keyword: str = Field(default="", max_length=200)
    limit: int = Field(default=10, ge=1, le=100)
    domain: str | None = None


class EnumMatchItem(BaseModel):
    """Resolved dimension enum value candidate."""

    value: str
    aliases: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    source: Literal["dictionary", "sample_cache", "live"]


class LookupDimensionValuesResponse(BaseModel):
    """Output schema for lookup_dimension_values."""

    entity: str
    dimension: str
    matches: list[EnumMatchItem] = Field(default_factory=list)


class OutputColumnModel(BaseModel):
    """Typed column descriptor in execute_semantic_query responses."""

    name: str
    type: str
    role: Literal["dimension", "time_dimension", "metric"]
    non_additive: bool = False


class LineageSummaryModel(BaseModel):
    """Query lineage and redacted SQL summary returned by execute_semantic_query."""

    datasource: str
    applied_filters: list[str] = Field(default_factory=list)
    metric_definitions: dict[str, str] = Field(default_factory=dict)
    compiled_sql: str | None = None


class ExecuteSemanticQueryResponse(BaseModel):
    """Output schema for execute_semantic_query."""

    query_id: str
    trace_id: str
    dry_run: bool = False
    columns: list[OutputColumnModel] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    is_truncated: bool = False
    truncation_reason: str | None = None
    execution_time_ms: int = 0
    lineage_summary: LineageSummaryModel


class ExploratoryNormalizedQueryModel(BaseModel):
    """Normalized exploratory plan returned with an unverified result."""

    root_entity: str
    aggregations: list[dict[str, Any]] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    time_dimension: dict[str, Any] | None = None
    filters: list[dict[str, Any]] = Field(default_factory=list)
    having: list[dict[str, Any]] = Field(default_factory=list)
    order_by: list[dict[str, Any]] = Field(default_factory=list)


class ExploratoryOutputColumnModel(BaseModel):
    """Typed column descriptor in exploratory query responses."""

    name: str
    type: str
    role: Literal["dimension", "time_dimension", "aggregation"]


class ExploratoryLineageSummaryModel(LineageSummaryModel):
    """Exploratory lineage, including its root and mandatory policy names."""

    root_entity: str
    join_paths: list[str] = Field(default_factory=list)
    mandatory_filter_policies: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class ExecuteExploratoryQueryResponse(BaseModel):
    """Output schema for execute_exploratory_query."""

    query_id: str
    trace_id: str
    query_type: Literal["exploratory"] = "exploratory"
    governance_status: Literal["unverified"] = "unverified"
    warning: str = "This result uses ad hoc aggregations, not governed metrics."
    dry_run: bool = False
    normalized_query: ExploratoryNormalizedQueryModel
    columns: list[ExploratoryOutputColumnModel] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    is_truncated: bool = False
    truncation_reason: str | None = None
    execution_time_ms: int = 0
    lineage_summary: ExploratoryLineageSummaryModel


class ExplainQueryLineageRequest(_StrictAgentRequest):
    """Input schema for explain_query_lineage (zero auth fields)."""

    query_id: str = Field(min_length=1)


class ExplainQueryLineageResponse(BaseModel):
    """P1 reserved output schema for explain_query_lineage."""

    query_id: str
    trace_id: str | None = None
    status: str = "not_implemented"
    lineage: dict[str, Any] = Field(default_factory=dict)


class AgentToolErrorPayload(SelfHealingError):
    """Structured error envelope with correlation trace_id across REST and MCP."""

    trace_id: str
