# Exploratory Aggregation Query Design

**Status:** Agreed design

**Goal:** Let an authorized Agent answer aggregate questions when no governed Metric fits, while preserving the semantic layer's modeled-field, join-safety, security, partition, and audit guarantees.

## 1. Scope

Add a sixth Agent Tool named `execute_exploratory_query`. It performs ad hoc aggregation over one explicitly selected, published semantic entity. It does not accept SQL and does not change the existing `execute_semantic_query` contract.

Supported:

- One explicit `root_entity` per request.
- Whitelisted aggregate functions over fields on that root entity.
- Grouping and filtering through modeled `one_to_one` and `many_to_one` relationships.
- Query-level and aggregation-level filters.
- Time bucketing and bounded date ranges.
- HAVING conditions over requested aggregation aliases.
- Ordering by output dimensions or aggregation aliases and Top N limits.
- REST, HTTP MCP, stdio MCP, and Web Playground parity.

Not supported in V1:

- Arbitrary SQL or custom SQL expressions.
- Arithmetic between aggregations.
- Multiple fact roots in one request.
- Detail-row retrieval.
- Automatic `one_to_many` or `many_to_many` joins.
- Sensitive dimensions.
- Unpublished, unmodeled, or physical-schema-only fields.
- Automatic Metric candidate creation or publication.

Cross-root calculations require separate exploratory requests or a governed composite Metric. Detail retrieval, richer expressions, and Metric-candidate workflows remain future work.

## 2. Architecture

The protocol adapters expose one contract and delegate to `AgentToolService.execute_exploratory_query`.

Add these backend components:

- `ExploratoryQueryDSL`: strict Pydantic request models.
- `ExploratoryQueryValidator`: authorization, model-policy, field, type, limit, and filter validation.
- `ExploratoryCompilerPipeline`: single-grain aggregate compilation.
- `PartitionConstraintContext`: a metric-independent, resolved partition input shared by governed and exploratory compilation. It carries the resolved root-compatible time specification, resolved query filters, an optional stricter range override, and caller scan capability.

Refactor `PartitionGuard` so its core enforcement consumes `GrainSubPlan`, `PartitionConstraintContext`, `DomainIR`, and dialect. Keep thin adapters in both compiler pipelines: the governed adapter converts `ValidatedDSL`; the exploratory adapter converts `ValidatedExploratoryQuery`. This preserves one security-sensitive partition implementation without forcing exploratory requests into Metric-specific types.

Reuse existing components where their semantics already match:

- `DomainIRCache` and the currently published tenant-scoped `DomainIR`.
- `JoinPathPlanner` for safe, deterministic relationship paths.
- Time normalization and partition guardrails.
- `RLSInjector` for scan-level authorization.
- SQLGlot AST construction, dialect rendering, and `ASTGuard`.
- `QueryExecutor` for read-only grants, timeouts, cancellation, payload limits, and adapter release.
- Existing audit, tracing, redaction, and SQL-visibility behavior.

The exploratory compiler does not call `ExprCompiler.compile_metrics`. It converts each requested aggregation directly into a typed leaf aggregation rooted on the selected entity.

## 3. Request DSL

Example:

```json
{
  "domain": "sales",
  "root_entity": "sales_refund",
  "purpose": {
    "user_question": "按客户区域统计已完成退款笔数",
    "reason": "No governed metric counts completed refund records.",
    "considered_metrics": ["refund_amount"]
  },
  "aggregations": [
    {
      "function": "count_distinct",
      "field": "sales_refund.refund_id",
      "alias": "completed_refund_count",
      "filters": [
        {
          "field": "sales_refund.status",
          "operator": "eq",
          "value": "COMPLETED"
        }
      ]
    }
  ],
  "dimensions": ["customer.region"],
  "time_dimension": {
    "name": "sales_refund.refund_date",
    "granularity": "month",
    "date_range": ["2026-01-01", "2026-01-31"]
  },
  "filters": [],
  "having": [
    {
      "field": "completed_refund_count",
      "operator": "gt",
      "value": 100
    }
  ],
  "join_hints": {},
  "order_by": [
    {
      "field": "completed_refund_count",
      "direction": "desc"
    }
  ],
  "limit": 10,
  "dry_run": false
}
```

