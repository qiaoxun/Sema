# 04 — Security Architecture & Execution Guardrails

## 1. Caller Context & Identity Propagation (`FR-401`)

Every tool call and REST query executes under a verified `CallerContext`. **Auth fields (`tenant_id`, `user_id`, `roles`, `org_scopes`) are strictly stripped from all LLM-facing MCP/OpenAPI tool input schemas** so the model cannot forge or override identity.

### 1.1 `CallerContext` Model

```python
class CallerContext(BaseModel):
    tenant_id: str
    user_id: str
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()
    # Server-derived capabilities (never client-supplied in DSL or raw claims)
    allow_unbounded_partition_scan: bool = False
    can_view_compiled_sql: bool = True
    trace_id: str
```

* **Server-Side Capability Derivation:** `allow_unbounded_partition_scan` and `can_view_compiled_sql` are derived strictly on the server from `caller.roles` (configured via `Settings`: `SL_UNBOUNDED_SCAN_ROLES` and `SL_HIDE_SQL_ROLES`), never trusted from raw client capability booleans.
* **Domain-Level Tenant Scoping:** Domains may optionally declare `allowed_tenants: list[str]` in YAML; if omitted, all authenticated tenants are allowed and isolated at row level via `rls_policies`.

### 1.2 Transport-Specific Verification

| Transport | Mechanism | Rejection Behavior |
| --- | --- | --- |
| **OpenAPI REST & MCP Streamable HTTP** | 1. **Bearer JWT** (RS256/ES256 via JWKS or HS256) with mapped claims (`tenant_id`, `sub` → `user_id`, `roles`, `org_scopes`), **OR**<br>2. **HMAC-SHA256 Signed Gateway Header** (`X-SL-Auth-Context` base64 JSON + `X-SL-Signature` + `X-SL-Timestamp` with ≤60s skew check). | Missing token/header, expired timestamp, invalid signature, or missing `tenant_id`/`user_id` → **HTTP 401 / 403** before entering tool handlers. |
| **MCP Stdio** | Process-level startup identity loaded from environment (`SL_STDIO_AUTH_JWT` or pinned `SL_STDIO_TENANT_ID`, `SL_STDIO_USER_ID`, `SL_STDIO_ROLES`, `SL_STDIO_ORG_SCOPES`) bound once at process initialization. | Process refuses to start if `SL_STDIO_TENANT_ID` or `SL_STDIO_USER_ID` is absent. |

---

## 2. Compile-Time Row-Level Security (`FR-402`)

### 2.1 Per-Entity Scan-Level Injection

RLS is **never** applied only as an outer post-join `WHERE` clause (which can leak rows across outer joins or invert `LEFT JOIN` semantics). Instead, every entity touched in a Grain CTE receives its `rls_policies` at scan/join time:

1. **Root Fact Entity:** Injected directly into the CTE's `WHERE` clause:
   ```sql
   WHERE (<root_rls_predicates>) AND (<partition_predicates>) AND (<user_dsl_filters>)
   ```
   Explicit parenthesization guarantees that no user filter (`OR 1=1`, `neq`, etc.) can weaken or short-circuit `<root_rls_predicates>`.
2. **Joined Dimension Entities:** Injected into the `JOIN ... ON` condition (e.g., `LEFT JOIN dim_customer AS t_to_customer ON ... AND (t_to_customer.tenant_id = %s)`), ensuring unauthorized dimension rows cannot attach attributes while preserving valid fact rows. (If `join_type: inner`, the effect is identical to filtering before join.)
3. **Virtual Views:** Applied on the outer scan alias wrapping the `virtual_view` CTE/subquery so view internals cannot bypass entity RLS.
4. **Live Enum Lookup (`lookup_dimension_values` Tier 2):** Mandatory injection of the target entity's RLS predicates before executing `SELECT DISTINCT ... LIMIT k` against the warehouse.

### 2.2 Fail-Closed Policy Evaluation

