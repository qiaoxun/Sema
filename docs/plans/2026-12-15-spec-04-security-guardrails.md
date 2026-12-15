# Spec 04 Security Architecture & Execution Guardrails Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task.

**Goal:** Implement Spec 04 ([04-security-guardrails.md](../spec/04-security-guardrails.md))—verified JWT/HMAC `CallerContext` (`FR-401`), AES-256-GCM credential cipher (`FR-101`), fail-closed scan-level `RLSInjector` (`FR-402`), read-only `ASTGuard` + `virtual_view` hardening, per-grain `PartitionGuard` (`FR-404`), `LIMIT + 1` / 64 KB `ResultFormatter` (`FR-306`), and dialect timeout/cancellation `QueryExecutor`.

**Architecture:** `AuthMiddleware` / FastAPI dependencies extract a verified `CallerContext` (with server-derived capability flags from `caller.roles`). `CompilerPipeline` defaults to real `PartitionGuard`, `RLSInjector`, and `ASTGuard` implementations at Stages 4, 5, and 7. `QueryExecutor` runs compiled SQL with dialect-native timeouts, active `pg_cancel_backend` / `KILL QUERY` cancellation, and `ResultFormatter` truncation.

**Tech Stack:** Python 3.12 · PyJWT (`pyjwt`) · `cryptography` (AES-256-GCM) · SQLGlot · FastAPI · Pydantic v2 · pytest

---

### Task 1: `CallerContext`, JWT/HMAC Verification & Role-Derived Capabilities (`auth/context.py`)

**Files:**
- Modify: `pyproject.toml:10-28` (add `"pyjwt[crypto]>=2.9.0",`)
- Modify: `src/semantic_layer/config.py` (add `jwt_secret` / `jwt_public_key` / `jwt_algorithms`, `hmac_secret`, `unbounded_scan_roles`, `hide_sql_roles`, `strict_readonly_check`)
- Modify: `src/semantic_layer/domain/yaml_schema.py` & `src/semantic_layer/domain/ir.py` (add optional `allowed_tenants: list[str] = []` on `DomainBundle` / `DomainIR`)
- Create: `src/semantic_layer/auth/context.py`
- Modify: `src/semantic_layer/mcp_stdio.py` (reuse unified `CallerContext`)
- Create: `tests/unit/test_auth_context.py`

**Step 1: Write failing tests (`tests/unit/test_auth_context.py`)**

Test:
- Bearer JWT verification (HS256 and RS256/EdDSA or HS256 test key) extracts `tenant_id`, `sub -> user_id`, `roles`, `org_scopes` and rejects expired/invalid/missing-tenant JWTs with HTTP 401/403.
- HMAC-SHA256 signed gateway headers (`X-SL-Auth-Context`, `X-SL-Signature`, `X-SL-Timestamp`) verify valid signatures within 60s skew and reject tampered payloads or expired timestamps (>60s).
- `allow_unbounded_partition_scan` and `can_view_compiled_sql` are derived strictly server-side from `roles` vs `Settings.unbounded_scan_roles` / `Settings.hide_sql_roles` (ignoring client-supplied booleans in payload!).
- FastAPI `require_caller_context` dependency rejects unauthenticated calls with HTTP 401.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_auth_context.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.auth.context'`

**Step 3: Implement `auth/context.py` and update `config.py`, `yaml_schema.py`, `ir.py`, `mcp_stdio.py`**

Implement `CallerContext`, `AuthError(HTTPException/Exception)`, `verify_jwt_token(...)`, `verify_hmac_headers(...)`, `derive_capabilities(roles, settings)`, `extract_caller_context(request, settings)`, and `require_caller_context` FastAPI dependency.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add pyproject.toml src/semantic_layer/config.py src/semantic_layer/domain/yaml_schema.py src/semantic_layer/domain/ir.py src/semantic_layer/auth/context.py src/semantic_layer/mcp_stdio.py tests/unit/test_auth_context.py
git commit -m "feat: add verified JWT/HMAC CallerContext and server-side capability derivation"
```

---

### Task 2: AES-256-GCM Envelope Credential Cipher (`auth/crypto.py`)

**Files:**
- Create: `src/semantic_layer/auth/crypto.py`
- Create: `tests/unit/test_crypto.py`

**Step 1: Write failing tests (`tests/unit/test_crypto.py`)**

Test:
- `CredentialCipher` encrypts/decrypts plaintext secret with `aad=datasource_id.encode()`, returning `(ciphertext_blob, kid)`.
- Decryption with wrong `aad` (`datasource_id`) or tampered ciphertext fails with `InvalidTag` / `SecretDecryptionError`.
- Supports multi-key `kid` keyring for zero-downtime key rotation (`encrypt` uses active `kid`; `decrypt` selects key by stored `kid`).
- Rejects non-32-byte keys at construction.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_crypto.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/auth/crypto.py`**

