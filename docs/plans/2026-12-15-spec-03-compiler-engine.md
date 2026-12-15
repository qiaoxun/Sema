# Spec 03 Deterministic Query Compiler & Anti-Fan-Out Engine Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task.

**Goal:** Implement Spec 03 ([03-compiler-engine.md](../spec/03-compiler-engine.md))—the 7-stage deterministic DSL-to-SQL compiler (`join_planner`, `expr_compiler`, `time_compiler`, `dialect`, `cte_builder`, and `pipeline`) emitting parameterized SQL across PostgreSQL, MySQL 8.0+, and Apache Doris.

**Architecture:** `CompilerPipeline` runs inside `ComputeExecutor` (`anyio` threadpool from Spec 01) on a `DomainIR` (Spec 02). It validates the DSL via `DSLValidator`, decomposes composite/derived metrics into per-grain sub-plans, resolves `1:1`/`N:1` join trees via Yen's `k=2` + prefix-tree alias binding, lowers half-open calendar intervals, builds anti-fan-out `UNION ALL` + outer `GROUP BY` CTEs (plus `vv_*` and `final_metrics` wrappers), and renders dialect-specific SQLGlot ASTs with `%s` bind parameters. Clean protocol hooks (`RLSInjectorProtocol`, `PartitionGuardProtocol`, `ASTGuardProtocol`) allow Spec 04 to plug in without altering Spec 03 modules.

**Tech Stack:** Python 3.12 · SQLGlot · `zoneinfo` · Pydantic v2 · pytest

---

### Task 1: Directed Multigraph Join Path Planner (`join_planner.py`)

**Files:**
- Create: `src/semantic_layer/compiler/join_planner.py`
- Create: `tests/unit/test_join_planner.py`

**Step 1: Write failing tests (`tests/unit/test_join_planner.py`)**

Test:
- Role-qualified fields (`shipping_address.city`, `billing_address.city`, `to_customer.to_region.region_name`) lock exact paths without graph search and generate distinct path-scoped SQL aliases (`t_shipping_address`, `t_billing_address`, `t_to_customer__to_region`).
- Prefix-tree deduplication: `to_customer.industry` and `to_customer.to_region.region_name` share a single `t_to_customer` join node.
- `join_hints` locks a specific multi-hop path for an unqualified entity (`{"region": "sales_order.to_customer.to_region"}`).
- Yen's `k=2` shortest paths picks strictly lower-cost path (`is_default`/`priority` tie-break), rejects equal-cost ties with `DSLValidationError(AMBIGUOUS_JOIN_PATH)` listing `candidate_paths`, and raises `UNREACHABLE_DIMENSION` when no `1:1`/`N:1` path exists (signaling `reachable_via_fanout=True` if reachable via `1:N`).
- Long alias truncation (>63 chars) appends a deterministic short SHA-1 suffix.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_join_planner.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/join_planner.py`**

Implement `JoinTreeNode`, `JoinPlan`, `JoinPathPlanner.plan_for_grain(root_entity, field_refs, join_hints, domain_ir)`:
- Dijkstra + Yen's `k=2` loopless shortest path over safe edges (`cardinality in {"one_to_one", "many_to_one"}` and `not edge.exclude_from_auto_path`).
- Deterministic alias builder `_make_alias(role_chain)` (63-char limit with 8-char hash suffix).
- Parse `edge.join_on` with SQLGlot and rewrite source/target entity qualifiers to `parent_alias` / `node_alias`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_join_planner.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/join_planner.py tests/unit/test_join_planner.py
git commit -m "feat: implement directed multigraph JoinPathPlanner with Yen k=2"
```

---

### Task 2: Metric Expression Compiler (`expr_compiler.py`)

**Files:**
- Create: `src/semantic_layer/compiler/expr_compiler.py`
- Create: `tests/unit/test_expr_compiler.py`

**Step 1: Write failing tests (`tests/unit/test_expr_compiler.py`)**

