# Security Guardrails Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement verified caller identity, encrypted credentials, fail-closed compiler guardrails, bounded result delivery, and dialect-aware query cancellation while preserving the existing seven-stage compiler pipeline.

**Architecture:** Add focused auth, crypto, compiler-guard, and execution modules behind the protocols already defined in `compiler/pipeline.py`. Make `PartitionGuard`, `RLSInjector`, and `ASTGuard` secure defaults, while retaining protocol injection for tests and future adapters. Keep SQL redaction at outward response boundaries and keep database-specific timeout/cancel behavior behind an async SQLAlchemy adapter protocol.

**Tech Stack:** Python 3.12, Pydantic v2, FastAPI, PyJWT, `cryptography`, SQLGlot, SQLAlchemy async interfaces, pytest, Ruff.

---

## File map

- `src/semantic_layer/auth/context.py`: unified `CallerContext`, JWT/HMAC verification, capability derivation, FastAPI dependency, and stdio context construction.
- `src/semantic_layer/auth/crypto.py`: AES-256-GCM keyring cipher with datasource AAD and `kid` rotation.
- `src/semantic_layer/compiler/rls_injector.py`: domain tenant checks and scan-level RLS predicate injection.
- `src/semantic_layer/compiler/ast_guard.py`: read-only SQLGlot validation and `virtual_view` hardening.
- `src/semantic_layer/compiler/partition_guard.py`: per-grain partition interval extraction, propagation, and authorization.
- `src/semantic_layer/execution/formatter.py`: deterministic JSON conversion and row/payload truncation.
- `src/semantic_layer/execution/executor.py`: SQLAlchemy adapter protocol, read-only checks, dialect timeouts, and active cancellation.
- `src/semantic_layer/config.py`: security, keyring, execution, and timeout settings.
- `src/semantic_layer/domain/yaml_schema.py`, `src/semantic_layer/domain/ir.py`: tenant allowlists and datasource row limits.
- `src/semantic_layer/mcp_stdio.py`: reuse unified caller identity while preserving startup behavior.
- `src/semantic_layer/compiler/pipeline.py`: secure default guard instances and audit metadata propagation.
- `src/semantic_layer/domain/validator.py`: delegate virtual-view checks to `ASTGuard`.
- `src/semantic_layer/api/*`: redact compiled SQL at outward response boundaries.
- `tests/unit/test_auth_context.py`, `test_crypto.py`, `test_rls_injector.py`, `test_ast_guard.py`, `test_partition_guard.py`, `test_execution_guardrails.py`: focused TDD coverage.
- `tests/integration/`: container-backed PostgreSQL/MySQL/Doris adapter tests with explicit service skips.

---

### Task 1: Configuration, domain metadata, and unified caller context

**Files:**
- Modify: `pyproject.toml`
- Modify: `src/semantic_layer/config.py`
- Modify: `src/semantic_layer/domain/yaml_schema.py`
- Modify: `src/semantic_layer/domain/ir.py`
- Create: `src/semantic_layer/auth/context.py`
- Modify: `src/semantic_layer/mcp_stdio.py`
- Test: `tests/unit/test_auth_context.py`
- Test: `tests/unit/test_config.py`, `tests/unit/test_yaml_schema.py`, `tests/unit/test_ir.py`

- [ ] **Step 1: Add dependency and settings tests**

Add tests for:

```python
def test_security_settings_have_safe_defaults():
    settings = Settings(meta_db_dsn="postgresql://meta", master_key="x")
    assert settings.jwt_algorithms == ("HS256",)
    assert settings.strict_readonly_check is True
    assert settings.max_payload_bytes == 65536
    assert settings.max_query_timeout_ms >= 1000
```

Test that role lists, issuer/audience, HMAC skew, keyring JSON, query timeout bounds, and `max_payload_bytes <= 65536` validate at construction.

- [ ] **Step 2: Run the focused tests and verify failure**

Run: `.venv/bin/pytest tests/unit/test_auth_context.py tests/unit/test_config.py -v`

Expected: collection or assertion failures because the new settings and context module do not exist.

- [ ] **Step 3: Add the settings and domain fields**