Implement `SecretDecryptionError`, `CredentialCipher(keys: dict[str, bytes], active_kid: str)` using `cryptography.hazmat.primitives.ciphers.aead.AESGCM` with a fresh 12-byte (`os.urandom(12)`) nonce prepended to ciphertext.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_crypto.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/auth/crypto.py tests/unit/test_crypto.py
git commit -m "feat: add AES-256-GCM CredentialCipher with AAD and key rotation"
```

---

### Task 3: Fail-Closed Scan-Level `RLSInjector` (`compiler/rls_injector.py`)

**Files:**
- Create: `src/semantic_layer/compiler/rls_injector.py`
- Create: `tests/unit/test_rls_injector.py`

**Step 1: Write failing tests (`tests/unit/test_rls_injector.py`)**

Test:
- Domain `allowed_tenants` rejects unauthorized `tenant_id` with `DSLValidationError(error_code="TENANT_FORBIDDEN", http_status=403)`.
- Root entity `rls_policies` inject parenthesized predicates into `grain.where_predicates` via `bind_ctx.add_param(...)`.
- Joined entities in `grain.join_plan` inject RLS predicates into `grain.join_rls_predicates[node.alias]` (attached inside `JOIN ... ON ... AND (<rls>)`).
- Fail-closed `403 RLS_CONTEXT_MISSING` when `caller_context is None` or required `context_key` (`tenant_id`/`user_id`/`org_scopes`) is empty/None on any touched entity with `rls_policies`.
- `bypass_roles` skips policy cleanly; `eq` rejects multi-value tuples (`403 RLS_POLICY_MISCONFIGURED`), while `in` coerces scalar claims to 1-element tuple `IN (%s)`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_rls_injector.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/rls_injector.py`**

Implement `RLSInjector` conforming to `RLSInjectorProtocol`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_rls_injector.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/rls_injector.py tests/unit/test_rls_injector.py
git commit -m "feat: add fail-closed scan-level RLSInjector"
```

---

### Task 4: Read-Only `ASTGuard` & `virtual_view` Hardening (`compiler/ast_guard.py`)

**Files:**
- Create: `src/semantic_layer/compiler/ast_guard.py`
- Modify: `src/semantic_layer/domain/validator.py` (delegate `VAL-005` and `VAL-010` `virtual_view` checks to `ast_guard`)
- Create: `tests/unit/test_ast_guard.py`

**Step 1: Write failing tests (`tests/unit/test_ast_guard.py`)**

Test:
- `ASTGuard.validate(ast, dialect=...)` accepts valid `SELECT` / `WITH ... SELECT` / `UNION ALL` ASTs and rejects `Insert`, `Update`, `Delete`, `Drop`, `Command`, `Into`, `Set`, multi-statement `;`, and blocked UDFs (`pg_sleep`, `sleep`, `benchmark`, `dblink`, `pg_read_file`, `load_file`) with `AST_SECURITY_VIOLATION`.
- `validate_virtual_view_sql(sql, dialect=..., required_rls_columns=...)` additionally rejects system catalog schemas (`pg_catalog`, `information_schema`, `mysql`, `performance_schema`, `sys`), rejects optimizer hint comments (`/*+ ... */`), and verifies every `rls_policies[].column` is projected by the outermost `SELECT` (unless `SELECT *`).

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_ast_guard.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `ast_guard.py` and wire into `validator.py`**

Implement `ASTGuard` (conforming to `ASTGuardProtocol`) and `validate_virtual_view_sql(...)`, updating `VAL-005` / `VAL-010` in `validator.py` so publish-time and runtime share one security boundary.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/ast_guard.py src/semantic_layer/domain/validator.py tests/unit/test_ast_guard.py
git commit -m "feat: implement read-only ASTGuard and virtual_view hardening"
```

