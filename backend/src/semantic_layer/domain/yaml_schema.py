from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DialectType = Literal["postgresql", "mysql", "doris"]
SSLModeType = Literal["disable", "require", "verify_ca", "verify_full"]
PhysicalPartitionFormat = Literal[
    "date",
    "datetime",
    "timestamptz",
    "int_yyyymmdd",
    "string_yyyy_mm_dd",
]
FieldDataType = Literal[
    "date",
    "datetime",
    "timestamptz",
    "string",
    "integer",
    "decimal",
    "boolean",
]
MeasureDataType = Literal["integer", "decimal"]
RLSContextKey = Literal["tenant_id", "user_id", "org_scopes"]
RLSOperator = Literal["eq", "in"]
RelationshipCardinality = Literal[
    "one_to_one",
    "many_to_one",
    "one_to_many",
    "many_to_many",
]
JoinType = Literal["left", "inner"]
MetricType = Literal["atomic", "derived", "composite"]
FilterOperator = Literal[
    "eq",
    "neq",
    "in",
    "not_in",
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "like",
    "is_null",
    "is_not_null",
]


def _has_text(value: str | None) -> bool:
    return bool(value and value.strip())


class _StrictYAMLModel(BaseModel):
    """Base model forbidding undeclared YAML keys."""

    model_config = ConfigDict(extra="forbid")


class DataSourcePoolConfig(_StrictYAMLModel):
    """Connection pool and timeout configuration for a logical datasource."""

    min_size: int = Field(default=2, ge=1)
    max_size: int = Field(default=16, ge=1)
    query_timeout_seconds: int = Field(default=30, ge=1)
    connect_timeout_seconds: int = Field(default=5, ge=1)

    @model_validator(mode="after")
    def _validate_pool_bounds(self) -> DataSourcePoolConfig:
        if self.max_size < self.min_size:
            raise ValueError("pool.max_size must be >= pool.min_size")
        return self


class DataSourceYAMLConfig(_StrictYAMLModel):
    """Admin-managed datasource reference schema (credentials excluded)."""

    name: str = Field(min_length=1)
    dialect: DialectType
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1)
    username: str = Field(min_length=1)
    pool: DataSourcePoolConfig = Field(default_factory=DataSourcePoolConfig)
    ssl_mode: SSLModeType = "require"


class DomainImport(_StrictYAMLModel):
    """Explicit cross-domain import declaration."""

    domain: str = Field(min_length=1)
    alias: str | None = None


class PartitionDerivedFrom(_StrictYAMLModel):
    """Optional event-timestamp derivation rule for partition pruning."""

    dimension: str = Field(min_length=1)
    buffer_days_before: int = Field(default=0, ge=0)
    buffer_days_after: int = Field(default=0, ge=0)


class PartitionConfig(_StrictYAMLModel):
    """Partition pruning configuration on an entity's physical source."""

    column: str = Field(min_length=1)
    dimension: str = Field(min_length=1)
    physical_format: PhysicalPartitionFormat = "date"
    require_filter: bool = True
    max_range_days: int = 366
    assume_no_future_partitions: bool = False
    derived_from: PartitionDerivedFrom | None = None


class PhysicalSource(_StrictYAMLModel):
    """Physical table or virtual SQL view backing an entity."""

    table: str | None = None
    virtual_view: str | None = None
    partition: PartitionConfig | None = None

    @model_validator(mode="after")
    def _validate_source_xor(self) -> PhysicalSource:
        has_table = _has_text(self.table)
        has_view = _has_text(self.virtual_view)
        if has_table == has_view:
            raise ValueError(
                "PhysicalSource must specify exactly one of 'table' or 'virtual_view'"
            )
        return self


class RLSPolicy(_StrictYAMLModel):
    """Compile-time Row-Level Security predicate definition."""

    name: str = Field(min_length=1)
    column: str = Field(min_length=1)
    context_key: RLSContextKey
    operator: RLSOperator = "eq"
    bypass_roles: list[str] = Field(default_factory=list)


class MandatoryFilterDef(_StrictYAMLModel):
    """Non-bypassable semantic predicate applied to exploratory queries."""

    name: str = Field(min_length=1)
    field: str = Field(min_length=1)
    operator: FilterOperator
    value: Any = None


class EntityExploratoryPolicy(_StrictYAMLModel):
    """Exploratory-query exposure policy for a single entity."""

    enabled: bool = False
    mandatory_filters: list[MandatoryFilterDef] = Field(default_factory=list)


class ExploratoryQueryPolicy(_StrictYAMLModel):
    """Domain-wide exploratory-query authorization and request constraints."""

    enabled: bool = False
    allowed_roles: list[str] = Field(default_factory=list)
    max_range_days: int | None = Field(default=None, ge=1)
    max_aggregations: int | None = Field(default=None, ge=1)
    max_dimensions: int | None = Field(default=None, ge=1)
    max_filters: int | None = Field(default=None, ge=1)
    max_aggregation_filters: int | None = Field(default=None, ge=1)
    max_having: int | None = Field(default=None, ge=1)
    max_join_depth: int | None = Field(default=None, ge=1)
    max_limit: int | None = Field(default=None, ge=1)