Test:
- Recursive composite decomposition (`aov = valid_gmv / paying_customers`) extracts leaf metrics `{valid_gmv, paying_customers}` and builds an outer composite SQLGlot AST wrapping `/` with `CAST(left AS DOUBLE) / NULLIF(right, 0)`.
- Grain partitioning groups leaf metrics by base `entity`.
- Derived metric filter isolation: two derived metrics in the same grain with distinct filters rewrite aggregates into conditional aggregation (`SUM(CASE WHEN ... THEN ... ELSE NULL END)`, `COUNT(DISTINCT CASE WHEN ... THEN ... ELSE NULL END)`).
- Collects `1:1`/`N:1` field references from `derived` metric filters (e.g. `to_customer.tier = 'VIP'`) so `JoinPathPlanner` includes them in the grain join tree.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_expr_compiler.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/expr_compiler.py`**

Implement `CompiledLeafMetric`, `GrainMetricGroup`, `MetricCompilationPlan`, and `ExprCompiler.compile_metrics(metric_names, domain_ir)`. Normalize `COUNT_DISTINCT(x)` to `exp.Count(this=exp.Distinct(expressions=[x]))`. Rewrite aggregate nodes via SQLGlot AST transforms using path-scoped node aliases from `JoinPlan`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_expr_compiler.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/expr_compiler.py tests/unit/test_expr_compiler.py
git commit -m "feat: add Metric ExprCompiler with conditional agg and NULLIF protection"
```

---

### Task 3: Time Lowering & Multi-Dialect Date Bucketing (`time_compiler.py`)

**Files:**
- Create: `src/semantic_layer/compiler/time_compiler.py`
- Create: `tests/unit/test_time_compiler.py`

**Step 1: Write failing tests (`tests/unit/test_time_compiler.py`)**

Test:
- Half-open `[start, next_day)` lowering across `date`, `datetime`, `timestamptz` (converting `Asia/Shanghai` calendar bounds to UTC), `int_yyyymmdd` (`>= 20260101 AND <= 20261130`), `string_yyyy_mm_dd`, and ISO-8601 timestamp precision (`[start, end)` without +1 day).
- `derived_from` buffered partition predicate synthesis (`buffer_days_before=1`, `buffer_days_after=1`).
- Time bucketing AST generation (`hour`, `day`, `week`, `month`, `quarter`, `year`) across `postgresql`, `mysql`, and `doris`, including `int_yyyymmdd` / `string_yyyy_mm_dd` date-parse normalization in `SELECT`/`GROUP BY`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_time_compiler.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/time_compiler.py`**

Implement `TimeInterval`, `normalize_date_range(start_str, end_str, tz_name)`, `build_unwrapped_range_predicates(col_expr, physical_format, interval, tz_name, dialect)`, `derive_partition_interval(...)`, and `build_time_bucket_expr(col_expr, granularity, physical_format, dialect)`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_time_compiler.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/time_compiler.py tests/unit/test_time_compiler.py
git commit -m "feat: add half-open TimeCompiler and multi-dialect date bucketing"
```

---

### Task 4: Multi-Dialect Renderer & Bind Parameter Context (`dialect.py`)

**Files:**
- Create: `src/semantic_layer/compiler/dialect.py`
- Create: `tests/unit/test_dialect.py`

**Step 1: Write failing tests (`tests/unit/test_dialect.py`)**

Test:
- `BindContext` emits ordered `%s` placeholders in SQLGlot ASTs while accumulating `bind_params: list[Any]` and producing a separate readable `lineage_sql` with safely escaped literals.
- `DialectAdapter` renders valid ASTs for `postgresql`, `mysql`, and `doris`: identifier quoting (`"..."` vs `` `...` ``), typed `CAST(NULL AS ...)` placeholders, and `NULL`-safe equality (`IS NOT DISTINCT FROM` in PG vs `<=>` in MySQL/Doris).

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_dialect.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/dialect.py`**

Implement `DialectName = Literal["postgresql", "mysql", "doris"]`, `BindContext`, `sqlglot_dialect(dialect)`, `typed_null_expr(data_type, dialect)`, `null_safe_eq(left, right, dialect)`, and `render_query(ast, bind_ctx, dialect) -> tuple[str, list[Any], str]`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_dialect.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/dialect.py tests/unit/test_dialect.py
git commit -m "feat: add multi-dialect SQLGlot renderer and BindContext"
```