---

### Task 5: Per-Grain `PartitionGuard` (`compiler/partition_guard.py`)

**Files:**
- Create: `src/semantic_layer/compiler/partition_guard.py`
- Modify: `src/semantic_layer/compiler/pipeline.py` (pass normalized grain filter metadata / intervals to `PartitionGuardProtocol` if needed)
- Create: `tests/unit/test_partition_guard.py`

**Step 1: Write failing tests (`tests/unit/test_partition_guard.py`)**

Test:
- Accepts bounded `time_dimension.date_range` OR bounded `filters` (`eq`, `between`, `gte`/`gt` + `lte`/`lt`) on `partition.dimension` within `max_range_days`.
- Auto-derives buffered partition predicates (`dt >= start - buffer_before AND dt < end + buffer_after`) from `partition.derived_from.dimension` (e.g. `created_at`) OR from equi-joined date dimension (`partition.column = dim_date.calendar_date`).
- Honors `partition.assume_no_future_partitions=True` for lower-only bounds (capping against `today + 1 day`).
- Rejects missing/unbounded filters (`MISSING_PARTITION_FILTER`), `OR`-nested date filters (non-top-level conjunctive), and oversized ranges (`PARTITION_RANGE_EXCEEDED`), unless `caller_context.allow_unbounded_partition_scan=True`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_partition_guard.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/compiler/partition_guard.py`**

Implement `PartitionGuard` conforming to `PartitionGuardProtocol`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/compiler/partition_guard.py src/semantic_layer/compiler/pipeline.py tests/unit/test_partition_guard.py
git commit -m "feat: implement per-grain PartitionGuard with derived_from and join propagation"
```

---

### Task 6: `ResultFormatter`, `QueryExecutor` Timeout/Cancel Guardrails & Pipeline Defaults

**Files:**
- Create: `src/semantic_layer/execution/formatter.py`
- Create: `src/semantic_layer/execution/executor.py`
- Modify: `src/semantic_layer/compiler/pipeline.py` (default `PartitionGuard`, `RLSInjector`, `ASTGuard` when omitted)
- Create: `tests/unit/test_execution_guardrails.py`

**Step 1: Write failing tests (`tests/unit/test_execution_guardrails.py`)**

Test:
- `ResultFormatter`:
  - `effective_limit + 1` rows triggers `is_truncated=True, truncation_reason="ROW_LIMIT"`, returning `effective_limit` rows.
  - Cumulative serialized JSON exceeding `65536` bytes stops and sets `is_truncated=True, truncation_reason="PAYLOAD_SIZE_LIMIT"`.
  - Single row > 64 KB truncates oversized string cells (`>8192` chars with `"...[truncated]"`) so row 1 is returned instead of `rows: []`.
- `QueryExecutor`:
  - Emits dialect session timeout (`SET LOCAL statement_timeout`, `SET SESSION max_execution_time`, `SET query_timeout`) before running compiled SQL with bind params.
  - On `asyncio.TimeoutError`, spawns backend cancellation (`pg_cancel_backend` / `KILL QUERY`) and raises `QUERY_TIMEOUT` (504).
  - Read-only privilege check (`strict_readonly_check=True`) rejects accounts with `INSERT`/`UPDATE`/`DELETE`/`SUPER` grants.
- `CompilerPipeline` defaults: verify default `CompilerPipeline()` now enforces `PartitionGuard`, `RLSInjector`, and `ASTGuard` automatically without manual hook injection.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_execution_guardrails.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `formatter.py`, `executor.py`, and wire defaults into `pipeline.py`**

*(Note: verify existing `test_compiler_pipeline.py` tests pass valid `CallerContext` / bounded partition dates where `require_filter=True` or `rls_policies` are defined!)*

**Step 4: Run full unit test suite & lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: All unit tests PASS, ruff PASS

```bash
git add src/semantic_layer/execution/formatter.py src/semantic_layer/execution/executor.py src/semantic_layer/compiler/pipeline.py tests/unit/test_execution_guardrails.py tests/unit/test_compiler_pipeline.py
git commit -m "feat: add ResultFormatter, QueryExecutor timeout/cancel, and default security pipeline"
```
