# 02 — Declarative YAML SSOT & Semantic Query DSL Specification

## 1. Declarative YAML Single Source of Truth (SSOT)

Semantic models are authored as **declarative YAML files grouped by business domain** (`FR-201`). A domain bundle binds to a primary `datasource`. Cross-domain entity joins and metric references are permitted **only** via explicit `imports` in the domain header using domain-qualified names (e.g., `core_crm.customer`, `core_crm.active_customers`), and **only** when all imported domains share that exact `datasource` (`VAL-003`, `VAL-012`).

### 1.1 Domain Bundle & Asset Schema

A domain can be stored as a single `domain.yaml` or split across files (`entities/*.yaml`, `metrics/*.yaml`, `glossary.yaml`, `verified_queries.yaml`) merged deterministically by the CLI/loader.

#### A. DataSource Reference (Admin-managed, referenced by name)
*(Credentials are never stored in Git YAML; YAML references logical `datasource` names.)*

```yaml
datasource:
  name: prod_doris
  dialect: doris                # postgresql | mysql | doris
  host: doris-fe.internal
  port: 9030
  database: analytics
  username: sl_readonly
  # password encrypted via AES-256-GCM in metadata DB (FR-101)
  pool:
    min_size: 2
    max_size: 16
    query_timeout_seconds: 30
    connect_timeout_seconds: 5
  ssl_mode: verify_full         # disable | require | verify_ca | verify_full
```

#### B. Domain Header & Entity Definition (Physical Table or Virtual View)

```yaml
version: "1.0"
domain: sales_analytics
display_name: 销售与履约分析域
datasource: prod_doris
timezone: Asia/Shanghai         # Business calendar TZ for date_range lowering
imports:                        # Explicit cross-domain dependencies (must share datasource)
  - domain: core_crm
    alias: crm                  # Optional local alias; defaults to domain name

entities:
  - name: sales_order
    display_name: 销售订单
    description: 记录客户下单及履约主信息，每行代表一笔独立订单。
    physical_source:
      # Option 1: Physical table
      table: dwd.fact_sales_order
      # Option 2 (mutually exclusive with table): Logical SQL View
      # virtual_view: |
      #   SELECT order_id, customer_id, total_amount, dt
      #   FROM dwd.fact_sales_order
      #   WHERE is_deleted = 0
      partition:
        column: dt                      # Physical partition column
        dimension: order_date           # Mapped semantic dimension
        physical_format: date           # date | datetime | timestamptz | int_yyyymmdd | string_yyyy_mm_dd
        require_filter: true            # Enforces FR-404 per-grain check
        max_range_days: 366
        assume_no_future_partitions: false
        derived_from:                   # Optional: derive partition filter from event timestamp
          dimension: created_at
          buffer_days_before: 1
          buffer_days_after: 1

    primary_key: order_id
    default_time_dimension: order_date
    caveats:
      - "统计销售额时默认应排除测试订单（is_test = 0）"
      - "退货单金额为正数，需结合 order_type 区分销售与退货"

    # Compile-time Row-Level Security (FR-402)
    rls_policies:
      - name: tenant_isolation
        column: tenant_id               # Physical or dimension column on this entity
        context_key: tenant_id          # tenant_id | user_id | org_scopes
        operator: eq                    # eq | in
        bypass_roles: ["platform_super_admin"]
      - name: org_scope_isolation
        column: dept_id
        context_key: org_scopes
        operator: in
        bypass_roles: ["platform_super_admin", "finance_global_auditor"]

    # Numeric aggregatable fields used in metric expressions
    measures:
      - name: total_amount
        column: total_amount
        type: decimal
        description: 订单总金额（元）

    dimensions:
      - name: order_date
        column: dt
        type: date                      # date | datetime | timestamptz | string | integer | decimal | boolean
        description: 下单日期（分区键，查询建议携带时间范围）
      - name: created_at
        column: created_at
        type: datetime
        description: 订单精确创建时间戳
      - name: is_test
        column: is_test
        type: integer
        hidden: true                    # Internal filter attribute; excluded from default Agent dimension lists
      - name: order_status
        column: order_status
        type: integer
        hidden: true
      - name: region
        column: region_code
        type: string
        description: 销售大区
        allow_live_lookup: false        # Tier-1 dictionary only by default
        enum_mapping:
          EAST_CHINA: ["华东", "华东区"]
          SOUTH_CHINA: ["华南", "华南区"]
      - name: customer_phone
        column: mobile
        type: string
        sensitivity: pii_mask           # V1.1 CLS/masking hook; V1.0 warns/metadata tag

    relationships:
      - name: to_customer               # Unique role name within source entity (FR-302)
        target_entity: core_crm.customer # Qualified for imported domains; bare name for local domain
        cardinality: many_to_one        # one_to_one | many_to_one | one_to_many | many_to_many
        join_on: "sales_order.customer_id = customer.customer_id AND customer.is_active = 1"
        join_type: left                 # left | inner (default: left)
        is_default: true
        priority: 0.0                   # Optional tie-breaker offset (e.g. -0.1)
        exclude_from_auto_path: false   # Set true on self-joins or legacy paths
        description: 订单关联的下单客户
```

