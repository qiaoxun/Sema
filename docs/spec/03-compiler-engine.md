# 03 — Deterministic Query Compiler & Anti-Fan-Out Engine

## 1. End-to-End Compilation Pipeline

Every `execute_semantic_query` request traverses a deterministic, 7-stage AST compilation pipeline with zero LLM involvement:

```text
DSL Input
  │
  ▼  1. DSL Validation & Enum Normalization (FR-301)
Canonical DSL
  │
  ▼  2. Metric Expansion & Grain Partitioning (FR-303 / FR-304)
Leaf Metric Groups (grouped by base fact entity) + Outer Composite AST
  │
  ▼  3. Directed Multigraph Join Path Planning (FR-302)
Per-Grain Prefix Join Trees (DSL + derived metric filter joins) + Aliases + `vv_*` CTEs
  │
  ▼  4. Time Lowering & Partition-Key Guardrails (FR-305 / FR-404)
Canonical Half-Open Time Intervals + Derived Partition Filters
  │
  ▼  5. Scan-Level RLS Injection (FR-402)
Entity-Scoped Security Predicates (fail-closed)
  │
  ▼  6. Per-Grain CTE + UNION ALL / Outer GROUP BY + `final_metrics` (FR-303 / FR-304)
Unified SQLGlot Query AST (with optional HAVING wrapper + LIMIT + 1)
  │
  ▼  7. Read-Only AST Whitelist & Dialect Rendering (FR-305 / FR-404)
Dialect SQL + Bind Parameters (PG / MySQL / Doris)
```

---

## 2. Metric Expansion & Grain Partitioning (`FR-303`, `FR-304`)

### 2.1 Composite Metric Decomposition

1. Recursively expand every requested `composite` metric into its expression AST until all leaves are `atomic` or `derived` metrics.
   * Example: `aov = valid_gmv / paying_customer_count` → leaf metrics `{valid_gmv, paying_customer_count}`.
2. Partition all leaf metrics across the query by their **base fact entity** (e.g., `sales_order` vs `refund` vs `order_item`).
   * **Single-Grain Query:** All leaf metrics share the same base entity and no `1:N` / `M:N` traversal is needed → compiles to a single `SELECT ... GROUP BY` (or single CTE + outer composite projection).
   * **Multi-Grain Query:** Leaf metrics live on 2+ distinct base entities, or a requested metric/dimension requires traversing a `one_to_many` boundary → each base entity becomes an independent **Grain Sub-Plan (CTE)**.

### 2.2 Derived Metric Filter Isolation (`FR-304`)

When multiple derived metrics in the same Grain CTE carry **different** metric-level `filters` (e.g., `paid_gmv` where `status IN (2,3,4)` and `refund_gmv` where `status = 5`):

* **Never** place metric-specific `filters` into the CTE's shared `WHERE` clause (unless *all* metrics in that CTE share the exact same filter, or the union of their filters can be safely pre-filtered as an optimization).
* Rewrite each aggregate AST into **conditional aggregation**:
  * `SUM(expr)` with filter `P` → `SUM(CASE WHEN P THEN expr ELSE 0 END)` (or `ELSE NULL` to preserve `NULL` when no rows match).
  * `AVG(expr)` with filter `P` → `AVG(CASE WHEN P THEN expr ELSE NULL END)`.
  * `COUNT(expr)` with filter `P` → `COUNT(CASE WHEN P THEN expr ELSE NULL END)`.
  * `COUNT(DISTINCT expr)` with filter `P` → `COUNT(DISTINCT CASE WHEN P THEN expr ELSE NULL END)`.
  * `MIN(expr)` / `MAX(expr)` with filter `P` → `MIN/MAX(CASE WHEN P THEN expr ELSE NULL END)`.

### 2.3 Composite Metric Evaluation, `HAVING` Filters & Zero-Dimension Totals

