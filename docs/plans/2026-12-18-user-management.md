# User Management Implementation Plan

> **For Claude: REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.**

**Goal:** Add secure administrative management of local password accounts, including tenant isolation, immediate local-token revocation, forced password change, administrative audit history, and a console UI.

**Architecture:** Extend the existing `PostgresUserStore`, password login, caller authentication, admin router, and app navigation rather than introducing another identity system. Add forward-only PostgreSQL migrations for account lifecycle fields, optimistic versioning, and immutable admin security events. Local JWTs carry a user UUID/auth version and are checked against PostgreSQL per request; external JWT/HMAC callers retain their current authentication path.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, PostgreSQL/psycopg, PyJWT, Typer, React 19, TypeScript, TanStack Query, Vitest, Playwright.

---

## Agreed scope

- Local password users only. External gateway JWT/HMAC identities remain unmanaged.
- Tenant admins manage only same-tenant local users. Platform admins manage all tenants. Tenant admins cannot grant platform-admin or protected capability roles, transfer tenant ownership, or manage platform admins.
- No user deletion. Username is immutable, canonical lowercase, and globally unique.
- Searchable/paginated list, create, edit roles/scopes, enable/disable, password reset, session revoke, and per-user admin audit events.
- Local account state includes `is_active`, `must_change_password`, `auth_version`, record `version`, and `last_login_at`.
- Last active tenant/platform admin cannot be disabled or demoted. Admins cannot alter their own admin state. Optimistic concurrency returns 409.
- Required reason for disable, other-user password reset, session revoke, protected role change, and tenant transfer.
- Password minimum 12 characters, maximum 256; usernames 3–64 lowercase `[a-z0-9._-]` with alphanumeric ends; scopes max 100 x 128 chars, normalized/deduped.
- Forced-password-change token is restricted to `/auth/me`, `/auth/change-password`, logout, and health. Metadata DB failure fails closed for local tokens.
- Admin audit events contain actor/target/action, before/after state, reason, trace, timestamp, outcome; never secrets. Retain 365 days, monthly partitions, configurable cleanup. Platform admins export; tenant admins only view their tenant.
- CLI user commands use authenticated Admin API, not direct DB mutation.

## Baseline

- Existing tree has extensive uncommitted changes, including initial local password authentication and `users` storage/migration. Do not reset, clean, or overwrite those edits.
- Baseline command: `.venv/bin/pytest backend/tests/unit/test_password_auth.py backend/tests/unit/test_auth_context.py backend/tests/unit/test_audit_and_admin_auth.py -q` (29 passed on 2026-12-18).
- Preserve existing `001_initial_schema.sql`, `002_users.sql`, and `003_single_tenant_domains.sql` checksums. Add a new migration.

## Task 1: Write validation tests and extend user records

**Files:**
- Modify: `backend/src/semantic_layer/storage/users.py`
- Modify: `backend/src/semantic_layer/auth/passwords.py`
- Create: `backend/src/semantic_layer/storage/migrations/004_user_management.sql`
- Test: `backend/tests/unit/test_password_auth.py`
- Test: `backend/tests/unit/test_migrations.py`

1. Add failing tests for canonical username validation, 12-character password policy, scopes normalization/limits, public projection secrecy, user auth/lifecycle/version timestamps, and migration discovery/schema.
2. Run the focused tests and confirm expected failures.
3. Add validation helpers, lifecycle fields to records, and migration columns: `must_change_password`, `auth_version`, `version`, `last_login_at`; make username uniqueness case-insensitive after a migration preflight that raises with conflicting rows instead of silently rewriting accounts.
4. Require 12-character passwords for creation/reset/change; use current scrypt hashing.
5. Run focused tests. Existing bootstrap account creation remains idempotent and must not reset an existing account.

## Task 2: Add user-store operations with transaction invariants

**Files:**
- Modify: `backend/src/semantic_layer/storage/users.py`
- Test: `backend/tests/unit/test_password_auth.py`
- Test: add focused store/API integration tests in `backend/tests/integration/test_user_management.py`