Add typed settings for JWT/HMAC verification, issuer/audience, configured asymmetric key material, role lists, strict read-only checks, keyring JSON, active execution timeout, maximum timeout, default/max payload bytes, and default datasource row limit. Enforce the 64 KB payload ceiling with Pydantic validation.

Add `allowed_tenants: list[str] | None = None` to YAML/domain models, and add `max_limit_rows: int = 500` to datasource metadata. Preserve immutable/default-safe model behavior.

- [ ] **Step 4: Write caller-context tests before implementation**

Cover:

```python
def test_jwt_extracts_required_claims_and_derives_capabilities(): ...
def test_jwt_rejects_expired_missing_tenant_and_invalid_signature(): ...
def test_issuer_and_audience_are_validated_when_configured(): ...
def test_hmac_verifies_raw_json_timestamp_signature_and_accepted_encodings(): ...
def test_hmac_rejects_tampering_and_timestamp_skew(): ...
def test_client_capability_booleans_are_ignored(): ...
def test_jwt_wins_when_jwt_and_hmac_are_both_present(): ...
def test_dependency_returns_401_without_credentials(): ...
def test_stdio_prefers_jwt_then_pinned_identity(): ...
```

Use fixed keys, fixed timestamps, and a fake clock. Assert exact `401` versus `403` behavior. Assert role matching is exact and case-sensitive.

- [ ] **Step 5: Implement `auth/context.py`**

Define a frozen `CallerContext` with tenant, user, role/scope tuples, server-derived capabilities, and trace ID. Implement:

```python
def verify_jwt_token(token: str, settings: Settings) -> CallerContext: ...
def verify_hmac_headers(headers: Mapping[str, str], settings: Settings) -> CallerContext: ...
def derive_capabilities(roles: Sequence[str], settings: Settings) -> tuple[bool, bool]: ...
def extract_caller_context(request: Request, settings: Settings) -> CallerContext: ...
async def require_caller_context(request: Request) -> CallerContext: ...
```

Use constant-time HMAC comparison, reject missing/empty required claims, require configured issuer/audience, accept configured HS256 or PEM/JWK asymmetric keys, and parse roles/scopes without trusting capability flags. Return structured HTTP exceptions using the project’s existing error conventions.

- [ ] **Step 6: Replace the duplicate stdio context**

Make `mcp_stdio.py` import the unified context model. Preserve `SL_STDIO_AUTH_JWT` precedence and the pinned tenant/user fallback, but fail startup when neither source supplies a complete identity.

- [ ] **Step 7: Run focused tests and lint**

Run: `.venv/bin/pytest tests/unit/test_auth_context.py tests/unit/test_config.py tests/unit/test_mcp_stdio.py -v && .venv/bin/ruff check src/ tests/`

Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add pyproject.toml src/semantic_layer/config.py src/semantic_layer/auth/context.py src/semantic_layer/mcp_stdio.py src/semantic_layer/domain/yaml_schema.py src/semantic_layer/domain/ir.py tests/unit/test_auth_context.py tests/unit/test_config.py tests/unit/test_mcp_stdio.py
git commit -m "feat: add verified caller context and security settings"
```

---

### Task 2: AES-256-GCM credential cipher

**Files:**
- Create: `src/semantic_layer/auth/crypto.py`
- Test: `tests/unit/test_crypto.py`

- [ ] **Step 1: Write failing crypto tests**

Cover encryption/decryption with datasource AAD, wrong AAD, tampering, unknown `kid`, malformed keyring, non-32-byte keys, active-key selection, and decrypting old keys after rotation:

```python
def test_encrypt_decrypt_binds_aad_to_datasource_id(): ...
def test_wrong_aad_and_tampering_raise_secret_decryption_error(): ...
def test_key_rotation_encrypts_active_and_decrypts_previous_kids(): ...
def test_cipher_rejects_non_32_byte_keys_and_invalid_active_kid(): ...
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/pytest tests/unit/test_crypto.py -v`

Expected: `ModuleNotFoundError` for `semantic_layer.auth.crypto`.

- [ ] **Step 3: Implement the cipher**

Define `SecretDecryptionError` and `CredentialCipher(keys: dict[str, bytes], active_kid: str)`. Use `AESGCM`, generate a fresh 12-byte nonce for every encryption, prepend nonce to ciphertext, and store/return the selected `kid` with the blob. Bind `datasource_id.encode()` as AAD. Parse the approved keyring shape and validate every key is exactly 32 bytes.

- [ ] **Step 4: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_crypto.py -v && .venv/bin/ruff check src/ tests/`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/semantic_layer/auth/crypto.py tests/unit/test_crypto.py
git commit -m "feat: add AES-256-GCM credential cipher with key rotation"
```

---

### Task 3: Fail-closed scan-level RLS injection

**Files:**
- Create: `src/semantic_layer/compiler/rls_injector.py`
- Modify: `src/semantic_layer/compiler/cte_builder.py` only if join predicate storage/rendering needs a focused extension
- Modify: `src/semantic_layer/compiler/pipeline.py` only for audit metadata plumbing
- Test: `tests/unit/test_rls_injector.py`, `tests/unit/test_compiler_pipeline.py`

- [ ] **Step 1: Write failing RLS tests**

Cover allowed/denied tenants, root `WHERE` placement, joined `ON` placement, virtual-view scan aliases, missing caller context, missing/empty claims, bypass roles, `eq` scalar/one-element coercion, multi-value `eq` rejection, and scalar-to-tuple `in` coercion. Assert all values enter `BindContext` and no literal claim values are interpolated.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/pytest tests/unit/test_rls_injector.py -v`

