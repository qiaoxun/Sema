# SemanticLayer Web UI Console Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build the bilingual (`zh-CN` / `en-US`) light/dark Web UI console in `frontend/` (DataSources & Schema Explorer, YAML-First Semantic Modeling Studio with React Flow graph, 4-step Agent Tool & DSL Sandbox, Query Audit Console, and Overview) along with minimal `backend/` support endpoints and full-stack Docker Compose packaging.

**Architecture:** `frontend/` is a standalone React 19 + TypeScript + Vite SPA styled with Tailwind CSS, using React Query for server state, CodeMirror 6 for YAML/JSON/SQL editing with line-level diagnostics, and React Flow for entity–relationship multigraph visualization. Authentication reuses existing backend zero-trust JWT/Gateway HMAC verification (`GET /api/v1/auth/me` auto-detect + Bearer token sign-in + `semanticctl dev-token` CLI helper). In dev, Vite proxies `/api`, `/healthz`, `/readyz`, `/metrics`, and `/mcp` to `:8000`; in containerized deployments, Nginx serves the SPA and reverse-proxies API/MCP routes to `backend:8000`.

**Tech Stack:**
- **Backend additions:** FastAPI, Pydantic v2, psycopg3, Typer (`PyJWT` for `semanticctl dev-token`)
- **Frontend:** Node 24, `pnpm`, React 19, TypeScript, Vite, Tailwind CSS, Radix UI primitives, `lucide-react`, `@tanstack/react-query`, `react-router-dom`, `@uiw/react-codemirror`, `@codemirror/lang-yaml` / `lang-json` / `lang-sql`, `js-yaml`, `@xyflow/react`, Vitest, React Testing Library, Playwright.

---

### Task 1 (Phase 0): Backend UI Prep Endpoints, CORS & `semanticctl dev-token`

**Files:**
- Modify: `backend/src/semantic_layer/config.py` (add `cors_allowed_origins`)
- Modify: `backend/src/semantic_layer/main.py` (wire `CORSMiddleware` and `auth_router`)
- Create: `backend/src/semantic_layer/api/auth_router.py` (`GET /api/v1/auth/me`)
- Modify: `backend/src/semantic_layer/storage/crawler.py` (add `list_snapshots(datasource_id, schema_name=None)`)
- Modify: `backend/src/semantic_layer/storage/publisher.py` (add `list_domains` & `list_versions`)
- Modify: `backend/src/semantic_layer/api/admin_router.py` (add `GET /datasources/{datasource_id}/snapshots`, `GET /models`, `GET /models/{domain}/versions`)
- Modify: `backend/src/semantic_layer/cli/semanticctl.py` (add `dev-token` command)
- Test: `backend/tests/unit/test_ui_support_endpoints.py`

**Step 1: Write failing tests**
- `GET /api/v1/auth/me` returns 401 unauthenticated, and returns `{tenant_id, user_id, roles, org_scopes, allow_unbounded_partition_scan, can_view_compiled_sql, trace_id, is_admin, is_platform_admin}` when authenticated (validating admin vs non-admin vs platform_admin flags).
- `GET /api/v1/admin/datasources/{id}/snapshots` enforces `assert_tenant_access` and returns crawled `CrawledTableSnapshot` records (filterable by optional `schema_name`).
- `GET /api/v1/admin/models` lists domains scoped to tenant (or all for platform admins); `GET /api/v1/admin/models/{domain}/versions` returns version metadata history (`version_num`, `status`, `checksum_sha256`, `created_by`, `published_at`, `created_at`) enforcing tenant access.
- `CORSMiddleware` echoes configured `cors_allowed_origins` headers cleanly.
- `semanticctl dev-token` outputs a valid HS256 JWT readable by `verify_jwt_token` using `SL_JWT_SECRET` (or explicit `--secret`).

**Step 2: Run test to verify it fails**
Run: `cd backend && ../.venv/bin/pytest tests/unit/test_ui_support_endpoints.py -v`
Expected: FAIL (`404 Not Found` / `ImportError`).

**Step 3: Implement minimal backend additions**
- Implement `auth_router.py`, `SchemaCrawler.list_snapshots`, `ModelPublisher.list_domains` / `ModelPublisher.list_versions`, `admin_router.py` read endpoints, `Settings.cors_allowed_origins`, `CORSMiddleware` in `main.py`, and `semanticctl dev-token`.

**Step 4: Verify tests & lint**
Run: `cd backend && ../.venv/bin/pytest tests/unit -q && ../.venv/bin/ruff check src/ tests/`
Expected: All backend unit tests pass and `All checks passed!`.

**Step 5: Commit**
```bash
git add backend/ && git commit -m "feat(backend): add UI support endpoints, CORS settings, and semanticctl dev-token"
```

---

### Task 2 (Phase 1): Frontend Scaffold, Bilingual i18n, Theme, API Client, Auth & Overview (`/`)