1. **Division-by-Zero Protection:** In the outer `SELECT` (over the merged CTE output), rewrite every `Div(left, right)` node in a composite metric AST as:
   ```sql
   CAST(left AS DOUBLE) / NULLIF(right, 0)
   ```
   *(In PostgreSQL/Doris, also prevent integer truncation by casting numerator to `DOUBLE PRECISION` / `DECIMAL` when both operands are integer aggregates, e.g., `SUM(x) / COUNT(DISTINCT y)`.)*
2. **Post-Aggregation Metric Filters (`having_filters`):** When `DSLValidator` routes metric-referencing predicates (e.g., `valid_gmv > 100000` or `aov > 500`) to `having_filters`, wrap the aggregated grain/merged query in a `final_metrics` CTE and apply `WHERE <having_filters> ORDER BY ... LIMIT ...` in the outermost `SELECT`. This avoids dialect differences on `HAVING <alias>` (PostgreSQL rejects SELECT aliases in `HAVING`) without duplicating composite expressions.
3. **Zero-Dimension Queries (`dimensions: []` and `time_dimension.granularity == "none"`):** Omit `GROUP BY` in both Grain CTEs and the outer `SELECT MAX(m_i) FROM unioned_grains`.

---

## 3. Directed Multigraph Join Path Planner (`FR-302`)

### 3.1 Asymmetric Edge Weights

Every YAML relationship `A → B` registers two directed edges in the domain multigraph:

| Edge Direction | Cardinality | Weight | Phase 1 (Safe Subgraph) |
| --- | --- | --- | --- |
| `one_to_one` | `1:1` | `1.0` | Allowed |
| `many_to_one` | `N:1` | `2.0` | Allowed |
| `one_to_many` | `1:N` | `100.0` | Excluded in Phase 1 (triggers CTE split) |
| `many_to_many` | `M:N` | `∞` | Blocked unless explicit `bridge` entity or `allow_m2m: true` |

* If a relationship sets `priority: <float>` (e.g., `-0.1`) or `is_default: true` (default offset `-0.1`), add that small offset so canonical paths beat incidental equal-hop paths without overriding hop safety.
* Relationships with `exclude_from_auto_path: true` are ignored by automatic pathfinding (reachable only via explicit role prefix or `join_hints`).

### 3.2 Six-Stage Resolution Per Grain Sub-Plan

For each Grain Sub-Plan rooted at entity `R`, collect field references from **both** the DSL (`dimensions`, `time_dimension`, `where_filters`) **and** all leaf `derived` metrics' `filters`:
1. **Explicit Role Prefixes:** Field references like `shipping_address.city` or `to_customer.to_region.region_name` resolve directly along the named relationship chain without graph search. Validate each hop exists and is grain-safe (`1:1` or `N:1`).
2. **Apply `join_hints`:** For unqualified `entity.field` references matching a key in `join_hints` (e.g., `"region": "sales_order.to_customer.to_region"`), validate and lock that path.
3. **Yen's `k = 2` Shortest Path:** For remaining unqualified entities `T`:
   * Run Yen's `k = 2` shortest paths from `R` to `T` on the grain-preserving subgraph (`1:1` + `N:1` edges).
   * If 0 paths found: check if reachable via `1:N` (signal cross-grain error/handling) or return `UNREACHABLE_DIMENSION`.
   * If `cost(path_1) == cost(path_2)`: fail fast with `AMBIGUOUS_JOIN_PATH`, returning `candidate_paths` and their YAML `description`s.