### 3.1 Required fields

- `domain`: semantic domain.
- `root_entity`: the fact grain being measured.
- `purpose.user_question`: original analytical question.
- `purpose.reason`: why governed Metrics do not answer it.
- `purpose.considered_metrics`: Metrics considered before fallback; may be empty but must be present.
- `aggregations`: one or more aggregate definitions.

### 3.2 Aggregation functions

| Function | Field rule | Semantics |
| --- | --- | --- |
| `count_rows` | Field forbidden | Number of filtered root rows |
| `count_non_null` | Visible, non-sensitive root dimension or exploratory-enabled root measure required | Number of non-null values |
| `count_distinct` | Visible, non-sensitive root dimension or exploratory-enabled root measure required | Number of distinct non-null values |
| `sum` | Exploratory-enabled numeric root measure required | Sum |
| `avg` | Exploratory-enabled numeric root measure required | Average |
| `min` / `max` | Visible, non-sensitive comparable root dimension or exploratory-enabled comparable root measure required | Minimum or maximum |

There is no ambiguous generic `count` operation. Aggregation fields must belong to `root_entity`; joined fields may only group or filter the root facts. A physical primary key is not automatically an Agent-addressable field: it must also be modeled as a visible, non-sensitive dimension before `count_distinct`, `count_non_null`, `min`, or `max` may reference it. The request example assumes `sales_refund.refund_id` is such a dimension. Measures are eligible only when explicitly exploratory-enabled.

Aliases must be safe SQL-style identifiers, unique within the request, and must not collide with output dimension names.

### 3.3 Filters

- Top-level `filters` compile into `WHERE` and affect every aggregation.
- Aggregation-level `filters` compile as conditional aggregation and affect only that aggregation.
- `having` may reference only aggregation aliases requested by the same query.
- `order_by` may reference only an output dimension or requested aggregation alias.
- Values always use bind parameters.
- Unknown DSL properties are forbidden.

First-version HAVING operators are `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, and `between`. HAVING cannot contain expressions over multiple aliases.

## 4. Model configuration

Use Domain policy for global constraints and Entity policy for fact-specific exposure.

```yaml
domain: sales
datasource: analytics

exploratory_queries:
  enabled: true
  allowed_roles: [analyst, data_engineer]
  max_range_days: 31
  max_aggregations: 10
  max_dimensions: 10
  max_filters: 20
  max_aggregation_filters: 10
  max_having: 10
  max_join_depth: 4
  max_limit: 1000

entities:
  - name: sales_order
    primary_key: order_id

    exploratory:
      enabled: true
      mandatory_filters:
        - name: exclude_test_orders
          field: is_test
          operator: eq
          value: 0

    measures:
      - name: total_amount
        column: total_amount
        type: decimal
        description: 订单总金额
        allow_exploratory: true