1. Test list filters/search/sort/limit/offset/total, tenant discovery, update version conflicts, login timestamps, password reset flags, active toggles, and auth-version increments.
2. Test `FOR UPDATE`/transaction semantics for last-active-admin protection and concurrent updates.
3. Implement parameterized store methods and transactional mutation paths. Re-evaluate admin counts under locks in the same transaction as role/status writes.
4. Keep user UUID stable; do not permit username edits. User list and target lookup must apply tenant constraints before counts or pagination.
5. Run unit tests; integration tests require explicitly configured PostgreSQL and should skip safely otherwise.

## Task 3: Add immutable administrative security audit

**Files:**
- Create: `backend/src/semantic_layer/storage/migrations/005_admin_audit.sql`
- Create: `backend/src/semantic_layer/storage/admin_audit.py`
- Modify: `backend/src/semantic_layer/storage/migrations.py`
- Modify: `backend/src/semantic_layer/main.py`
- Modify: `backend/src/semantic_layer/config.py`
- Test: `backend/tests/unit/test_migrations.py`
- Test: `backend/tests/unit/test_user_management.py`

1. Test audit event serialization/redaction and tenant/platform-admin query filters, export policy, and retention partition calculations.
2. Create monthly partitioned immutable event storage with actor/target IDs, action, before/after JSON, reason, outcome, trace ID, and timestamp. Exclude credentials/tokens by schema and serializer.
3. Add retention config defaulting to 365 days; create current/near-future partitions at startup; add an explicit retention cleanup path through the existing DB maintenance command.
4. Ensure the event insert occurs transactionally with the management mutation, or clearly surfaces failure without claiming success.
5. Run migration, storage, and audit tests.

## Task 4: Enforce local-token version/status and password-change gate

**Files:**
- Modify: `backend/src/semantic_layer/auth/context.py`
- Modify: `backend/src/semantic_layer/api/auth_router.py`
- Modify: `backend/src/semantic_layer/api/agent_router.py`
- Modify: `backend/src/semantic_layer/api/admin_router.py`
- Modify: `backend/src/semantic_layer/main.py`
- Modify: `backend/src/semantic_layer/storage/users.py`
- Test: `backend/tests/unit/test_auth_context.py`
- Test: `backend/tests/unit/test_password_auth.py`
- Test: `backend/tests/unit/test_user_management.py`

1. Test local tokens include identity UUID/auth version and reject missing, stale, disabled, or must-change accounts at protected routes; external JWT/HMAC continue working unchanged.
2. Test DB-unavailable local auth returns a fail-closed 503. Do not weaken external authentication.
3. Extend token issuing and caller context with explicit `auth_type=local`; preserve `sub=username` and legacy external claims.
4. Resolve local user on each request and check UUID, tenant, active flag, `auth_version`, and `must_change_password`; set `must_change_password` on caller response.
5. Add route-level password-change gate. Ensure `/auth/me`, password change, logout, and health remain available; block agent/admin/MCP/query routes with structured 403.
6. Add change-password endpoint requiring current password; enforce policy; clear force flag, bump auth version, issue a full token. Password reset and revoke bump auth version immediately.
7. Record `last_login_at` only after successful login.
8. Run focused auth/router tests and regression tests.

## Task 5: Implement admin management API

**Files:**
- Create: `backend/src/semantic_layer/storage/user_management.py` (or keep transactional operations in `storage/users.py` if cohesive)
- Modify: `backend/src/semantic_layer/api/admin_router.py`
- Modify: `backend/src/semantic_layer/config.py`
- Modify: `backend/src/semantic_layer/main.py`
- Test: `backend/tests/unit/test_user_management.py`
- Test: `backend/tests/integration/test_user_management.py`