class MeasureDef(_StrictYAMLModel):
    """Aggregatable numeric measure field on an entity."""

    name: str = Field(min_length=1)
    column: str = Field(min_length=1)
    type: MeasureDataType
    description: str | None = None
    allow_exploratory: bool = False
    non_additive: bool = False


class CLSPolicyDef(_StrictYAMLModel):
    """Column-level security and deterministic masking rules for a dimension."""

    mask_strategy: Literal["phone", "email", "id_card", "last4", "hash", "redact"] | None = None
    allowed_roles: list[str] = Field(default_factory=list)
    deny_roles: list[str] = Field(default_factory=list)
    allow_filter: bool = False
    allow_group_by: bool = False


class DimensionDef(_StrictYAMLModel):
    """Grouping/filtering dimension attribute on an entity."""

    name: str = Field(min_length=1)
    column: str = Field(min_length=1)
    type: FieldDataType
    description: str | None = None
    hidden: bool = False
    allow_live_lookup: bool = False
    enum_mapping: dict[str, list[str]] = Field(default_factory=dict)
    sensitivity: str | None = None
    cls_policy: CLSPolicyDef | None = None


class RelationshipDef(_StrictYAMLModel):
    """Directed join relationship from a source entity to a target entity."""

    name: str = Field(min_length=1)
    target_entity: str = Field(min_length=1)
    cardinality: RelationshipCardinality
    join_on: str = Field(min_length=1)
    join_type: JoinType = "left"
    is_default: bool = False
    priority: float = 0.0
    exclude_from_auto_path: bool = False
    max_depth: int | None = Field(default=None, ge=1)
    description: str | None = None


class EntityDef(_StrictYAMLModel):
    """Semantic entity definition backed by a physical table or virtual view."""

    name: str = Field(min_length=1)
    display_name: str | None = None
    description: str | None = None
    physical_source: PhysicalSource | None = None
    primary_key: str
    default_time_dimension: str | None = None
    caveats: list[str] = Field(default_factory=list)
    rls_policies: list[RLSPolicy] = Field(default_factory=list)
    exploratory: EntityExploratoryPolicy = Field(default_factory=EntityExploratoryPolicy)
    measures: list[MeasureDef] = Field(default_factory=list)
    dimensions: list[DimensionDef] = Field(default_factory=list)
    relationships: list[RelationshipDef] = Field(default_factory=list)


class MetricDef(_StrictYAMLModel):
    """Semantic metric definition supporting atomic, derived (Form A/B), and composite."""

    name: str = Field(min_length=1)
    display_name: str | None = None
    type: MetricType
    entity: str | None = None
    expression: str | None = None
    base_metric: str | None = None
    base_expression: str | None = None
    filters: list[str] = Field(default_factory=list)
    non_additive: bool = False
    unit: str | None = None
    description: str | None = None

    @model_validator(mode="after")
    def _validate_metric_shape(self) -> MetricDef:
        has_entity = _has_text(self.entity)
        has_expression = _has_text(self.expression)
        has_base_metric = _has_text(self.base_metric)
        has_base_expression = _has_text(self.base_expression)

        if self.type == "atomic":
            if not (has_entity and has_expression):
                raise ValueError("atomic metric requires 'entity' and 'expression'")
            if has_base_metric or has_base_expression or self.filters:
                raise ValueError(
                    "atomic metric cannot define 'base_metric', 'base_expression', or 'filters'"
                )
        elif self.type == "derived":
            if has_expression:
                raise ValueError("derived metric cannot define 'expression'")
            if has_base_metric == has_base_expression:
                raise ValueError(
                    "derived metric must define either 'base_metric' (Form A) "
                    "or 'entity' + 'base_expression' (Form B)"
                )
            if has_base_expression and not has_entity:
                raise ValueError("derived metric with 'base_expression' requires 'entity'")
        elif self.type == "composite":
            if not has_expression:
                raise ValueError("composite metric requires 'expression'")
            if has_entity or has_base_metric or has_base_expression or self.filters:
                raise ValueError(
                    "composite metric cannot define 'entity', 'base_metric', "
                    "'base_expression', or 'filters'"
                )
        return self


class GlossaryEntry(_StrictYAMLModel):
    """Business glossary synonym mapping for hybrid retrieval."""

    term: str = Field(min_length=1)
    synonyms: list[str] = Field(default_factory=list)
    mapped_metrics: list[str] = Field(default_factory=list)
    definition: str | None = None


class VerifiedQueryDef(_StrictYAMLModel):
    """Verified NL-to-DSL golden query definition."""

    id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    dsl: dict[str, Any]


class DomainBundle(_StrictYAMLModel):
    """Top-level declarative YAML bundle for a business domain."""

    version: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    display_name: str | None = None
    datasource: str = Field(min_length=1)
    timezone: str = "UTC"
    exploratory_queries: ExploratoryQueryPolicy = Field(
        default_factory=ExploratoryQueryPolicy
    )
    imports: list[DomainImport] = Field(default_factory=list)
    entities: list[EntityDef] = Field(default_factory=list)
    metrics: list[MetricDef] = Field(default_factory=list)
    glossary: list[GlossaryEntry] = Field(default_factory=list)
    verified_queries: list[VerifiedQueryDef] = Field(default_factory=list)