**Files:**
- Create: `frontend/package.json` (`pnpm` scripts: `dev`, `build`, `lint`, `typecheck`, `test`, `test:e2e`)
- Create: `frontend/vite.config.ts`, `frontend/vitest.config.ts`, `frontend/tsconfig.json`, `frontend/index.html`, `frontend/src/index.css`
- Create: `frontend/src/lib/i18n.tsx` (`zh-CN` & `en-US` translation catalog, React context, persisted locale switcher)
- Create: `frontend/src/lib/theme.tsx` (light/dark class manager + persistence)
- Create: `frontend/src/lib/api.ts` (typed fetch wrapper injecting Bearer JWT, capturing `X-Trace-Id`, normalizing `SelfHealingError` + FastAPI `detail` errors)
- Create: `frontend/src/lib/auth.tsx` (`AuthProvider` probing `GET /api/v1/auth/me`, storing optional Bearer token in `sessionStorage`, exposing `caller`, `signInWithToken`, `signOut`)
- Create: `frontend/src/components/AppShell.tsx` (responsive collapsible sidebar, role-aware navigation, locale/theme switchers, caller badge & trace log pill)
- Create: `frontend/src/pages/LoginPage.tsx` (Bearer token form + `semanticctl dev-token` copyable command hint)
- Create: `frontend/src/pages/OverviewPage.tsx` (`/healthz`, `/readyz`, datasource/domain counts, recent audit summary cards, quick Flow A links)
- Create: `frontend/src/App.tsx`, `frontend/src/main.tsx`
- Test: `frontend/src/__tests__/auth-and-overview.test.tsx`

**Step 1: Initialize `frontend/` and install dependencies**
Run `pnpm install` with pinned React 19, Vite, Tailwind CSS, React Query, React Router, Lucide, CodeMirror, React Flow, js-yaml, Vitest, Testing Library, and `@playwright/test`.

**Step 2: Write failing Vitest tests**
Test i18n switching (`zh-CN` <-> `en-US`), Bearer token login -> `/api/v1/auth/me` hydration, unauthorized redirect to `/login`, and Overview rendering health + summary metrics from mocked API responses.

**Step 3: Implement scaffold, i18n, theme, API client, Auth shell & Overview**
Verify `pnpm test` fails before implementation and passes after.

**Step 4: Verify typecheck, build & tests**
Run: `cd frontend && pnpm typecheck && pnpm test && pnpm build`
Expected: TypeScript clean, Vitest green, production bundle builds.

**Step 5: Commit**
```bash
git add frontend/ && git commit -m "feat(frontend): scaffold Vite/React app with i18n, theme, auth shell, and overview"
```

---

### Task 3 (Phase 2): DataSources & Crawled Schema Explorer (`/datasources`)

**Files:**
- Create: `frontend/src/lib/adminApi.ts` (datasources CRUD, `/test`, `/crawl`, `/snapshots`, models/audit API hooks)
- Create: `frontend/src/components/datasources/DatasourceFormDialog.tsx`
- Create: `frontend/src/components/datasources/SchemaExplorerDrawer.tsx`
- Create: `frontend/src/pages/DataSourcesPage.tsx`
- Test: `frontend/src/__tests__/datasources.test.tsx`

**Step 1: Write failing Vitest tests**
Verify datasource listing (never rendering secrets), creating/updating/deleting a datasource, triggering `POST .../test` (both read-only pass & `WAREHOUSE_READONLY_VIOLATION` alert), triggering `POST .../crawl`, and filtering crawled tables/columns + PK/partition badges inside `SchemaExplorerDrawer`.

**Step 2: Run test to verify it fails**
Run: `cd frontend && pnpm test src/__tests__/datasources.test.tsx`

**Step 3: Implement DataSources page, form dialog & schema explorer**

**Step 4: Verify typecheck, build & tests**
Run: `cd frontend && pnpm typecheck && pnpm test && pnpm build`

**Step 5: Commit**
```bash
git add frontend/ && git commit -m "feat(frontend): implement DataSources management and schema snapshot explorer"
```

---

### Task 4 (Phase 3): Semantic Modeling Studio (`/models`)

**Files:**
- Create: `frontend/src/lib/yamlParser.ts` (browser-safe `js-yaml` parser deriving Entities, Dimensions, Metrics, Relationships, Glossary, VerifiedQueries from `{file_path: raw_yaml}` for live graph/inspector + YAML scaffolding generator from `CrawledTableSnapshot`)
- Create: `frontend/src/components/models/YamlCodeEditor.tsx` (CodeMirror 6 YAML editor displaying inline lint/gutter diagnostics from `FR-203` `{file_path, line}`)
- Create: `frontend/src/components/models/ModelGraphView.tsx` (React Flow multigraph rendering entities + relationship cardinality/join edges)
- Create: `frontend/src/components/models/ScaffoldFromTableModal.tsx` (picks datasource + crawled table from `/snapshots` and generates YAML stub)
- Create: `frontend/src/pages/ModelsStudioPage.tsx` (domain selector, multi-file file tree, split editor + graph/asset inspector, version history drawer, `Validate`, `Publish`, and `Export YAML`)
- Test: `frontend/src/__tests__/models-studio.test.tsx`