1. Write endpoint tests for unauthenticated/non-admin, tenant isolation/non-enumeration, platform-admin visibility, protected role validation, role delegation, create/update/version conflict, last-admin rule, self-mutation denial, required reasons, password reset, revoke, audit events, and exports.
2. Add validated request/response models and endpoints: `GET/POST /api/v1/admin/users`, `GET/PATCH /api/v1/admin/users/{id}`, `POST /{id}/reset-password`, `POST /{id}/revoke-sessions`, `GET /{id}/audit-events`, and platform-only audit export.
3. Add tenant selector support from distinct existing tenant IDs plus confirmed syntactically valid new tenant IDs; tenant admins cannot select tenant.
4. Use `404` for missing or cross-tenant target users; never expose other-tenant existence in totals or search.
5. Enforce tenant-delegable/protected roles and configured roles for bypass capabilities. Do not infer platform-admin grants from client input.
6. Write audit events in the same transaction as each successful mutation. Keep failure events bounded to safe actor/request identifiers.
7. Run endpoint unit tests and PostgreSQL integration tests where configured.

## Task 6: Add frontend APIs, user page, and forced password flow

**Files:**
- Modify: `frontend/src/lib/api.ts`
- Modify: `frontend/src/lib/adminApi.ts`
- Modify: `frontend/src/lib/auth.tsx`
- Modify: `frontend/src/lib/i18n.tsx`
- Modify: `frontend/src/App.tsx`
- Modify: `frontend/src/components/AppShell.tsx`
- Create: `frontend/src/pages/UsersPage.tsx`
- Create: `frontend/src/pages/ChangePasswordPage.tsx`
- Test: `frontend/src/__tests__/user-management.test.tsx`
- Test: `frontend/src/__tests__/auth-and-overview.test.tsx`

1. Test user list filters and pagination, create/edit, role/scope tags, protected actions, required reason prompts, detail audit list, and forced-password routing.
2. Add typed API and TanStack Query hooks, invalidation on changes, and caller identity fields for `must_change_password`.
3. Add admin-only Users navigation/route; make platform-only tenant controls explicit. API remains authoritative.
4. Add create, edit, disable/enable, reset password, revoke sessions, audit history, version-conflict/reload UI, and platform-only audit export controls.
5. Add forced password form and ensure no navigation around backend restriction; replacement token updates auth state.
6. Add English and Chinese labels/messages, accessibility labels, keyboard operation, loading/error/empty states.
7. Run Vitest, TypeScript typecheck, and Vite build.

## Task 7: Migrate `semanticctl user` to Admin API

**Files:**
- Modify: `backend/src/semantic_layer/cli/semanticctl.py`
- Test: `backend/tests/unit/test_password_auth.py`
- Test: `backend/tests/unit/test_cli.py`

1. Add failing tests that user management CLI calls the HTTP API and refuses missing server URL/token rather than opening PostgreSQL directly.
2. Implement `user list/create/update/disable/enable/reset-password/revoke-sessions/audit` as authenticated Admin API calls; prompt for sensitive values and reasons without echoing them.
3. Remove the existing direct-storage path from routine user commands. Keep startup bootstrap configuration unchanged.
4. Run CLI tests.

## Task 8: Verify end-to-end, security, and compatibility

**Files:**
- Modify: `frontend/e2e/smoke.spec.ts` or create `frontend/e2e/user-management.spec.ts`
- Test all backend/frontend suites

1. Add E2E for bootstrap login, create analyst, analyst forced password change, successful password update, normal access, admin reset, immediate session revocation, and tenant isolation.
2. Run backend unit suite, configured PostgreSQL integration suite, frontend tests, typecheck, build, and Playwright flow.
3. Run security review for token misuse, tenant enumeration, admin escalation, audit leakage, and concurrent last-admin changes.
4. Review the final diff, confirm the only edits were intentional and no pre-existing changes were overwritten. Leave commits untouched unless explicitly requested.

## Important design checks before implementation

- Existing configuration defaults and docs include development bootstrap credentials; production rejection must be mode-aware and must not break local Compose defaults.
- Current user table uniqueness is global. Preserve globally unique canonical usernames.
- Local password JWTs are currently indistinguishable from external JWTs; local validation must use an explicit claim and must not accidentally require DB access for external identities.
- UI stores access tokens in existing browser storage. Do not broaden token lifetime; focus this module on server-side immediate invalidation.
- Last-admin locking must be consistent under concurrent writes. Integration tests are needed to establish PostgreSQL behavior.
- Several agreed policies (role delegation, tenant grammar, common-password list, privileged audit export) need explicit settings and tests; avoid undocumented implicit defaults.