4. **Prefix-Tree Merge:** Collapse all resolved edge sequences `[e1, e2, ...]` from root `R` into a single **Join Prefix Tree** so shared prefixes (e.g. `sales_order → to_customer` used by both `customer.industry` and `to_customer.to_region.region_name`) produce exactly one `JOIN`.
5. **Deterministic Path-Scoped Aliases & `virtual_view` CTEs:**
   * Root entity alias: `t_<root_entity>` (e.g. `t_sales_order`). If an entity's `physical_source` uses `virtual_view`, emit it once as a dedicated CTE `vv_<entity> AS (<virtual_view_sql>)` and scan `FROM vv_<entity> AS t_<entity>`.
   * Joined node alias: `t_<role_1>__<role_2>` (truncated + short hash suffix if exceeding 63-char MySQL/PG identifier limits).
   * Role-playing edges (`shipping_address` vs `billing_address`) yield distinct nodes (`t_shipping_address` vs `t_billing_address`), preventing duplicate table alias errors.
6. **Rewrite AST Identifiers:** Bind every dimension, filter, measure, and scan-level RLS predicate to its exact prefix-tree node alias. Emit explicit `GROUP BY` expressions (not positional `1, 2`) inside every Grain CTE.

---

## 4. Anti-Fan-Out Multi-Grain CTE Merge (`FR-303`)

### 4.1 `UNION ALL` + Outer `GROUP BY` Strategy

