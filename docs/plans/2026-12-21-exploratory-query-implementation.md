# Exploratory Aggregation Queries Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add an authorization-gated `execute_exploratory_query` tool for safe, single-root ad hoc aggregations over explicitly published semantic-model fields.

**Architecture:** Preserve `execute_semantic_query` and add a separate strict DSL, validator, and single-root compiler. Reuse the published `DomainIR`, safe JOIN planner, shared partition guard, RLS injector, SQLGlot AST guard, query executor, audit mechanisms, and REST/MCP transport structure. Exploration is disabled unless global role capability, Domain policy, Entity policy, and field policy all allow it.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, SQLGlot, PostgreSQL/MySQL/Doris drivers, MCP, pytest, React 19, TypeScript, TanStack Query, Vitest, Playwright.

---

## Agreed implementation decisions

- Any Entity with `entity.exploratory.enabled: true` may be a `root_entity`; there is no new fact/dimension classification.
- `root_entity` is explicit and every aggregation field belongs to it. Joined entities can only supply dimensions and filters.
- Use exactly one root Entity per request. No cross-root arithmetic or custom expressions.
- Global capability derives from `SL_EXPLORATORY_QUERY_ROLES`; empty is deny-by-default. Domain role policy is an additional restriction.
- An Entity’s `exploratory.enabled`, a measure’s `allow_exploratory`, and all new Domain settings default to disabled or restrictive values.
- Visible non-sensitive root dimensions may support `count_non_null`, `count_distinct`, `min`, and `max`, by type. A physical primary key is not addressable unless it is also modeled as such a dimension.
- `sum` and `avg` require an exploratory-enabled numeric measure. All aggregation functions are whitelisted.
- Sensitive or hidden dimensions fail closed in every user-controlled request position.
- Mandatory filters are applied as query-level predicates. Equivalent conditions deduplicate; recognized contradictions fail; all other predicates combine with `AND`.
- One shared `PartitionConstraintContext` will serve governed and exploratory compilers. Preserve current governed partition behavior before adding exploration.
- REST routes accept raw JSON mappings and validate inside `AgentToolService`, so malformed exploratory DSL is audited once. MCP uses the same service boundary.
- The feature ships across REST, HTTP MCP, stdio MCP, model discovery, model-editor/system-settings UI, and Playground.

## Baseline and execution rules

1. Work in a new worktree. Do not reset or clean unrelated edits.
2. First run and record the baseline:

   ```bash
   cd backend && ../.venv/bin/pytest tests/unit -q
   cd ../frontend && pnpm test && pnpm typecheck && pnpm build
   ```

3. Run focused tests after each task. Before every commit run `git diff --check`.
4. Never build SQL through string interpolation. Construct SQLGlot expressions and bind all values.
5. Keep governed request and response contracts compatible. Existing `execute_semantic_query` tests must remain green after partition refactoring.

## Task 1: Add disabled-by-default exploratory model policy

**Files:**
- Modify: `backend/src/semantic_layer/domain/yaml_schema.py`
- Modify: `backend/src/semantic_layer/domain/ir.py`
- Modify: `backend/src/semantic_layer/domain/validator.py`
- Test: `backend/tests/unit/test_yaml_schema.py`
- Test: `backend/tests/unit/test_ir.py`
- Test: `backend/tests/unit/test_validator.py`

**Step 1: Write failing model/schema tests.** Cover parsing an existing bundle without exploratory fields, an enabled Domain/Entity/measure, invalid non-positive limits, an unknown mandatory-filter field, and a mandatory filter whose value is incompatible with the modeled field.

**Step 2: Run the focused tests.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_yaml_schema.py tests/unit/test_ir.py tests/unit/test_validator.py -q
```

Expected: failures for missing exploratory policy fields and validation.

**Step 3: Add strict YAML models.** Add disabled defaults and keep policy names explicit:

```python
class ExploratoryQueryPolicy(_StrictYAMLModel):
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