```

Effective availability requires all of the following:

1. The server-derived caller capability permits exploration.
2. Domain exploration is enabled.
3. The caller matches the optional Domain role restriction.
4. Entity exploration is enabled.
5. Each aggregated measure explicitly has `allow_exploratory: true`.

All new flags default to disabled. Existing model bundles therefore retain their current behavior without migration.

Published-model validation checks references, types, positive limits, platform caps, mandatory-filter compatibility, and field existence. Mandatory filters use semantic field names. The Entity may use hidden fields internally in mandatory filters, but Agents cannot reference those fields.

## 5. Authorization and field safety

Add `can_execute_exploratory_query` to `CallerContext`. Derive it on the server from a global role setting such as `SL_EXPLORATORY_QUERY_ROLES`; never trust a client-provided capability claim. Production defaults to no allowed roles.

The final authorization decision is the intersection of the global capability, Domain enablement, optional Domain roles, and Entity enablement.

Field rules:

- Hidden dimensions are forbidden.
- Any dimension with a non-empty `sensitivity` label is forbidden in dimensions, query filters, aggregation filters, HAVING, ordering, and aggregation fields.
- Visible, non-sensitive root dimensions may be aggregated only with their documented type-compatible `count_non_null`, `count_distinct`, `min`, or `max` functions.
- Measures require explicit exploratory enablement before any aggregation function may reference them.
- Compiler validation uses the server-side published model even when model-discovery responses omitted a field.
- Mandatory filters may reference hidden fields internally, but their sensitive values must not appear in responses or ordinary logs.

The first release does not claim to implement masking or general column-level security. Sensitive dimensions fail closed.

## 6. Mandatory filters

Entity mandatory filters represent non-bypassable data hygiene or governance rules, such as excluding test or soft-deleted rows. They are independent of RLS and partition predicates.

The validator combines mandatory filters with query-level filters:

- Equivalent conditions are deduplicated.
- Recognizable contradictions fail with `MANDATORY_FILTER_CONFLICT`.
- Conditions that cannot be proven contradictory combine with `AND`.

The first release should recognize common contradictions for `eq`, `neq`, `in`, and `between`, without attempting a complete theorem prover. Mandatory filters always apply to dry runs and executions.

Entity `caveats` remain advisory business guidance. They are returned to the Agent but are not silently converted into filters.

## 7. Join planning

Collect field references from dimensions, time, top-level filters, and aggregation filters. Plan one shared-prefix JOIN tree from `root_entity`.

Reuse current path rules:

- Automatic and hinted paths may traverse only `one_to_one` and `many_to_one` edges.
- `one_to_many` and `many_to_many` paths fail even when explicitly hinted.
- `exclude_from_auto_path`, relationship weights, priorities, defaults, and `max_depth` retain their existing meaning.
- Equal-cost safe paths fail with `AMBIGUOUS_JOIN_PATH`.
- The error returns candidate role paths so the Agent can retry with a role-qualified field or `join_hints`.
- Shared path prefixes produce one JOIN and stable aliases.
- `join_on` remains parsed and rebound through SQLGlot rather than string concatenation.

The Domain exploratory `max_join_depth` may make exploration stricter than ordinary governed Metric queries.

## 8. Compilation algorithm

Compilation proceeds in this order:

1. Parse strict DSL.
2. Resolve the published Domain and root Entity.
3. Authorize caller, Domain, and Entity.
4. Apply the lower of platform and Domain complexity limits.
5. Resolve semantic fields and aggregation result types.
6. Merge mandatory and request filters.
7. Plan the safe JOIN tree.
8. Build a metric-independent `PartitionConstraintContext`, lower time ranges to half-open predicates, and pass the same context to the shared partition guard.
9. Enforce existing partition rules plus the stricter exploratory range cap through that shared guard.
10. Inject root and joined-entity RLS.
11. Build dimensions, aggregate expressions, and `GROUP BY`.
12. Wrap the core query as `exploratory_result`.
13. Apply alias-based HAVING conditions, ordering, and `limit + 1` in the outer query.
14. Validate the final AST and render the target dialect with bind parameters.

Conditional aggregation semantics:

- `sum`: `SUM(CASE WHEN condition THEN value ELSE 0 END)`.
- `avg`, `min`, `max`: use `ELSE NULL`.
- `count_distinct`: `COUNT(DISTINCT CASE WHEN condition THEN value END)`.
- `count_non_null`: count the conditional value.
- `count_rows`: `COUNT(CASE WHEN condition THEN 1 END)` when aggregation filters exist; otherwise `COUNT(*)`. This preserves a numeric zero for an empty input instead of returning `NULL`.

The outer wrapper avoids dialect differences around SELECT aliases in HAVING clauses. It also provides one stable place to apply result filtering, ordering, and truncation probes.

## 9. Partition, RLS, and execution safety

Exploratory queries retain every existing runtime guardrail:

- Tenant validation and scan-level RLS.
- Required partition predicates.
- Half-open date ranges and derivable partition intervals.
- Existing entity partition `max_range_days`.
- A stricter optional Domain exploratory `max_range_days`.
- Read-only AST allowlist.
- Read-only warehouse grants and transactions.
- Query timeout and best-effort cancellation.
- Result row and payload limits.

An Entity that requires partition filtering still requires a bounded root-compatible interval. A date condition on an unrelated joined dimension does not satisfy the requirement unless existing safe partition-derivation rules support it.

## 10. Response contract

Responses retain existing query identifiers, columns, rows, timing, and truncation metadata while adding explicit governance context:

```json
{
  "query_id": "qry_...",
  "trace_id": "tr_...",
  "query_type": "exploratory",
  "governance_status": "unverified",
  "warning": "This result uses ad hoc aggregations, not governed metrics.",
  "dry_run": false,
  "normalized_query": {
    "root_entity": "sales_refund",
    "aggregations": [],
    "dimensions": ["customer.region"]
  },
  "columns": [],
  "rows": [],
  "row_count": 0,
  "is_truncated": false,
  "execution_time_ms": 42,
  "lineage_summary": {
    "datasource": "analytics",
    "root_entity": "sales_refund",
    "join_paths": ["sales_refund.customer"],
    "mandatory_filter_policies": ["exclude_test_data"],
    "applied_filters": [],
    "caveats": [],
    "compiled_sql": null
  }
}
```

`compiled_sql` follows `caller.can_view_compiled_sql`. RLS values, credentials, DSNs, secrets, and sensitive mandatory-filter values remain redacted.

`dry_run: true` performs full authorization, validation, path planning, partition enforcement, RLS injection, AST validation, and rendering, but does not execute against the warehouse.

## 11. Discovery and tool guidance

Extend `get_model_details` for authorized callers with:

- Effective Domain and Entity exploratory availability.
- Exploratory-enabled measures and their type-derived aggregation functions.
- Visible, non-sensitive dimensions, including whether they may group, filter, or be aggregated with `count_non_null`, `count_distinct`, `min`, and `max` according to type.
- Existing relationship role prefixes, cardinality, and descriptions.
- Effective limits relevant to DSL construction.

Unauthorized callers do not receive exploratory measure metadata or policy details.

The MCP tool description directs the Agent to:

1. Search governed Metrics first.
2. Use exploration only when those Metrics do not answer the question.
3. Choose one explicit fact root.
4. Use only fields and relationships returned as exploratory-compatible.
5. Explain to the user that the resulting calculation is an unverified temporary definition.

## 12. Audit and observability

Audit every attempt, including blocked and invalid requests. To make this true for schema failures, REST and MCP handlers accept a raw object mapping and call a shared service entry point that performs Pydantic validation inside the audited boundary rather than relying only on framework-bound request-model validation. If a protocol runtime rejects a non-object or malformed envelope before invoking the handler, protocol middleware records a sanitized `protocol_validation_error` event with the shared trace ID and no raw secrets. Adapter and service events use one deduplication key so one failed request is not counted twice.

Record:

- Purpose, reason, and considered Metrics.
- Domain, root Entity, normalized aggregations, dimensions, and non-sensitive filters.
- Selected relationship paths.
- Mandatory policy names, not secret values.
- Compile and execution duration.
- Status, error code, row count, and truncation.
- A canonical query fingerprint.

The fingerprint is derived from normalized semantic content and excludes caller identity, timestamps, trace IDs, and secrets. It supports later reporting of repeated exploratory patterns and gaps in the governed Metric catalog. V1 does not create Metric drafts automatically.

Add exploratory labels to existing Prometheus compile, execution, and guardrail metrics without introducing unbounded label values.

## 13. API and frontend

Expose the same request and response contract through:

- `POST /api/v1/agent/tools/execute_exploratory_query`
- HTTP MCP tool `execute_exploratory_query`
- stdio MCP tool `execute_exploratory_query`

The Web Playground adds `Governed Metrics` and `Exploratory Aggregation` modes. Exploratory mode includes root selection, purpose metadata, aggregation builders, aggregation filters, dimensions, time range, top-level filters, HAVING, ordering, join hints, limit, dry-run, and raw DSL editing.

The UI derives valid function/field combinations from model details. It never displays hidden, sensitive, or disabled fields. Results always display an `UNVERIFIED` banner and separate tabs or sections for data, normalized plan, joins, mandatory policies, caveats, and authorized SQL.

The model editor supports Domain and Entity exploratory policies plus measure-level enablement. System settings expose global allowed roles. Backend authorization remains authoritative regardless of UI state.

## 14. Limits

Use platform hard caps plus stricter optional Domain settings. Initial Domain defaults:

- `max_aggregations`: 10
- `max_dimensions`: 10
- `max_filters`: 20
- `max_aggregation_filters`: 10 per aggregation
- `max_having`: 10
- `max_join_depth`: 4
- `max_limit`: 1000

Platform hard caps remain higher and cannot be exceeded by model configuration. Exact cap values may be adjusted during implementation, but the two-level policy is required.

## 15. Error model

Add these focused error codes:

- `EXPLORATORY_QUERY_DISABLED`
- `EXPLORATORY_QUERY_FORBIDDEN`
- `ENTITY_EXPLORATION_DISABLED`
- `AGGREGATION_NOT_ALLOWED`
- `FIELD_NOT_EXPLORABLE`
- `SENSITIVE_FIELD_FORBIDDEN`
- `INVALID_AGGREGATION_TYPE`
- `MANDATORY_FILTER_CONFLICT`
- `EXPLORATORY_LIMIT_EXCEEDED`

Reuse existing path, partition, RLS, read-only, timeout, and datasource errors. Agent-correctable errors include safe details and `suggested_fix`; authorization and disabled-policy errors are not retryable through DSL changes.

## 16. Testing strategy

Required coverage:

- Strict request schema, aliases, functions, fields, purpose, HAVING, and limits.
- Global capability, Domain role, Domain enablement, Entity enablement, and measure enablement.
- Hidden and sensitive field rejection.
- Function/type compatibility.
- Mandatory filter deduplication and conflicts.
- Every aggregation and conditional-aggregation form.
- JOIN prefix reuse, role-qualified paths, ambiguity, fan-out rejection, and depth limits.
- Time normalization and stricter exploratory partition ranges.
- Root and joined-table RLS placement.
- PostgreSQL, MySQL, and Doris rendering.
- AST and alias injection attempts.
- REST, HTTP MCP, and stdio MCP parity.
- PostgreSQL execution, dry-run, timeout, cancellation, payload cap, and truncation.
- Frontend field/function constraints, DSL editing, errors, and mandatory `UNVERIFIED` display.
- End-to-end model configuration, publication, authorization, dry-run, and execution.

Existing governed Metric query tests must remain unchanged and green.

## 17. Compatibility and rollout

All new model fields use safe disabled defaults. Existing bundles, clients, and `execute_semantic_query` requests continue to work without modification. The feature can roll out incrementally:

1. Deploy code with global exploratory roles empty.
2. Publish model versions that explicitly enable selected Domains, Entities, and measures.
3. Assign global allowed roles and verify dry runs.
4. Enable production execution after reviewing audit output and query costs.

No metadata database migration is required unless implementation chooses to add dedicated reporting tables; existing JSON audit payloads can hold normalized exploratory metadata. Any future reporting schema must be a forward-only migration.
