# Security Architecture and Execution Guardrails Design

## Status

Approved through collaborative design review on 2026-12-15. This document refines `docs/plans/2026-12-15-spec-04-security-guardrails.md` for the current repository architecture.

## Goal

Implement Spec 04 security guardrails without weakening the existing seven-stage compiler pipeline. Every REST, MCP, and direct execution path must use verified caller identity, fail-closed tenant and row-level security, read-only SQL validation, bounded partition scans, bounded result delivery, and active query cancellation.

## Decisions

- Accept either verified Bearer JWT or verified HMAC gateway headers. Prefer JWT when both are present.
- Validate JWT signature, expiry, required `tenant_id` and `sub` claims, and conditionally validate configured issuer and audience claims.
- Support HS256 and configured PEM/JWK asymmetric keys, without live JWKS fetching in this release.
- HMAC headers contain raw UTF-8 JSON. Verify `timestamp + "." + raw_json` with HMAC-SHA256, accept hex and standard or URL-safe base64 signatures, and enforce a 60-second timestamp window.
- MCP stdio prefers `SL_STDIO_AUTH_JWT`, then falls back to pinned environment identity.
- Roles and tenants use exact, case-sensitive matching. No hierarchy or wildcards.
- `allowed_tenants` absent or empty means all authenticated tenants; otherwise membership is exact.
- Use a base64-encoded JSON keyring with `active_kid` and `keys`, retaining `master_key` only for compatibility.
- Support PostgreSQL, MySQL, and Apache Doris execution behavior. ClickHouse is deferred.
- Use async SQLAlchemy adapters behind a narrow protocol.
- Enforce secure compiler defaults immediately; update existing fixtures and callers to provide valid contexts and bounded filters.
- Enforce a hard 64 KB response ceiling. Settings may lower it but never raise it.
- Use an injectable clock and `DomainIR.timezone` for future-partition bounds.
- Use deterministic JSON conversions: `Decimal` to string, dates/times to ISO-8601, UUIDs to string, and bytes to base64.

## Architecture and data flow

### Authentication

`auth/context.py` provides one `CallerContext` model for REST, MCP HTTP, and stdio. FastAPI dependencies extract and verify identity before handlers execute. Capabilities are derived only from configured role lists, never from raw JWT, HMAC, or DSL booleans.

### Compilation

`CompilerPipeline` retains its seven stages and existing protocols. Secure defaults are supplied for Stage 4 `PartitionGuard`, Stage 5 `RLSInjector`, and Stage 7 `ASTGuard`. Guards produce new plan objects or immutable copies rather than mutating caller-owned input.

- `PartitionGuard` validates per-grain bounded ranges, intersects time constraints, propagates derived/equi-join bounds, and allows exceptions only for callers with the server-derived unbounded-scan capability.
- `RLSInjector` validates domain tenant access and injects root policies into `WHERE` predicates and joined policies into `JOIN ... ON` predicates. Missing contexts or claims fail closed.
- `ASTGuard` allows only read-only, single-statement SQLGlot ASTs and a strict relational/function allowlist. It is shared by runtime compilation and `virtual_view` validation.

### Credentials and execution

`CredentialCipher` uses AES-256-GCM with a fresh 12-byte nonce, datasource ID as AAD, and `kid`-selected keys. A reusable read-only privilege checker is exposed from the execution layer for datasource test/save flows and optional executor-side enforcement.

`QueryExecutor` receives a compiled query, datasource adapter, and validated limits. It configures dialect-specific timeouts, captures a backend identifier, executes bound SQL, and actively cancels on timeout or client disconnect. Cancellation cleanup is bounded to two seconds.

`ResultFormatter` incrementally converts rows to JSON-safe values, observes row and byte budgets, drops the `LIMIT + 1` sentinel row, and truncates oversized string cells so a single oversized row can still be returned.

### Response and audit boundaries

Full SQL remains available internally for execution and audit. Every outward REST/MCP response serializer redacts SQL, lineage SQL, and SQL-bearing errors when `can_view_compiled_sql` is false. Audit metadata records RLS bypasses and security decisions without secrets, claim values, or unauthorized SQL.

## Failure handling

- Missing or invalid credentials: HTTP 401.
- Authenticated but unauthorized callers, missing RLS claims, disallowed tenants, and malformed RLS policies: HTTP 403.
- Partition failures: structured `MISSING_PARTITION_FILTER` or `PARTITION_RANGE_EXCEEDED` errors.
- AST failures: `AST_SECURITY_VIOLATION` before execution.
- Query timeouts: `QUERY_TIMEOUT`, HTTP 504.
- Client cancellation: backend cancellation followed by preserved cancellation semantics.
- Invalid key material, signature encodings, unsupported functions, and unsupported driver operations fail explicitly and never fall back to permissive behavior.

## Testing and rollout

Unit tests cover every guardrail and boundary. Pipeline integration tests verify secure defaults, caller contexts, partition behavior, RLS placement, and AST enforcement. Container-backed integration tests cover PostgreSQL and MySQL; Apache Doris tests use the same adapter contract and skip explicitly when unavailable. Existing compiler fixtures are updated for strict defaults.

Verification includes pytest, integration markers, Ruff, coverage reporting targeting at least 80% for changed code, and security scanning.

## Module boundaries

- `auth/context.py`: identity model, JWT/HMAC verification, capability derivation, FastAPI dependency, stdio construction.
- `auth/crypto.py`: keyring validation, AES-GCM encryption/decryption, key rotation.
- `compiler/rls_injector.py`: tenant checks, root/join policy placement, policy validation, bypass audit entries.
- `compiler/ast_guard.py`: AST allowlist and virtual-view hardening.
- `compiler/partition_guard.py`: interval normalization, propagation, and bounded-scan authorization.
- `execution/formatter.py`: JSON conversion and truncation.
- `execution/executor.py`: SQLAlchemy adapter protocol, timeout/cancel strategies, and read-only checks.
- Existing `config.py`, domain schemas, `pipeline.py`, and API/MCP serializers receive focused integration changes.

## Scope boundaries

This work does not add live JWKS discovery, ClickHouse execution, unrelated refactors, or a new centralized security service. It keeps security policies close to the operation they protect and preserves protocol seams for future adapters.