class EntityExploratoryPolicy(_StrictYAMLModel):
    enabled: bool = False
    mandatory_filters: list[MandatoryFilterDef] = Field(default_factory=list)
```

Add `exploratory_queries` to `DomainBundle`, `exploratory` to `EntityDef`, and `allow_exploratory: bool = False` to `MeasureDef`. Carry these fields into immutable `DomainIR`/`EntityIR`/measure representations and serialization.

**Step 4: Add publication validation.** Validate mandatory filter field references and filter type compatibility against the Entity. Enforce platform caps in validation constants, not only at request time. Existing bundles must resolve as exploration-disabled.

**Step 5: Run focused tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_yaml_schema.py tests/unit/test_ir.py tests/unit/test_validator.py -q
git add backend/src/semantic_layer/domain backend/tests/unit/test_yaml_schema.py backend/tests/unit/test_ir.py backend/tests/unit/test_validator.py
git commit -m "feat: add exploratory model policies"
```

## Task 2: Derive the global exploration capability from verified roles

**Files:**
- Modify: `backend/src/semantic_layer/config.py`
- Modify: `backend/src/semantic_layer/auth/context.py`
- Test: `backend/tests/unit/test_config.py`
- Test: `backend/tests/unit/test_auth_context.py`

**Step 1: Write failing tests.** Verify an empty `SL_EXPLORATORY_QUERY_ROLES` grants no caller capability; a configured role grants it; JWT, HMAC/local, and pinned stdio identity creation all derive the same capability from verified `roles`.

**Step 2: Implement the configuration and context property.** Add a CSV-decoded setting:

```python
exploratory_query_roles: Annotated[tuple[str, ...], NoDecode] = ()
```

Add `can_execute_exploratory_query: bool = False` to `CallerContext`; populate it exclusively inside `derive_capabilities`:

```python
"can_execute_exploratory_query": bool(role_set & set(settings.exploratory_query_roles))
```

Do not accept this value from headers, JWT claims, MCP arguments, or the UI.

**Step 3: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_config.py tests/unit/test_auth_context.py -q
git add backend/src/semantic_layer/config.py backend/src/semantic_layer/auth/context.py backend/tests/unit/test_config.py backend/tests/unit/test_auth_context.py
git commit -m "feat: derive exploratory query capability"
```

## Task 3: Define the strict exploratory request and response contracts

**Files:**
- Create: `backend/src/semantic_layer/domain/exploratory_dsl.py`
- Modify: `backend/src/semantic_layer/retrieval/models.py`
- Test: `backend/tests/unit/test_exploratory_dsl.py`

**Step 1: Write failing schema tests.** Cover unknown fields, missing `purpose`, unsafe/duplicate aliases, field required/forbidden rules for each function, invalid HAVING operations, invalid order direction, and bounds for collections/limit.

**Step 2: Implement strict models.** Keep this separate from `SemanticQueryDSL`:

```python
class ExploratoryAggregationDSL(_StrictModel):
    function: Literal["count_rows", "count_non_null", "count_distinct", "sum", "avg", "min", "max"]
    field: str | None = None
    alias: str
    filters: list[FilterConditionDSL] = Field(default_factory=list)

class ExploratoryQueryDSL(_StrictModel):
    domain: str
    root_entity: str
    purpose: ExploratoryPurposeDSL
    aggregations: list[ExploratoryAggregationDSL] = Field(min_length=1)
    dimensions: list[str] = Field(default_factory=list)
    time_dimension: TimeDimensionDSL | None = None
    filters: list[FilterConditionDSL] = Field(default_factory=list)
    having: list[FilterConditionDSL] = Field(default_factory=list)
    join_hints: dict[str, str] = Field(default_factory=dict)
    order_by: list[OrderByDSL] = Field(default_factory=list)
    limit: int = Field(default=500, ge=1, le=5000)
    dry_run: bool = False