#### C. Metric Definitions (Atomic, Derived, Composite)

Metric expressions use **restricted SQLGlot expression syntax** referencing semantic field/metric names (not opaque raw SQL strings). `derived` metric `filters` may reference fields on the metric's base entity or along `1:1`/`N:1` related dimensions (resolved by the Join Planner; `1:N`/`M:N` traversals in metric filters are forbidden):

```yaml
metrics:
  # 1. Atomic Metric: single entity aggregation
  - name: gross_gmv
    display_name: 订单总额
    type: atomic
    entity: sales_order
    expression: "SUM(total_amount)"     # Normalized AST; COUNT_DISTINCT(x) -> COUNT(DISTINCT x)
    unit: CNY
    description: 未剔除测试单与取消单的订单总金额

  # 2. Derived Metric (Form A: referencing atomic base_metric + filters)
  - name: valid_order_count
    display_name: 有效订单数
    type: derived
    base_metric: gross_order_count
    filters:
      - "is_test = 0"
      - "order_status IN (2, 3, 4)"
    description: 扣除测试单后已支付及履约订单笔数

  # 2b. Derived Metric (Form B: PRD shorthand inline base_expression + filters)
  - name: valid_gmv
    display_name: 有效成交额
    type: derived
    entity: sales_order
    base_expression: "SUM(sales_order.total_amount)"
    filters:
      - "sales_order.is_test = 0"
      - "sales_order.order_status IN (2, 3, 4)"
    description: 扣除测试单后已支付及已履约订单的总金额（单位：元）

  # 3. Composite Metric: arithmetic over other metrics (auto NULLIF on division)
  - name: aov
    display_name: 客单价
    type: composite
    expression: "valid_gmv / paying_customer_count"
    non_additive: true                  # Cannot be re-summed across dimensions
    unit: CNY
    description: 有效成交额除以成交客户数
```

#### D. Glossary & Verified Queries (Used by Hybrid Retrieval & V1.1 Sync)

```yaml
glossary:
  - term: GMV
    synonyms: ["成交额", "流水", "销售额"]
    mapped_metrics: ["valid_gmv", "gross_gmv"]
    definition: 默认指有效成交额（valid_gmv），即排除测试单后的已支付订单金额。

verified_queries:
  - id: vq_east_china_monthly_gmv
    question: "看下华东区今年各月有效成交额，按客户行业拆解"
    dsl:
      metrics: ["valid_gmv"]
      dimensions: ["customer.industry", "sales_order.region"]
      time_dimension:
        name: "sales_order.order_date"
        granularity: "month"
        date_range: ["2026-01-01", "2026-11-30"]
      filters:
        - field: "sales_order.region"
          operator: "eq"
          value: "EAST_CHINA"
      limit: 50
```

---

## 2. Semantic Query DSL Specification (`execute_semantic_query`)