Expected: `ModuleNotFoundError` or missing implementation failures.

- [ ] **Step 3: Implement `RLSInjector`**

Implement `inject(grain_plans, domain_ir, bind_ctx, caller_context)`. Validate `allowed_tenants` before policy processing. For every touched entity with policies, require a context and non-empty claim unless a matching exact bypass role applies. Construct parenthesized predicates using `bind_ctx.add_param`. Add root predicates to `where_predicates`; add joined predicates to `join_rls_predicates[alias]` so the renderer places them in `JOIN ... ON`. Return new plan objects where necessary and append redacted bypass audit entries.

Use existing `DSLValidationError`/`SelfHealingError` with `TENANT_FORBIDDEN`, `RLS_CONTEXT_MISSING`, and `RLS_POLICY_MISCONFIGURED`, all at HTTP 403.

- [ ] **Step 4: Wire and test pipeline placement**

Ensure joined RLS predicates are rendered inside `ON`, root predicates are parenthesized in `WHERE`, and virtual-view aliases receive outer-scan policies. Preserve bind ordering and lineage behavior.

- [ ] **Step 5: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_rls_injector.py tests/unit/test_compiler_pipeline.py -v && .venv/bin/ruff check src/ tests/`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/semantic_layer/compiler/rls_injector.py src/semantic_layer/compiler/pipeline.py src/semantic_layer/compiler/cte_builder.py tests/unit/test_rls_injector.py tests/unit/test_compiler_pipeline.py
git commit -m "feat: add fail-closed scan-level RLS injection"
```

---

### Task 4: Read-only AST guard and virtual-view hardening

**Files:**
- Create: `src/semantic_layer/compiler/ast_guard.py`
- Modify: `src/semantic_layer/domain/validator.py`
- Test: `tests/unit/test_ast_guard.py`, `tests/unit/test_validator.py`

- [ ] **Step 1: Write failing AST tests**