```

Require `field is None` for `count_rows`, and non-empty `field` for every other function. Validate aliases with a conservative identifier regex. Define exploratory response/lineage models with `query_type="exploratory"`, `governance_status="unverified"`, normalized plan, root Entity, join paths, mandatory policy names, caveats, and SQL visibility-compatible lineage.

**Step 3: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_exploratory_dsl.py -q
git add backend/src/semantic_layer/domain/exploratory_dsl.py backend/src/semantic_layer/retrieval/models.py backend/tests/unit/test_exploratory_dsl.py
git commit -m "feat: add exploratory query contracts"
```

## Task 4: Extract a compatible shared partition context

**Files:**
- Create: `backend/src/semantic_layer/compiler/partition_context.py`
- Modify: `backend/src/semantic_layer/compiler/partition_guard.py`
- Modify: `backend/src/semantic_layer/compiler/pipeline.py`
- Test: `backend/tests/unit/test_partition_guard.py`
- Create: `backend/tests/unit/test_partition_context.py`

**Step 1: Characterize current behavior first.** Add tests that assert the existing governed pipeline still rejects missing partition filters, rejects over-range requests, permits authorized unbounded scans, derives eligible intervals, and keeps predicate placement unchanged.

**Step 2: Introduce context and adapters.** Create a metric-independent object containing resolved time reference/range, resolved query-level filters, an optional stricter range cap, and the caller’s unbounded-scan capability. Provide a `from_validated_dsl(...)` adapter for the governed pipeline.

**Step 3: Refactor only the guard boundary.** Keep existing interval derivation logic in `PartitionGuard`; change its public core to consume `PartitionConstraintContext`. Update `CompilerPipeline.compile()` to construct the governed adapter immediately before its existing Stage 4 call. Do not duplicate partition enforcement.

**Step 4: Run regression and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_partition_guard.py tests/unit/test_compiler_pipeline.py tests/unit/test_execution_guardrails.py -q
git add backend/src/semantic_layer/compiler/partition_context.py backend/src/semantic_layer/compiler/partition_guard.py backend/src/semantic_layer/compiler/pipeline.py backend/tests/unit/test_partition_guard.py backend/tests/unit/test_partition_context.py
git commit -m "refactor: share partition constraint context"
```

## Task 5: Validate and normalize exploratory queries

**Files:**
- Create: `backend/src/semantic_layer/compiler/exploratory_validator.py`
- Test: `backend/tests/unit/test_exploratory_validator.py`

**Step 1: Write failing validator tests.** Cover every gate: global capability, Domain enablement, Domain roles, Entity enablement, platform/Domain minimum limits, field membership, root-only aggregates, measure enablement, numeric requirements, hidden/sensitive field rejection, time/dimension/filter resolution, HAVING alias-only rules, and canonical output-name collisions.

**Step 2: Add mandatory-filter tests.** Verify equal `eq` predicates deduplicate; `eq`/`neq`, non-overlapping `in`, and disjoint `between` fail as `MANDATORY_FILTER_CONFLICT`; conditions outside supported contradiction detection combine with `AND`. Assert hidden filter values never appear in returned normalized data.

**Step 3: Implement normalized output.** Return a typed `ValidatedExploratoryQuery` containing resolved root Entity, aggregation field refs, resolved dimensions, top-level and aggregation filter refs, having/order specs, effective caps, mandatory policy names, and a `PartitionConstraintContext` source. Use the published `DomainIR`; never use frontend discovery output as authority.

**Step 4: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_exploratory_validator.py -q
git add backend/src/semantic_layer/compiler/exploratory_validator.py backend/tests/unit/test_exploratory_validator.py
git commit -m "feat: validate exploratory queries"
```

## Task 6: Compile a one-root aggregate query safely

**Files:**
- Create: `backend/src/semantic_layer/compiler/exploratory_pipeline.py`
- Test: `backend/tests/unit/test_exploratory_pipeline.py`

**Step 1: Write AST-level tests before implementation.** Assert safe path prefix reuse, role hints, ambiguous paths, fan-out rejection including explicit hints, exploratory join-depth limit, bind parameters, and root vs joined RLS placement.