To guarantee 100% uniform behavior across **PostgreSQL, MySQL 8.0+, and Apache Doris** (avoiding MySQL's missing `FULL OUTER JOIN` and cleanly grouping `NULL` dimension keys):

1. Each Grain Sub-Plan compiles into a CTE (`cte_g0`, `cte_g1`, ...) that **pre-aggregates** its leaf metrics grouped by the shared dimension tuple `(d_0, d_1, ...)`, producing at most **1 row per dimension tuple**.
2. Stack the CTEs using `UNION ALL`, projecting typed `NULL` placeholders (`CAST(NULL AS ...)` per dialect) for metrics owned by other CTEs.
3. Collapse aligned dimension tuples in a final outer `SELECT` using `GROUP BY d_0, d_1, ...` and `MAX(m_i)` for each leaf metric, then evaluate any outer composite expressions (with `NULLIF`), `ORDER BY`, and `LIMIT + 1`.

**Compiled SQL Pattern (2-Grain Example: `valid_gmv` on `sales_order` + `refund_amount` on `refund` sharing conformed `customer` & `dim_date`):**

```sql
WITH
  cte_sales_order AS (
    SELECT
      t_to_customer.industry AS dim_0,
      DATE_TRUNC('month', t_to_date.calendar_date) AS dim_1,
      SUM(CASE WHEN t_sales_order.is_test = 0 AND t_sales_order.order_status IN (2, 3, 4)
               THEN t_sales_order.total_amount ELSE NULL END) AS m_valid_gmv
    FROM dwd.fact_sales_order AS t_sales_order
    LEFT JOIN dwd.dim_customer AS t_to_customer
      ON t_sales_order.customer_id = t_to_customer.customer_id
      AND (t_to_customer.tenant_id = %s)       -- scan-level RLS on joined entity
    LEFT JOIN dwd.dim_date AS t_to_date
      ON t_sales_order.dt = t_to_date.calendar_date
    WHERE (t_sales_order.tenant_id = %s)       -- scan-level RLS on root entity
      AND t_sales_order.dt >= '2026-01-01'
      AND t_sales_order.dt <  '2026-12-01'
      AND (t_to_customer.region_code = %s)
    GROUP BY
      t_to_customer.industry,
      DATE_TRUNC('month', t_to_date.calendar_date)
  ),
  cte_refund AS (
    SELECT
      t_to_customer.industry AS dim_0,
      DATE_TRUNC('month', t_to_date.calendar_date) AS dim_1,
      SUM(t_refund.refund_amt) AS m_refund_amount
    FROM dwd.fact_refund AS t_refund
    LEFT JOIN dwd.dim_customer AS t_to_customer
      ON t_refund.customer_id = t_to_customer.customer_id
      AND (t_to_customer.tenant_id = %s)
    LEFT JOIN dwd.dim_date AS t_to_date
      ON t_refund.refund_dt = t_to_date.calendar_date
    WHERE (t_refund.tenant_id = %s)
      AND t_refund.refund_dt >= '2026-01-01'
      AND t_refund.refund_dt <  '2026-12-01'
      AND (t_to_customer.region_code = %s)
    GROUP BY
      t_to_customer.industry,
      DATE_TRUNC('month', t_to_date.calendar_date)
  ),
  unioned_grains AS (
    SELECT dim_0, dim_1, m_valid_gmv, CAST(NULL AS DECIMAL(18, 4)) AS m_refund_amount FROM cte_sales_order
    UNION ALL
    SELECT dim_0, dim_1, CAST(NULL AS DECIMAL(18, 4)) AS m_valid_gmv, m_refund_amount FROM cte_refund
  ),
  final_metrics AS (                            -- emitted when having_filters are present
    SELECT
      dim_0 AS "customer.industry",
      dim_1 AS "dim_date.calendar_date",
      MAX(m_valid_gmv) AS valid_gmv,
      MAX(m_refund_amount) AS refund_amount,
      CAST(MAX(m_valid_gmv) - COALESCE(MAX(m_refund_amount), 0) AS DECIMAL(18, 4)) AS net_gmv
    FROM unioned_grains
    GROUP BY dim_0, dim_1
  )
SELECT *
FROM final_metrics
WHERE valid_gmv > %s
ORDER BY valid_gmv DESC
LIMIT 51;   -- effective_limit(50) + 1 for truncation detection
```

### 4.2 Unshared Dimension & Filter Handling Across Grains

Every queried dimension, `time_dimension`, and `where_filter` must be **strictly reachable via `1:1`/`N:1` edges** from each participating Grain CTE (either via a conformed dimension entity such as `customer`/`dim_date`, or an `N:1` link such as `refund → sales_order`). No implicit name-based matching across unrelated fact entities is performed. When a dimension/filter is unreachable from Grain B:

* **Default (`unshared_dimension_mode = "reject"`):** Fail fast with `INCOMPATIBLE_DIMENSION_GRAIN`, naming the missing dimension and the grain entity that lacks a safe join path.
* **Opt-in `null_pad`:** Grain B projects `CAST(NULL AS <dim_type>)` for that dimension; both metrics remain accurate without double-counting (appearing on separate rows when the unshared dimension is populated).
* **Opt-in `broadcast`:** Used when Grain B holds a coarser target/quota (e.g., monthly regional quota). Merge Grain A first, then `LEFT JOIN` Grain B on the shared dimension subset using **NULL-safe equality** (`IS NOT DISTINCT FROM` in PG; `<=>` in MySQL & Doris), and mark Grain B's metrics with `non_additive: true` in the response metadata so the Agent does not sum repeated quota rows.
* **Unshared `WHERE` Filters:** Reject by default (`UNSCOPED_UNSHARED_FILTER`) unless the filter specifies `scope_entity` targeting the grain that owns that dimension (preventing silent apples-to-oranges comparison).

---

## 5. Time Dimension Lowering (`FR-305`)

### 5.1 Half-Open `date_range` Compilation

Inclusive calendar `date_range: [start, end]` lowers on the **constant side** so physical columns remain unwrapped and sargable:

| Physical Column Format | `date_range: ["2026-01-01", "2026-11-30"]` Compiled Predicate |
| --- | --- |
| `date` | `col >= '2026-01-01' AND col < '2026-12-01'` |
| `datetime` / `timestamp` (naive) | `col >= '2026-01-01 00:00:00' AND col < '2026-12-01 00:00:00'` |
| `timestamptz` / UTC-stored `datetime` | Convert domain timezone (`Asia/Shanghai`) midnight bounds to UTC: `[2025-12-31 16:00:00+00, 2026-11-30 16:00:00+00)` |
| `int_yyyymmdd` | `col >= 20260101 AND col <= 20261130` |
| `string_yyyy_mm_dd` | `col >= '2026-01-01' AND col <= '2026-11-30'` |

*(Explicit ISO-8601 timestamp inputs with time components e.g. `T08:00:00` preserve exact second/microsecond precision as `[start, end)` without adding 1 day.)*

### 5.2 Time Bucketing on Non-Native Date Formats (`SELECT` / `GROUP BY`)

While `WHERE` predicates keep `int_yyyymmdd` and `string_yyyy_mm_dd` columns unwrapped for partition pruning, `SELECT` and `GROUP BY` time-bucketing expressions (`time_dimension` when `granularity not in ("none", "raw")` and `<dim>:<granularity>` entries in `dimensions`) first normalize the column to a `DATE` before applying Section 6 truncation functions:

| Physical Column Format | Normalized Date AST Input to `DATE_TRUNC` / `DATE_FORMAT` |
| --- | --- |
| `date` / `datetime` / `timestamp` | Raw `col` directly |
| `int_yyyymmdd` | PG: `TO_DATE(CAST(col AS TEXT), 'YYYYMMDD')` · MySQL: `STR_TO_DATE(CAST(col AS CHAR), '%Y%m%d')` · Doris: `STR_TO_DATE(CAST(col AS VARCHAR), '%Y%m%d')` |
| `string_yyyy_mm_dd` | PG: `TO_DATE(col, 'YYYY-MM-DD')` · MySQL: `STR_TO_DATE(col, '%Y-%m-%d')` · Doris: `CAST(col AS DATE)` |

---

## 6. Multi-Dialect AST Lowering Matrix (`FR-305`)

All SQL output is emitted via SQLGlot dialect generators—never string concatenation.

| Semantic Construct | PostgreSQL | MySQL 8.0+ | Apache Doris |
| --- | --- | --- | --- |
| **Identifier Quoting** | `"schema"."table"` | `` `schema`.`table` `` | `` `schema`.`table` `` |
| **`granularity: hour`** | `DATE_TRUNC('hour', col)` | `DATE_FORMAT(col, '%Y-%m-%d %H:00:00')` | `DATE_TRUNC(col, 'hour')` |
| **`granularity: day`** | `DATE_TRUNC('day', col)::DATE` | `DATE(col)` | `DATE_TRUNC(col, 'day')` |
| **`granularity: week`** | `DATE_TRUNC('week', col)::DATE` | `DATE(DATE_SUB(col, INTERVAL WEEKDAY(col) DAY))` | `DATE_TRUNC(col, 'week')` |
| **`granularity: month`** | `DATE_TRUNC('month', col)::DATE` | `DATE_FORMAT(col, '%Y-%m-01')` | `DATE_TRUNC(col, 'month')` |
| **`granularity: quarter`** | `DATE_TRUNC('quarter', col)::DATE` | `MAKEDATE(YEAR(col), 1) + INTERVAL ((QUARTER(col)-1)*3) MONTH` | `DATE_TRUNC(col, 'quarter')` |
| **`granularity: year`** | `DATE_TRUNC('year', col)::DATE` | `DATE_FORMAT(col, '%Y-01-01')` | `DATE_TRUNC(col, 'year')` |
| **Typed `NULL` in `UNION ALL`** | `CAST(NULL AS DOUBLE PRECISION)` / `NUMERIC` | `CAST(NULL AS DECIMAL(18,4))` / `SIGNED` | `CAST(NULL AS DOUBLE)` / `DECIMAL(18,4)` |
| **`COUNT_DISTINCT(x)`** | `COUNT(DISTINCT x)` | `COUNT(DISTINCT x)` | `COUNT(DISTINCT x)` |
| **NULL-Safe Equality (`broadcast`)** | `a IS NOT DISTINCT FROM b` | `a <=> b` | `a <=> b` |
| **Bind Placeholder** | `%s` (`psycopg` v3) | `%s` (`asyncmy`) | `%s` (`asyncmy` MySQL wire) |