Cover valid `SELECT`, `WITH SELECT`, and `UNION ALL`; reject multiple statements and forbidden nodes including `Insert`, `Update`, `Delete`, `Merge`, `Create`, `Drop`, `Alter`, `Truncate`, `Grant`, `Revoke`, `Lock`, `Command`, transaction nodes, `Into`, and `Set`. Reject blocked functions and unknown functions. Test virtual views for system catalogs, optimizer hints, and missing projected RLS columns, while allowing `SELECT *`.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/pytest tests/unit/test_ast_guard.py -v`

Expected: missing-module or missing-symbol failures.

- [ ] **Step 3: Implement `ASTGuard`**

Define `validate(ast, dialect)` and `validate_virtual_view_sql(sql, dialect, required_rls_columns)`. Parse exactly one statement, walk all nodes, reject forbidden node classes, reject blocked schemas/functions/comments, and enforce the strict function allowlist. Return the validated AST or raise `AST_SECURITY_VIOLATION` with no SQL execution side effects.

- [ ] **Step 4: Delegate validator checks**

Update `VAL-005` and `VAL-010` to call the shared virtual-view validator so publish-time and runtime paths use one security boundary.

- [ ] **Step 5: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_ast_guard.py tests/unit/test_validator.py -v && .venv/bin/ruff check src/ tests/`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/semantic_layer/compiler/ast_guard.py src/semantic_layer/domain/validator.py tests/unit/test_ast_guard.py tests/unit/test_validator.py
git commit -m "feat: enforce read-only AST and virtual-view guardrails"
```

---

### Task 5: Per-grain partition guard and secure pipeline defaults

**Files:**
- Create: `src/semantic_layer/compiler/partition_guard.py`
- Modify: `src/semantic_layer/compiler/pipeline.py`
- Test: `tests/unit/test_partition_guard.py`, `tests/unit/test_compiler_pipeline.py`

- [ ] **Step 1: Write failing partition tests**

Cover bounded date ranges, top-level `eq`/`between`/paired comparison filters, intersection of multiple bounds, `derived_from`, equi-joined date propagation, buffer-before/after, lower-only bounds with `assume_no_future_partitions`, OR-nested rejection, oversized ranges, missing filters, and unbounded-role bypass.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/pytest tests/unit/test_partition_guard.py -v`

Expected: missing-module or missing-symbol failures.

- [ ] **Step 3: Implement interval extraction and guard enforcement**

Implement an injectable clock, timezone-aware date normalization, top-level conjunctive predicate inspection, half-open interval intersection, derived/equi-join propagation, and max-span validation. Add generated predicates directly to each affected grain’s `where_predicates`. Use `MISSING_PARTITION_FILTER` and `PARTITION_RANGE_EXCEEDED` structured errors. Permit bypass only for `allow_unbounded_partition_scan=True`.

- [ ] **Step 4: Make secure guards pipeline defaults**

Change `CompilerPipeline.__init__` so omitted hooks instantiate `PartitionGuard`, `RLSInjector`, and `ASTGuard`. Keep explicit injected hooks unchanged for tests. Add datasource max-limit handling and propagate audit metadata without changing existing SQL bind ordering.

- [ ] **Step 5: Update regression fixtures**

Update existing pipeline fixtures with valid `CallerContext` objects and bounded filters wherever domains require partition or RLS enforcement. Add assertions that bare `CompilerPipeline()` rejects unsafe requests.