**Step 1: Write failing Vitest tests**
Verify domain selection + file switching, `Scaffold YAML from Crawled Table` generating valid YAML, `Validate` rendering clickable line-numbered diagnostics, React Flow nodes/edges built from YAML relationships, `Publish` displaying `version_num` + non-fatal embedding warnings, and `Export YAML` download trigger.

**Step 2: Run test to verify it fails**
Run: `cd frontend && pnpm test src/__tests__/models-studio.test.tsx`

**Step 3: Implement Modeling Studio components**

**Step 4: Verify typecheck, build & tests**
Run: `cd frontend && pnpm typecheck && pnpm test && pnpm build`

**Step 5: Commit**
```bash
git add frontend/ && git commit -m "feat(frontend): implement YAML-first Semantic Modeling Studio with validation and React Flow graph"
```

---

### Task 5 (Phase 4): Agent Query Sandbox (`/playground`) & Query Audit Console (`/audit`)

**Files:**
- Create: `frontend/src/lib/agentApi.ts` (hooks for `search_semantic_assets`, `get_model_details`, `lookup_dimension_values`, `execute_semantic_query`)
- Create: `frontend/src/components/playground/DslBuilderPanel.tsx` (form builder + raw JSON CodeMirror toggle + `dry_run` flag)
- Create: `frontend/src/components/playground/QueryResultPanel.tsx` (tabular data grid, truncation banner, `applied_filters`, `metric_definitions`, role-aware `compiled_sql` SQL pane, `SelfHealingError` card with `suggested_fix`)
- Create: `frontend/src/pages/PlaygroundPage.tsx` (4-step pipeline: Search -> Details -> Enum Lookup -> Execute/Dry Run)
- Create: `frontend/src/pages/AuditLogsPage.tsx` (status/user/domain/query_id/time filters, pagination, slide-over drawer with `request_dsl` + role-masked `compiled_sql` + latency telemetry)
- Test: `frontend/src/__tests__/playground-and-audit.test.tsx`

**Step 1: Write failing Vitest tests**
Verify progressive 4-step tool debugger flow (`search` result clicking -> `get_model_details` -> `lookup_dimension_values` -> `execute_semantic_query` populating data grid + SQL viewer, handling `SelfHealingError` cleanly, and masking SQL notice when `!can_view_compiled_sql`), plus Audit filter pagination and detail drawer SQL masking.

**Step 2: Run test to verify it fails**
Run: `cd frontend && pnpm test src/__tests__/playground-and-audit.test.tsx`

**Step 3: Implement Playground & Audit Console pages**

**Step 4: Verify typecheck, build & tests**
Run: `cd frontend && pnpm typecheck && pnpm test && pnpm build`

**Step 5: Commit**
```bash
git add frontend/ && git commit -m "feat(frontend): implement Agent Tool Sandbox and Query Audit Console"
```

---

### Task 6 (Phase 5): Container Packaging, Nginx Proxy & Playwright E2E Smoke Suite

**Files:**
- Create: `frontend/nginx.conf` (SPA `try_files` fallback + reverse proxy for `/api`, `/mcp`, `/healthz`, `/readyz`, `/metrics` to `backend:8000`)
- Create: `frontend/Dockerfile` (multi-stage Node build -> Nginx runtime)
- Create: `docker-compose.yml` (`pgvector/pgvector:pg16`, `backend` with `SL_AUTO_MIGRATE=true`, `frontend` exposed on port `3000`)
- Create: `frontend/playwright.config.ts` & `frontend/e2e/smoke.spec.ts`
- Modify: `.gitignore` (ignore `frontend/node_modules/`, `frontend/dist/`, Playwright report artifacts)

**Step 1: Add Nginx config, Dockerfiles, and Compose topology**
Verify `docker compose config` validates cleanly (if Docker is installed) and `frontend/Dockerfile` multi-stage syntax matches best practices.

**Step 2: Add Playwright E2E smoke test**
Smoke test starts Vite preview/dev or uses mocked route interceptors to verify login -> Overview -> DataSources -> Modeling -> Playground -> Audit navigation + `zh-CN`/`en-US` toggle without console errors.

**Step 3: Final verification across backend + frontend**
- `cd backend && ../.venv/bin/pytest tests/unit -q && ../.venv/bin/ruff check src/ tests/`
- `cd frontend && pnpm typecheck && pnpm test && pnpm build`

**Step 4: Commit**
```bash
git add .gitignore docker-compose.yml frontend/ && git commit -m "chore: add frontend Dockerfile, Nginx proxy, docker-compose, and Playwright smoke tests"
```