---

### Task 5: Anti-Fan-Out Grain CTE Builder & `UNION ALL` Merger (`cte_builder.py`)

**Files:**
- Create: `src/semantic_layer/compiler/cte_builder.py`
- Create: `tests/unit/test_cte_builder.py`

**Step 1: Write failing tests (`tests/unit/test_cte_builder.py`)**

Test:
- Single-grain query emits clean `SELECT ... GROUP BY <explicit exprs> LIMIT <limit + 1>` (with `vv_<entity>` CTE when `virtual_view` is used).
- Multi-grain query (`sales_order` + `refund` sharing conformed `customer` / `dim_date`) emits `cte_sales_order`, `cte_refund`, `unioned_grains` (`UNION ALL` with typed `NULL`s), and outer `SELECT ... MAX(m_i) ... GROUP BY dim_0, ... LIMIT <limit + 1>`.
- Unshared dimension modes:
  - `reject` (default) raises `INCOMPATIBLE_DIMENSION_GRAIN` (and `UNSCOPED_UNSHARED_FILTER` on unscoped unshared filters).
  - `null_pad` emits typed `NULL` in the grain lacking the dimension.
  - `broadcast` `LEFT JOIN`s coarser grain onto merged finer grain using `null_safe_eq` and marks broadcast metrics `non_additive=True`.
- Zero-dimension total query omits `GROUP BY` cleanly in both grain CTEs and outer `SELECT`.
- `having_filters` wraps aggregated result in `final_metrics` CTE with `WHERE <having_filters>` in the outermost `SELECT`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_cte_builder.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/cte_builder.py`**

Implement `GrainSubPlan`, `CTEBuildResult(ast, non_additive_metrics, applied_filters, metric_definitions)`, and `CTEBuilder.build(...)` assembling SQLGlot `exp.Select` / `exp.Union` / `exp.With` AST nodes cleanly.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_cte_builder.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/cte_builder.py tests/unit/test_cte_builder.py
git commit -m "feat: implement anti-fan-out CTEBuilder with UNION ALL merge and HAVING wrapper"
```

---

### Task 6: End-to-End 7-Stage `CompilerPipeline` (`pipeline.py`)

**Files:**
- Create: `src/semantic_layer/compiler/pipeline.py`
- Create: `tests/unit/test_compiler_pipeline.py`

**Step 1: Write failing tests (`tests/unit/test_compiler_pipeline.py`)**

Test end-to-end `CompilerPipeline.compile(dsl, domain_ir, dialect=..., caller_context=...)`:
- Compiles the PRD multi-dimension query, role-playing query (`shipping_address.city` + `billing_address.city`), multi-grain `sales_order + refund` query, `broadcast` quota query, `having_filters` (`valid_gmv > 100000`), `virtual_view` entity query, and zero-dimension total query across all 3 dialects (`postgresql`, `mysql`, `doris`), verifying each emitted SQL string parses cleanly back through `sqlglot.parse_one(..., read=dialect)` and produces exact `bind_params` and `effective_limit + 1`.
- Verifies Spec 04 hook protocols (`RLSInjectorProtocol`, `PartitionGuardProtocol`, `ASTGuardProtocol`) are invoked at the right pipeline stages.
- Verifies `ComputeExecutor` can execute `pipeline.compile` in a worker thread cleanly.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_compiler_pipeline.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/pipeline.py`**

Implement `RLSInjectorProtocol`, `PartitionGuardProtocol`, `ASTGuardProtocol`, `CompiledQuery` dataclass, and `CompilerPipeline.compile(...)` orchestrating all 7 stages deterministically.

**Step 4: Run full unit test suite & lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: All unit tests PASS, ruff PASS

```bash
git add src/semantic_layer/compiler/pipeline.py tests/unit/test_compiler_pipeline.py
git commit -m "feat: implement 7-stage deterministic CompilerPipeline"
```