### 2.1 Input JSON Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "SemanticQueryDSL",
  "type": "object",
  "required": ["metrics"],
  "additionalProperties": false,
  "properties": {
    "domain": {
      "type": "string",
      "description": "Optional domain scope hint; inferred from metrics if unambiguous."
    },
    "metrics": {
      "type": "array",
      "minItems": 1,
      "maxItems": 20,
      "items": { "type": "string" }
    },
    "dimensions": {
      "type": "array",
      "default": [],
      "maxItems": 20,
      "items": {
        "type": "string",
        "description": "Format: '<entity>.<dim>' or role-qualified '<role>.<dim>' / '<role1>.<role2>.<dim>', with optional ':<granularity>' suffix (hour|day|week|month|quarter|year) for secondary time breakdowns."
      }
    },
    "time_dimension": {
      "type": ["object", "null"],
      "required": ["name"],
      "additionalProperties": false,
      "properties": {
        "name": { "type": "string" },
        "granularity": {
          "type": "string",
          "enum": ["none", "raw", "hour", "day", "week", "month", "quarter", "year"],
          "default": "none",
          "description": "Use 'none' to filter by date_range for a period total without grouping/projecting; use 'day'/'month'/etc. for time-series breakdown."
        },
        "date_range": {
          "type": "array",
          "minItems": 2,
          "maxItems": 2,
          "items": { "type": "string" },
          "description": "Inclusive calendar dates ['YYYY-MM-DD', 'YYYY-MM-DD'] or ISO-8601 timestamps."
        }
      }
    },
    "filters": {
      "type": "array",
      "default": [],
      "maxItems": 50,
      "description": "Flat AND-combined predicates. Dimension fields route to WHERE; requested metric names (e.g. valid_gmv > 100000) route to post-aggregation HAVING/outer filtering.",
      "items": {
        "type": "object",
        "required": ["field", "operator"],
        "additionalProperties": false,
        "properties": {
          "field": { "type": "string" },
          "operator": {
            "type": "string",
            "enum": ["eq", "neq", "in", "not_in", "gt", "gte", "lt", "lte", "between", "like", "is_null", "is_not_null"]
          },
          "value": {},
          "scope_entity": {
            "type": ["string", "null"],
            "description": "Optional fact entity name when scoping a dimension filter on an unshared dimension in multi-grain queries (invalid for metric HAVING filters)."
          }
        }
      }
    },
    "join_hints": {
      "type": "object",
      "additionalProperties": { "type": "string" },
      "description": "Map of target entity name -> dot-delimited role path, e.g. {'region': 'sales_order.to_customer.to_region'}"
    },
    "unshared_dimension_mode": {
      "type": "string",
      "enum": ["reject", "null_pad", "broadcast"],
      "default": "reject"
    },
    "order_by": {
      "type": "array",
      "default": [],
      "items": {
        "type": "object",
        "required": ["field", "direction"],
        "additionalProperties": false,
        "properties": {
          "field": { "type": "string" },
          "direction": { "type": "string", "enum": ["asc", "desc"] }
        }
      }
    },
    "limit": {
      "type": "integer",
      "minimum": 1,
      "maximum": 5000,
      "default": 500
    },
    "dry_run": {
      "type": "boolean",
      "default": false
    }
  }
}
```

### 2.2 DSL Constraints & Semantic Validation Rules (`FR-301`)

1. **Identifier Resolution & Fuzzy Suggestions:** Unknown metric or dimension names trigger Levenshtein / token similarity matching across the domain's assets, returning up to 3 `suggested_matches` in the structured error.
2. **Enum Alias Normalization:** For `eq`, `neq`, `in`, `not_in` on a dimension with `enum_mapping`, any string matching an alias (case-insensitive trimmed) is deterministically normalized to its physical code (e.g., `"华东区"` → `"EAST_CHINA"`). If an alias maps to multiple codes on the same dimension, fail with `AMBIGUOUS_ENUM_ALIAS`.
3. **Operator & Filter Routing Safety:** `between` requires a 2-element array; `in`/`not_in` require non-empty arrays (capped at 500 elements); `is_null`/`is_not_null` forbid non-null `value`; numeric/date comparisons reject malformed literals prior to SQL generation. Filters referencing a metric name route to outer post-aggregation filtering (`HAVING`), reject `scope_entity`, and disallow `like`.
4. **Time Breakdowns & Order-By Validation:** `time_dimension.granularity: "none"` applies `date_range` without projecting or grouping by the time column; secondary `<dim>:<granularity>` entries in `dimensions` must reference `date`/`datetime`/`timestamptz` fields. `order_by[].field` must appear in `metrics`, `dimensions`, or `time_dimension.name` (when `granularity != "none"`).

---

## 3. Static Model Validator Rules (`FR-203`)

Run synchronously on every YAML import/publish. **Any `ERROR`-severity violation blocks publish** and returns the complete list of issues with file path, YAML line number, entity/metric ID, and remediation hint.

| Rule ID | Severity | Check Description |
| --- | --- | --- |
| `VAL-001` | ERROR | **YAML Schema & Uniqueness:** Duplicate entity, metric, dimension, or relationship role names within scope; invalid types. |
| `VAL-002` | ERROR | **Primary Key Presence:** Every entity must declare a non-empty `primary_key` existing in its `dimensions`, `measures`, or crawled columns. |
| `VAL-003` | ERROR | **Single-DataSource Invariant:** All relationships and composite metric dependencies must resolve to entities on the same `datasource`. |
| `VAL-004` | ERROR | **Physical Column Existence:** All referenced `column` mappings and `join_on` columns exist in the latest crawled `schema_snapshots` (when snapshot exists; `WARN` if datasource unreachable/uncrawled in offline CI mode). |
| `VAL-005` | ERROR | **Virtual View Read-Only AST:** If `physical_source.virtual_view` is set, SQLGlot AST walker verifies a single `SELECT` / `WITH ... SELECT` with zero forbidden nodes/UDFs. |
| `VAL-006` | ERROR | **Metric Expression AST & Cycles:** Parse `expression`/`base_expression`/`filters` via SQLGlot; forbid subqueries (`Select` inside expression), non-whitelisted functions, unresolved identifiers, `1:N`/`M:N` traversals in `derived` metric filters, or cyclic composite metric dependencies (`A -> B -> A`). |
| `VAL-007` | ERROR | **Atomic/Derived Aggregation Check:** Atomic and derived `base_expression` must contain at least one aggregate function (`SUM`, `COUNT`, `AVG`, `MIN`, `MAX`, `COUNT_DISTINCT`). Composite metrics may only reference declared metrics and arithmetic operators (`+`, `-`, `*`, `/`, `CASE`, `COALESCE`). |
| `VAL-008` | ERROR | **Join Graph Integrity:** `join_on` must parse as `AND`-chained equi-join predicate(s) referencing source and target entities (with optional constant target-side discriminator predicates like `target.is_active = 1`); reject `OR`, subqueries, duplicate unnamed edges to the same target, or multiple `is_default: true` relationships to the same target. |
| `VAL-009` | ERROR | **Safe-Subgraph Cycle Detection:** Detect cycles formed strictly by `one_to_one` and `many_to_one` edges; require `exclude_from_auto_path: true` or explicit `max_depth` on self-referencing relationships (e.g., `employee.manager_id`). |
| `VAL-010` | ERROR | **Partition & RLS Config Validity:** If `partition.require_filter: true`, verify `partition.column` and `partition.dimension` exist and `max_range_days > 0`. Verify `rls_policies[].column` exists and `context_key` is in `{tenant_id, user_id, org_scopes}`. |
| `VAL-011` | ERROR | **Verified Queries Dry-Run Check:** Dry-run compile every `verified_queries[].dsl` against the candidate domain IR; block publish if any verified query fails semantic, join, or partition validation. |
| `VAL-012` | ERROR | **Cross-Domain Imports Integrity:** Verify every entry in `imports` resolves to an existing domain with an active published version on the exact same `datasource`, and all cross-domain entity/metric references resolve without ambiguity. |