**Step 2: Add aggregate tests.** For PostgreSQL, MySQL, and Doris snapshots verify:

- `count_rows` is `COUNT(*)` without aggregation filters and `COUNT(CASE WHEN ... THEN 1 END)` with them, returning zero on an empty aggregate input;
- `count_non_null` and `count_distinct` use conditional values;
- `sum` uses `CASE ... ELSE 0`;
- `avg`, `min`, and `max` use `CASE ... ELSE NULL`;
- top-level and mandatory filters go to `WHERE`, aggregation filters remain inside aggregate expressions;
- outer `exploratory_result` applies alias HAVING, order, and `limit + 1`.

**Step 3: Implement with SQLGlot.** Collect every needed reference, call `JoinPathPlanner.plan_for_grain(root_entity, ...)`, create a single `GrainSubPlan`, pass shared partition context and `RLSInjector`, and build a core `SELECT ... GROUP BY`. Wrap it in an `exploratory_result` CTE for HAVING/order/limit. Call `ASTGuard.validate` before `render_query`.

**Step 4: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_exploratory_pipeline.py tests/unit/test_join_planner.py tests/unit/test_rls_injector.py tests/unit/test_ast_guard.py -q
git add backend/src/semantic_layer/compiler/exploratory_pipeline.py backend/tests/unit/test_exploratory_pipeline.py
git commit -m "feat: compile exploratory aggregations"
```

## Task 7: Implement audited service execution

**Files:**
- Modify: `backend/src/semantic_layer/service/agent_service.py`
- Modify: `backend/src/semantic_layer/storage/audit.py` if its payload model is restrictive
- Modify: `backend/src/semantic_layer/observability.py`
- Test: `backend/tests/unit/test_agent_service.py`
- Create: `backend/tests/unit/test_exploratory_query_service.py`

**Step 1: Write failing service tests.** Test raw mapping validation happens inside the audited service boundary; invalid requests, guardrail failures, success, dry run, execution failure, and adapter failures each emit one event. Assert no payload leaks secrets/SQL/RLS claims and normalized equivalent queries share a fingerprint.

**Step 2: Implement service method.** Add:

```python
async def execute_exploratory_query(
    self, raw_payload: Mapping[str, Any], caller: CallerContext
) -> ExecuteExploratoryQueryResponse: ...
```

Parse the DSL inside its `try`/audit boundary, resolve an adapter/dialect, compile through `ExploratoryCompilerPipeline`, execute via existing `QueryExecutor` unless `dry_run`, and return the explicit unverified response. Honor `caller.can_view_compiled_sql` exactly as governed queries do.

**Step 3: Add bounded telemetry.** Add only stable labels such as tool/query type, dialect, outcome category. Do not add domain/entity/field/user/question as Prometheus labels.

**Step 4: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_agent_service.py tests/unit/test_exploratory_query_service.py tests/unit/test_observability.py -q
git add backend/src/semantic_layer/service/agent_service.py backend/src/semantic_layer/storage/audit.py backend/src/semantic_layer/observability.py backend/tests/unit/test_agent_service.py backend/tests/unit/test_exploratory_query_service.py
git commit -m "feat: execute and audit exploratory queries"
```

## Task 8: Expose authorized discovery metadata

**Files:**
- Modify: `backend/src/semantic_layer/retrieval/models.py`
- Modify: `backend/src/semantic_layer/retrieval/model_details.py`
- Test: `backend/tests/unit/test_model_details_and_enum_lookup.py`

**Step 1: Write failing tests.** Verify capable callers see one optional `exploratory` block containing effective Entity availability, eligible dimensions/functions, enabled measures/functions, and effective limits. Verify unauthorized callers see none of it, and hidden/sensitive/disabled fields never appear.

**Step 2: Implement an additive response block.** Preserve existing fields for old clients. Derive allowed functions server-side from field role and data type, not from client input. Expose relationship role prefixes already available to the existing model-details output.