- [ ] **Step 6: Run unit suite and lint**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/semantic_layer/compiler/partition_guard.py src/semantic_layer/compiler/pipeline.py tests/unit/test_partition_guard.py tests/unit/test_compiler_pipeline.py
git commit -m "feat: enforce per-grain partition guardrails by default"
```

---

### Task 6: Result formatting, SQL redaction, and executor guardrails

**Files:**
- Create: `src/semantic_layer/execution/formatter.py`
- Create: `src/semantic_layer/execution/executor.py`
- Modify: `src/semantic_layer/api/agent_router.py`, `src/semantic_layer/api/mcp_server.py`, and any actual response serializer found during implementation
- Test: `tests/unit/test_execution_guardrails.py`

- [ ] **Step 1: Write failing formatter tests**

Cover `LIMIT + 1` row detection, cumulative 64 KB budget, single-row oversized string-cell truncation, and deterministic Decimal/date/UUID/bytes conversion. Assert formatter never returns an empty result solely because row 1 exceeded the budget.

- [ ] **Step 2: Write failing executor tests**

Use fake SQLAlchemy-compatible connections and adapters to assert timeout setup for PostgreSQL, MySQL, and Doris; bound SQL execution; backend ID capture; active cancel calls; timeout mapping to 504; cancellation cleanup; and strict read-only privilege rejection.

- [ ] **Step 3: Run tests and verify failure**

Run: `.venv/bin/pytest tests/unit/test_execution_guardrails.py -v`

Expected: missing-module or missing-symbol failures.

- [ ] **Step 4: Implement `ResultFormatter`**

Implement incremental formatting with a configurable limit that cannot exceed 64 KB. Serialize values deterministically, count encoded JSON bytes, drop the sentinel row, truncate string cells over 8192 characters with `...[truncated]`, and return rows plus `is_truncated` and `truncation_reason`.

- [ ] **Step 5: Implement executor protocols and dialect strategies**

Define adapter protocols for execution, timeout setup, connection-ID capture, cancellation, and privilege checks. Implement:

```python
# PostgreSQL: SET LOCAL statement_timeout = '<ms>ms'
# MySQL: SET SESSION max_execution_time = <ms>
# Doris: SET query_timeout = <seconds>
```

Wrap execution in `asyncio.wait_for(..., timeout=query_timeout + 1.0)`. On timeout or cancellation, invoke a bounded two-second cancel operation before releasing the connection. Raise `QUERY_TIMEOUT` only for timeouts; preserve `CancelledError` for client disconnects.

- [ ] **Step 6: Add read-only privilege checks and SQL redaction**

Reject `INSERT`, `UPDATE`, `DELETE`, and `SUPER` grants when strict mode is enabled. Add serializer helpers that replace SQL and SQL-bearing error fields with `None` or a fixed redacted marker when `can_view_compiled_sql` is false. Never log secrets, claim values, or unauthorized SQL.

- [ ] **Step 7: Run unit tests and lint**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`

Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add src/semantic_layer/execution/formatter.py src/semantic_layer/execution/executor.py src/semantic_layer/api tests/unit/test_execution_guardrails.py
git commit -m "feat: add bounded result formatting and query cancellation"
```

---

### Task 7: Database integration tests and final verification

**Files:**
- Create: `tests/integration/conftest.py`
- Create: `tests/integration/test_postgres_guardrails.py`
- Create: `tests/integration/test_mysql_guardrails.py`
- Create: `tests/integration/test_doris_guardrails.py`
- Modify: `pyproject.toml` for pytest markers and integration dependencies only if required

- [ ] **Step 1: Add explicit integration fixtures**

Provide environment-controlled SQLAlchemy URLs, container/service availability checks, and `pytest.mark.integration`. Skip unavailable services with an explicit reason; never silently convert an integration test to a unit test.

- [ ] **Step 2: Add PostgreSQL and MySQL coverage**

Verify timeout session setup, bound parameters, read-only privilege inspection, and active cancellation using test doubles where the live service cannot safely expose a backend-control operation.

- [ ] **Step 3: Add Doris coverage**

Verify the adapter contract, timeout command, connection-ID capture, and `KILL QUERY` path when a Doris service is available. Otherwise report a clear skip.

- [ ] **Step 4: Run complete verification**

Run:

```bash
.venv/bin/pytest tests/unit -v
.venv/bin/pytest tests/integration -m integration -v
.venv/bin/ruff check src/ tests/
.venv/bin/pytest --cov=src --cov-report=term-missing
bandit -r src/
```

Expected: unit tests and Ruff pass; integration tests either pass or show explicit service skips; changed-code coverage is at least 80%; Bandit reports no unresolved high-severity issue.

- [ ] **Step 5: Review the complete diff**

Run `git diff main...HEAD` or, if no feature branch exists, `git diff HEAD` and inspect all changed files for secret leakage, permissive fallback behavior, mutation of caller-owned structures, unbounded queries, and missing outward SQL redaction.

- [ ] **Step 6: Commit verification-only changes if needed**

```bash
git add tests/integration pyproject.toml
git commit -m "test: add database guardrail integration coverage"
```

## Self-review checklist

- Spec coverage: identity, crypto, RLS, AST, partitioning, execution, formatting, cancellation, redaction, read-only checks, and testing are each assigned to tasks.
- Placeholder scan: no unresolved placeholders or unspecified implementation step remains.
- Type consistency: all guards use the existing pipeline protocols; `CallerContext` is unified before pipeline defaults consume it; executor behavior is isolated behind adapter protocols.
- Scope: no live JWKS, ClickHouse adapter, or unrelated refactor is included.