For each `policy` in `entity.rls_policies` across all touched entities (root and joined):
0. **Unauthenticated Fail-Closed:** If *any* touched entity defines `rls_policies` and `caller_context is None`, abort compilation immediately with **HTTP 403 (`RLS_CONTEXT_MISSING`)**.
1. If `set(caller.roles) & set(policy.bypass_roles)` is non-empty → skip this policy for this request (log bypass in audit metadata).
2. Extract `claim_val = getattr(caller, policy.context_key)`.
3. **Fail-Closed Check:** If `claim_val` is `None`, empty string, or empty tuple `()` → abort compilation immediately with **HTTP 403 (`RLS_CONTEXT_MISSING`)**. Never omit the predicate or silently substitute `1=0`.
4. **Operator / Arity Coercion & Binding:**
   * `eq`: requires a scalar (or 1-element sequence coerced to scalar) bound via `= %s`; multi-value sequences reject with **HTTP 403 (`RLS_POLICY_MISCONFIGURED`)**.
   * `in`: accepts a non-empty sequence or coerces a scalar string to a 1-element tuple bound via `IN (%s, ...)`.

---

## 3. Read-Only AST Whitelist & `virtual_view` Safety (`FR-404`)

Both **publish-time `virtual_view` SQL** (`FR-203`) and **runtime compiled SQL ASTs** must pass a deterministic SQLGlot AST walker (`ast_guard.py`) before serialization or execution:

### 3.1 Structural Whitelist

* **Single Statement Only:** Exactly 1 parsed AST statement; reject multi-statement strings (`;`).
* **Allowed Root Nodes:** `exp.Select`, `exp.Union`, `exp.Subquery` (with `WITH` `exp.CTE` allowed).
* **Forbidden Node Types:** `Insert`, `Update`, `Delete`, `Merge`, `Create`, `Drop`, `Alter`, `Truncate`, `Grant`, `Revoke`, `Lock`, `Command`, `Transaction`, `Commit`, `Rollback`, `Into` (`SELECT ... INTO OUTFILE`), `Set` (inside compiled query body).
* **Function & Schema Allowlist / Blocklist:**
  * Explicitly block sleep/side-channel/file/network functions across all dialects: `pg_sleep`, `sleep`, `benchmark`, `pg_read_file`, `pg_ls_dir`, `lo_export`, `load_file`, `dblink`, `dblink_connect`, `query_to_xml`, `inet_client_addr`.
  * Allow only standard relational aggregates, scalar math/string/date functions, `CASE`, `CAST`, `COALESCE`, `NULLIF`.
  * **Virtual View Hardening (`VAL-005` / `VAL-010`):** Inside `virtual_view` SQL, reject references to system catalog schemas (`pg_catalog`, `information_schema`, `mysql`, `performance_schema`, `sys`), strip/reject optimizer hint comments (`/*+ ... */`), and verify the outermost `SELECT` projects every `rls_policies[].column` declared on that entity (unless `SELECT *`).

### 3.2 Parameter Binding vs. Lineage SQL

* **User Filter Literals:** All user-supplied filter values (`eq`, `neq`, `in`, `like`, etc.) and RLS claim values are transmitted to target database drivers via **bind parameters** (`%s`), eliminating SQL injection even against dialect-specific string-escaping edge cases.
* **Partition & Date Bounds:** Validated as strict ISO-8601 dates/timestamps in Python, converted to typed constants (`DATE '2026-01-01'`, `20260101`) so query planners perform static partition pruning reliably.
* **Lineage / Audit SQL:** Render a redacted/parameter-interpolated SQL representation via SQLGlot solely for `dry_run`, `explain_query_lineage`, and `query_audit_logs` (respecting `can_view_compiled_sql`).

---

## 4. Per-Grain Partition-Key Guardrails (`FR-404`)

For every Grain CTE whose base entity sets `partition.require_filter: true`:

1. **Canonical Time Normalization & Propagation:** Merge and intersect `[start, end)` bounds from `time_dimension.date_range` AND top-level `filters` (`eq`, `between`, `gte`/`gt` + `lte`/`lt`) on `partition.dimension`, `partition.derived_from.dimension`, or any equi-joined dimension column (`partition.column = dim.col`). When `partition.assume_no_future_partitions: true`, lower-only bounds cap against `today + 1 day`.
2. **Auto-Derivation (`derived_from` / Equi-Join Propagation):** If the query constrains the event timestamp (e.g., `created_at`) or an equi-joined date dimension (`dim_date.calendar_date`) without constraining `partition.column` (`dt`), inject the derived/buffered sargable predicate (`dt >= start - buffer_before AND dt < end + buffer_after`) directly into the grain's `WHERE` predicates.
3. **Top-Level Conjunctive Check:** Walk the Grain CTE's `WHERE` predicates to confirm a bounded `[lower, upper]` predicate on the unwrapped `partition.column` exists directly under the top-level `AND` spine (rejecting `OR`-nested date filters that defeat partition pruning).
4. **Span Check (`max_range_days`):** Compute `(end - start).days`; if unbounded or `> max_range_days`, reject unless `caller.allow_unbounded_partition_scan` is `True`:
   * Missing or unbounded filter → `MISSING_PARTITION_FILTER` (returns `partition_dimension`, `max_range_days`, and `suggested_fix`).
   * Span too large → `PARTITION_RANGE_EXCEEDED` (returns `requested_days`, `max_range_days`, and `suggested_fix`).

---

## 5. Result Truncation, Timeouts & Active Query Cancellation (`FR-306`, `FR-404`)

### 5.1 Accurate Truncation (`LIMIT + 1` & Byte Budget)

1. `effective_limit = min(dsl.limit or 500, datasource.max_limit_rows)` (system hard cap: `5000`).
2. Inject `LIMIT effective_limit + 1` on the outer query AST.
3. Read rows incrementally:
   * If a `(effective_limit + 1)`-th row arrives → drop it, set `is_truncated = True`, `truncation_reason = "ROW_LIMIT"`.
   * Track serialized JSON byte length per row; if adding row `k` would exceed `max_payload_bytes` (default `65536` bytes / 64 KB) → stop, set `is_truncated = True`, `truncation_reason = "PAYLOAD_SIZE_LIMIT"`. If **row 1** alone exceeds `max_payload_bytes`, truncate individual oversized string cells (`>8192` chars with `"...[truncated]"`) so at least 1 row is returned cleanly rather than `rows: []`.

### 5.2 Dialect Timeouts & Active Cancellation

To prevent runaway queries from exhausting warehouse CPU after an HTTP/MCP timeout or client disconnect:

| Dialect | Session Timeout Pre-Statement | Connection ID Capture | Active Cancel Mechanism |
| --- | --- | --- | --- |
| **PostgreSQL** | `SET LOCAL statement_timeout = '<ms>ms'` (inside read-only txn) | `conn.info.backend_pid` | Separate control query: `SELECT pg_cancel_backend(%s)` |
| **MySQL 8.0+** | `SET SESSION max_execution_time = <ms>` | `conn.thread_id()` | Separate control query: `KILL QUERY %s` |
| **Apache Doris** | `SET query_timeout = <seconds>` | `SELECT CONNECTION_ID()` (on pool acquire) | Separate control query: `KILL QUERY <conn_id>` |

Execution wrapper uses `asyncio.wait_for(..., timeout=query_timeout + 1.0)`. On `TimeoutError` or `asyncio.CancelledError`, a `finally` block spawns a bounded 2-second cancellation call to terminate the backend query before closing/recycling the connection.

---

## 6. Secret Management & Read-Only Database Hygiene (`FR-101`, Sec 6)

* **AES-256-GCM Envelope Encryption:** `datasource` credentials are encrypted using a 256-bit key derived/loaded from `SL_MASTER_KEY` (or KMS envelope key) with a fresh 96-bit random nonce per save and AAD bound to `datasource.id`. Key version (`kid`) is stored alongside ciphertext for zero-downtime key rotation.
* **Read-Only Account Verification (`FR-101`):** During DataSource test/save, run a non-destructive privilege check (e.g., `SHOW GRANTS` / `pg_roles` / `SET TRANSACTION READ ONLY` probe) and reject by default (`strict_readonly_check: bool = True` in `Settings`) if the configured database user holds `INSERT`/`UPDATE`/`DELETE`/`SUPER` privileges (with an explicit opt-out flag for local dev/eval DBs).
* **Log Redaction:** Pydantic `SecretStr` and structured logger scrubbers guarantee passwords, DSNs, JWTs, and HMAC secrets never appear in API responses, error traces, or audit logs.