**Step 3: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_model_details_and_enum_lookup.py -q
git add backend/src/semantic_layer/retrieval/models.py backend/src/semantic_layer/retrieval/model_details.py backend/tests/unit/test_model_details_and_enum_lookup.py
git commit -m "feat: expose exploratory model metadata"
```

## Task 9: Add REST and MCP protocol parity

**Files:**
- Modify: `backend/src/semantic_layer/api/agent_router.py`
- Modify: `backend/src/semantic_layer/api/mcp_server.py`
- Modify: `backend/src/semantic_layer/mcp_stdio.py`
- Test: `backend/tests/unit/test_agent_api_parity.py`
- Test: `backend/tests/unit/test_mcp_server.py`
- Test: `backend/tests/unit/test_mcp_stdio.py`

**Step 1: Write failing protocol tests.** Verify REST, HTTP MCP, and stdio proxy each expose the sixth tool; verify valid responses, error codes, trace IDs, and SQL redaction match. Include malformed object payloads and assert an audit event occurs once.

**Step 2: Add REST raw-body handling.** Do not type the endpoint argument as `ExploratoryQueryDSL`; read the JSON body, require an object mapping, and forward it to the service. Convert body/envelope failures to sanitized `AgentServiceError` through the same audited path.

**Step 3: Register MCP and stdio tools.** Place the HTTP MCP tool beside `execute_semantic_query`; call `service.execute_exploratory_query(dsl, caller)`. Add matching local/proxy stdio forwarding with the same route and tool name.

**Step 4: Run tests and commit.**

```bash
cd backend && ../.venv/bin/pytest tests/unit/test_agent_api_parity.py tests/unit/test_mcp_server.py tests/unit/test_mcp_stdio.py -q
git add backend/src/semantic_layer/api/agent_router.py backend/src/semantic_layer/api/mcp_server.py backend/src/semantic_layer/mcp_stdio.py backend/tests/unit/test_agent_api_parity.py backend/tests/unit/test_mcp_server.py backend/tests/unit/test_mcp_stdio.py
git commit -m "feat: expose exploratory query tool"
```

## Task 10: Add modeling and system-settings UI support

**Files:**
- Modify: `frontend/src/lib/adminApi.ts`
- Modify: `frontend/src/lib/api.ts`
- Modify: `frontend/src/components/models/EntityEditor.tsx`
- Modify: `frontend/src/components/models/MetricsGlossaryEditor.tsx`
- Modify: `frontend/src/pages/SystemSettingsPage.tsx`
- Modify: `frontend/src/lib/i18n.tsx`
- Test: `frontend/src/__tests__/models-studio.test.tsx`
- Test: `frontend/src/__tests__/system-settings.test.tsx`

**Step 1: Write component tests.** Test disabled defaults, Entity enablement, named mandatory filters, measure `allow_exploratory`, Domain limits, validation errors, and global role editing. Verify Chinese and English labels.

**Step 2: Extend YAML/API types and editors.** Add controls that edit only the agreed YAML fields and preserve unknown/legacy model sections. Make the global-role setting match the backend setting exactly; do not duplicate backend authorization decisions in the UI.

**Step 3: Run frontend tests and commit.**

```bash
cd frontend && pnpm test -- models-studio.test.tsx system-settings.test.tsx && pnpm typecheck
git add frontend/src/lib/adminApi.ts frontend/src/lib/api.ts frontend/src/components/models frontend/src/pages/SystemSettingsPage.tsx frontend/src/lib/i18n.tsx frontend/src/__tests__/models-studio.test.tsx frontend/src/__tests__/system-settings.test.tsx
git commit -m "feat: configure exploratory query policies"
```

## Task 11: Add the Playground exploratory mode

**Files:**
- Modify: `frontend/src/lib/agentApi.ts`
- Modify: `frontend/src/pages/PlaygroundPage.tsx`
- Create: `frontend/src/components/playground/ExploratoryDslBuilderPanel.tsx`
- Modify: `frontend/src/components/playground/QueryResultPanel.tsx`
- Modify: `frontend/src/lib/i18n.tsx`
- Test: `frontend/src/__tests__/playground-and-audit.test.tsx`

**Step 1: Write failing UI tests.** Cover mode selection, separate governed/exploratory state, root selection, field/function compatibility, aggregation-level versus top-level filters, HAVING aliases, dry run request, raw DSL errors, lack of fields when metadata is unavailable, and mandatory `UNVERIFIED` result treatment.

**Step 2: Add typed API mutation.** Add an `executeExploratoryQuery` function and TanStack Query mutation; keep governed semantic API types unchanged.

**Step 3: Build a separate exploratory panel.** Use discovery metadata only to populate options. Support purpose, aggregates, filters, time, HAVING, ordering, hints, and raw JSON. Never render sensitive/hidden/disabled fields from a stale cache.

**Step 4: Render governance metadata.** For exploratory results always show the warning, normalized plan, joins, mandatory policy names, caveats, and SQL only when server returned it. Governed result rendering must not regress.

**Step 5: Run tests, typecheck, build, and commit.**

```bash
cd frontend && pnpm test -- playground-and-audit.test.tsx && pnpm typecheck && pnpm build
git add frontend/src/lib/agentApi.ts frontend/src/pages/PlaygroundPage.tsx frontend/src/components/playground/ExploratoryDslBuilderPanel.tsx frontend/src/components/playground/QueryResultPanel.tsx frontend/src/lib/i18n.tsx frontend/src/__tests__/playground-and-audit.test.tsx
git commit -m "feat: add exploratory query playground"
```

## Task 12: Verify integration, security, and compatibility

**Files:**
- Create: `backend/tests/integration/test_exploratory_query_executor.py`
- Modify: `frontend/e2e/smoke.spec.ts` or create `frontend/e2e/exploratory-query.spec.ts`
- Modify: `README.md` (Agent tools and governance documentation)
- Modify: `docs/spec/` only if a formal API/DSL spec is maintained there

**Step 1: Add PostgreSQL integration tests.** Use a controlled schema to verify aggregate values, query-level versus conditional filters, RLS, mandatory filters, partition rejection/range cap, timeout/cancellation, `limit + 1`, dry run, and zero count semantics.

**Step 2: Add E2E flow.** Publish an eligible model, configure an authorized role, perform dry run then execution in Playground, verify `UNVERIFIED`; repeat as unauthorized and verify denial/no exposed fields.

**Step 3: Run full verification.**

```bash
cd backend && ../.venv/bin/pytest tests/unit -q && ../.venv/bin/pytest tests/integration -q
cd ../frontend && pnpm test && pnpm typecheck && pnpm build && pnpm test:e2e
```

Integration/E2E suites may require explicit Docker services and should retain existing safe skip behavior when unavailable.

**Step 4: Review and commit.** Run a security review for role escalation, raw-body parsing, field disclosure, RLS placement, filter conflicts, SQL redaction, and audit duplication. Then:

```bash
git add backend/tests/integration frontend/e2e README.md docs/spec
git commit -m "test: verify exploratory query workflows"
```

## Final acceptance checklist

- [ ] Existing governed queries and partition behavior are unchanged.
- [ ] New models and settings deny exploration by default.
- [ ] Root Entity, measures, dimensions, filters, and paths are validated from the published server model.
- [ ] Sensitive/hidden fields never enter user-controlled exploration SQL or discovery output.
- [ ] RLS, mandatory filters, partition limits, read-only enforcement, timeout, cancellation, and truncation apply to dry runs/executions as specified.
- [ ] REST, HTTP MCP, and stdio MCP are behaviorally equivalent.
- [ ] Invalid/blocked requests are sanitized and audited exactly once.
- [ ] Playground shows only authorized fields and always labels results as unverified.
- [ ] Backend tests, frontend tests/typecheck/build, and configured integration/E2E tests pass.
