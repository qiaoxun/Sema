# SemanticLayer for Agent

Deterministic semantic layer and SQL query compiler for AI Agents. SemanticLayer exposes business metrics, dimensions, glossary terms, and verified queries through a declarative YAML single source of truth (SSOT), compiles agent-friendly Semantic Query DSL requests into dialect-safe read-only SQL, enforces zero-trust row-level security (RLS) and partition guardrails, and serves both MCP and REST APIs alongside an interactive React management console.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        Agent["AI Agent<br/>(MCP / REST)"]
        UI["Web Console<br/>(React 19 / Nginx)"]
        CLI["semanticctl CLI<br/>(GitOps & Ops)"]
    end

    subgraph Backend["FastAPI Backend (Python 3.12)"]
        Auth["Auth & Guardrails<br/>(JWT / HMAC / Local / MCP Tokens)"]
        API["REST API &<br/>Streamable HTTP MCP (/mcp)"]
        Retrieval["Hybrid Search<br/>(pgvector + jieba BM25 + RRF)"]
        Compiler["SQLGlot Compiler Pipeline<br/>(Join Planner · Anti-Fan-Out CTE · RLS)"]
        Exec["Isolated Pool Manager<br/>(Read-Only · Timeouts · Cancel)"]
    end

    subgraph Data
        MetaDB[("PostgreSQL 16 + pgvector<br/>Metadata · IR · Embeddings · Audit")]
        WH[("Warehouses<br/>PostgreSQL · MySQL · Apache Doris")]
        Embed["OpenAI-Compatible<br/>Embedding Service (Optional)"]
    end

    Agent --> API
    UI -->|"/api, /mcp, /healthz, /readyz, /metrics"| API
    CLI --> API
    API --> Auth
    Auth --> Retrieval
    Auth --> Compiler
    Retrieval --> MetaDB
    Retrieval --> Embed
    Compiler --> Exec
    Exec --> WH
    Backend --> MetaDB
```

## Key Features

- **Declarative YAML Semantic Modeling:** Versioned `DomainBundle` definitions covering datasources, entities (physical tables or validated `virtual_view` SQL), measures, dimensions, directed relationships, metrics (`atomic`, `derived`, `composite`), glossary synonyms, verified queries, RLS policies, and partition pruning rules. Domains use strict single-tenant ownership.
- **Deterministic Multi-Dialect SQL Compiler:** Built on SQLGlot targeting `postgresql`, `mysql`, and `doris`. Includes:
  - Multigraph join planner with cardinality weights, ambiguity detection (`AMBIGUOUS_JOIN_PATH`), role-qualified paths, and `join_hints`.
  - Anti-fan-out multi-grain merging via pre-aggregated CTEs, `UNION ALL` with typed `NULL`s, and outer `GROUP BY`.
  - Inclusive `date_range` lowering to half-open `[start, next_day)` predicates matched to physical partition column formats.
  - Restricted expression AST (no arbitrary subqueries/UDFs) with derived and composite metric expansion.
- **Zero-Trust Security & Execution Guardrails:**
  - Verified identity propagation via Bearer JWT (HS256 or asymmetric RS/PS/ES/EdDSA), gateway-signed HMAC headers (`X-SL-Auth-Context`, `X-SL-Signature`, `X-SL-Timestamp`), local username/password login, revocable agent-scoped MCP JWT tokens, or process-pinned identity for local stdio MCP.
  - Scan-level per-entity RLS injected before joins (fail-closed on missing claims).
  - Read-only SQL AST validation, per-grain partition `require_filter` and `max_range_days` enforcement, `limit + 1` truncation, dialect query timeouts, and active cancellation.
  - AES-256-GCM envelope encryption for stored datasource credentials and secret settings, with `semanticctl rotate-keys` support.
  - Role-based compiled SQL redaction (`SL_HIDE_SQL_ROLES`) across both REST and MCP responses.
- **Hybrid Semantic Asset Retrieval:** Combines `pgvector` HNSW vector similarity with `jieba`-tokenized PostgreSQL `tsvector` BM25 via Reciprocal Rank Fusion (RRF), backed by a pluggable OpenAI-compatible embedding client with timeout, circuit breaker, and LRU caching. Includes two-tier `lookup_dimension_values` resolution with RLS enforcement.
- **Dual-Protocol Agent Tooling:** Full parity between the Streamable HTTP MCP endpoint (`/mcp`), the `semantic-layer-mcp` stdio server (`proxy` or `local` mode), and OpenAPI REST routes (`/api/v1/agent/tools/*`).
  - Exploratory aggregation is a separately authorized, opt-in tool. It accepts only published-model fields and server-derived capabilities, enforces RLS, mandatory filters, partition and execution limits, and labels every dry-run or result **UNVERIFIED**. It never substitutes for a governed metric.
- **Built-in Agent (`POST /api/v1/agent/ask`):** An optional LLM-backed orchestrator that answers a natural-language question by driving the six tools above in-process through the PRD workflow (search → details → lookup → execute → lineage). It uses OpenAI-compatible native tool calling, runs a bounded loop (one tool call per LLM turn; hot-configurable turn, per-tool retry, and wall-clock caps), and can force every execution call to `dry_run`. Every tool call executes **as the caller** through `AgentToolService`, so RLS, CLS, partition, read-only, timeout, and audit guardrails apply unchanged; the model only ever sees results already redacted for that caller (and at most `SL_AGENT_TOOL_RESULT_ROW_CAP` rows). The feature ships dark until `SL_LLM_BASE_URL` and `SL_LLM_MODEL` are set. The console's **Ask the Agent** page streams the run live over SSE and keeps **multi-turn conversations**: follow-ups replay the recent turns as context, and every turn (answer, tool trace, and the results the caller saw) is persisted server-side, private to its owner.
- **Web Management Console (`frontend/`):** React 19 + TypeScript + Vite + Tailwind CSS v4 SPA featuring:
  - Overview dashboard
  - Data Sources management & physical schema snapshot explorer
  - Visual & YAML-first Modeling Studio (CodeMirror + React Flow relationship graph, scaffolding from crawled tables, static validation & publish)
  - Agent Tool Sandbox / DSL builder (governed metrics and exploratory aggregation)
  - Ask the Agent (natural-language questions answered by the built-in agent in Markdown, streamed live with its tool trace, with a chart inferred from the executed result)
  - Query Audit Logs
  - Local User Management (RBAC, forced password change, session revocation, admin audit export)
  - Revocable Agent-Scoped MCP Token management
  - Platform System Settings (persisted overrides over `SL_*` env defaults, hot-synced across pods via PostgreSQL `LISTEN/NOTIFY`)
  - Built-in `zh-CN` / `en-US` i18n and light / dark theme support.
- **Observability & Auditability:** Structured `structlog` logs, `X-Trace-Id` propagation, `/healthz` & `/readyz` probes, Prometheus `/metrics`, OpenTelemetry tracing, and monthly-partitioned query and administration audit tables.

## Repository Layout

```text
.
├── docker-compose.yml            # Full-stack local deployment (postgres + backend + frontend)
├── PRD.md                        # Product Requirements Document
├── TECH_SPEC.md                  # Technical specification index
├── docs/
│   ├── spec/                     # Architecture, DSL, compiler, security, retrieval/MCP, storage specs
│   └── plans/                    # Implementation plans
├── backend/
│   ├── docker/Dockerfile         # Python 3.12 multi-stage image
│   ├── pyproject.toml            # Dependencies, pytest/ruff config, console scripts
│   ├── src/semantic_layer/
│   │   ├── api/                  # FastAPI routers (auth, agent, admin, health) & MCP HTTP server
│   │   ├── agent/                # Built-in agent: LLM chat client, compact tool schemas, bounded runner
│   │   ├── auth/                 # JWT/HMAC verification, local passwords, AES-256-GCM crypto
│   │   ├── cli/                  # semanticctl Typer CLI
│   │   ├── compiler/             # Join planner, CTE builder, RLS, partition, time, AST guard, dialects
│   │   ├── domain/               # YAML & DSL Pydantic schemas, loader, static validator, IR
│   │   ├── execution/            # Isolated datasource pool manager, PG & MySQL/Doris drivers, executor
│   │   ├── retrieval/            # Hybrid search, jieba tokenizer, embeddings, model details, enum lookup
│   │   ├── service/              # Unified AgentToolService
│   │   ├── storage/              # MetadataDB, migrations (001–008), crawler, publisher, IR cache, audit, settings, MCP tokens
│   │   ├── config.py             # SL_* Pydantic settings
│   │   ├── main.py               # FastAPI app & lifespan wiring
│   │   ├── mcp_stdio.py          # semantic-layer-mcp stdio server (proxy / local)
│   │   └── observability.py      # Logging, Prometheus metrics, OpenTelemetry
│   └── tests/                    # Unit and integration tests
└── frontend/
    ├── Dockerfile                # Node 22 build + Nginx 1.27 static/proxy image
    ├── nginx.conf                # Reverse proxy for /api, /mcp (SSE unbuffered), probes & /metrics
    ├── package.json              # pnpm scripts & dependencies
    ├── src/
    │   ├── components/           # AppShell, datasource, model studio, sandbox, agent, user components
    │   ├── lib/                  # API clients, auth, i18n, theme, YAML helpers
    │   ├── pages/                # Route pages
    │   └── __tests__/            # Vitest unit/component tests
    └── e2e/                      # Playwright smoke & user-management tests
```

## Quick Start (Docker Compose)

Start PostgreSQL (`pgvector/pgvector:pg16`), the FastAPI backend (with `SL_AUTO_MIGRATE=true`), and the Nginx-hosted React console:

```bash
docker compose up --build
```

Services exposed by default:

| Service | Default URL | Notes |
| --- | --- | --- |
| Web Console | `http://localhost:3000` | Proxies `/api`, `/mcp`, `/healthz`, `/readyz`, `/metrics` to backend |
| Backend API | `http://localhost:8000` | OpenAPI docs at `http://localhost:8000/docs` |
| MCP (Streamable HTTP) | `http://localhost:8000/mcp` | Also reachable at `http://localhost:3000/mcp` |
| Probes & Metrics | `/healthz`, `/readyz`, `/metrics` | Liveness, readiness (DB + IR cache), Prometheus |

Default development bootstrap login (configured in [docker-compose.yml](docker-compose.yml)):
- **Username:** `admin`
- **Password:** `local-console-change-2026`

> **Security note:** `docker-compose.yml` sets `SL_DEVELOPMENT_MODE=true` along with placeholder values for `SL_MASTER_KEY`, `SL_JWT_SECRET`, and `SL_BOOTSTRAP_ADMIN_PASSWORD`. Override all of these in non-local environments (non-dev mode rejects the built-in default bootstrap password).

Override ports or credentials via environment variables, e.g. `SL_FRONTEND_PORT=3080 SL_BACKEND_PORT=8080 docker compose up`.

## Local Development

### Backend

Requires Python 3.12+ and a running PostgreSQL 16+ instance with `pgvector` and `pg_trgm`.

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Export required configuration (minimum: `SL_META_DB_DSN`, `SL_MASTER_KEY`, and `SL_JWT_SECRET` for HS256/local login):

```bash
export SL_META_DB_DSN="postgresql://semantic:semantic@localhost:5432/semantic_layer"
export SL_MASTER_KEY="$(python -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())')"
export SL_JWT_SECRET="replace-with-at-least-32-utf8-bytes-secret"
export SL_DEVELOPMENT_MODE="true"
export SL_BOOTSTRAP_ADMIN_USERNAME="admin"
export SL_BOOTSTRAP_ADMIN_PASSWORD="local-console-change-2026"

# Apply ordered SQL migrations (001_initial_schema.sql .. 008_mcp_tokens.sql) & audit partitions
semanticctl db migrate

# Start API & Streamable HTTP MCP server
uvicorn semantic_layer.main:app --reload --port 8000
```

> Schema migrations are packaged SQL files in `backend/src/semantic_layer/storage/migrations/` and run via `MigrationRunner` (either automatically when `SL_AUTO_MIGRATE=true` or explicitly via `semanticctl db migrate`). There is no Alembic migration tree.

### Frontend

Requires Node.js 22+ and `pnpm` (10.x).

```bash
cd frontend
pnpm install
pnpm dev
```

The Vite dev server runs on `http://localhost:5173` and proxies `/api`, `/mcp`, `/healthz`, `/readyz`, and `/metrics` to `VITE_API_TARGET` (default `http://127.0.0.1:8000`).

## Agent Tools & MCP Integration

All six PRD tools are exposed with identical contracts via Streamable HTTP MCP (`/mcp`), `semantic-layer-mcp` stdio, and REST (`POST /api/v1/agent/tools/<tool>`):

| Tool | Purpose |
| --- | --- |
| `search_semantic_assets` | Hybrid vector + BM25 search over entities, metrics, glossary terms, and verified queries |
| `get_model_details` | Retrieve dimensions, role-qualified relationships, metrics, and caveats |
| `lookup_dimension_values` | Resolve spoken aliases to physical warehouse values (two-tier with RLS) |
| `execute_semantic_query` | Compile and execute a deterministic `SemanticQueryDSL` query (supports `dry_run: true`) |
| `execute_exploratory_query` | Run an explicitly authorized, published-model aggregation; all results are returned as `UNVERIFIED` and support `dry_run: true` |
| `explain_query_lineage` | Physical tables, metric formulas, applied filters, and redacted SQL for a past `query_id`, read from the query audit store (tenant-scoped) |

### Exploratory-query governance

Exploration is denied by default. An administrator must configure `SL_EXPLORATORY_QUERY_ROLES` and publish a domain with `exploratory_queries.enabled: true`, matching `allowed_roles`, enabled entities, and individually enabled measures (`allow_exploratory: true`). Discovery returns only the authorized capability metadata. Hidden and sensitive fields are excluded from both discovery and execution.

The service validates the root entity, aggregation functions, dimensions, filters, joins, and limits against that published server model. It injects entity RLS and mandatory filters, applies the usual partition, read-only, timeout, cancellation, and `limit + 1` truncation protections to dry runs and executions, and writes one sanitized audit event per attempt. Treat the response as an ad hoc calculation, not a certified metric.

### Built-in Agent (`POST /api/v1/agent/ask`)

The agent turns one natural-language question into a governed answer. It is open to any authenticated caller, costs real LLM tokens, and is therefore rate-limited per `{tenant_id}:{user_id}` (`RATE_LIMITED` 429 with `Retry-After` before any LLM call).

```json
{ "question": "Monthly valid GMV in East China this year, by customer industry", "domain": "sales", "dry_run": false }
```

| Setting | Default | Purpose |
| --- | --- | --- |
| `SL_LLM_BASE_URL` / `SL_LLM_MODEL` | unset | OpenAI-compatible `/chat/completions` endpoint and model (must support tool calling). Both or neither; unset keeps the feature dark (`AGENT_NOT_CONFIGURED` 503). |
| `SL_LLM_API_KEY` | unset | Optional Bearer key (encrypted at rest, write-only in System Settings). |
| `SL_LLM_TIMEOUT_MS` / `SL_LLM_MAX_TOKENS` / `SL_LLM_TEMPERATURE` | `20000` / `2048` / `0.0` | Per-turn completion controls; the timeout is clamped to the remaining run deadline. |
| `SL_AGENT_MAX_TURNS` | `10` | LLM turns per run (one tool call each). Exhaustion ends the run with `AGENT_ITERATION_LIMIT` and the partial trace. |
| `SL_AGENT_MAX_RETRIES_PER_TOOL` | `2` | Consecutive failures of the same tool before `AGENT_TOOL_RETRY_LIMIT`. |
| `SL_AGENT_DEADLINE_SEC` | `60` | Wall-clock budget; breach yields `AGENT_DEADLINE_EXCEEDED`. |
| `SL_AGENT_RATE_LIMIT_MAX_RUNS` / `SL_AGENT_RATE_LIMIT_WINDOW_SEC` | `10` / `60` | Per-caller run bucket (in-memory, per pod). |
| `SL_AGENT_TOOL_RESULT_ROW_CAP` | `50` | Rows of a tool result shown to the model; clients always receive the full result. |
| `SL_AGENT_CONVERSATION_CONTEXT_TURNS` | `6` | Most recent stored turns replayed to the model when a run continues a conversation. |
| `SL_AGENT_CONVERSATION_MAX_PER_USER` | `50` | Conversations kept per user; creating one beyond the cap deletes the oldest (turns included). |

All of these are **hot** settings (System Settings → *Built-in Agent & LLM*, synced across pods). The response is content-negotiated: send `Accept: text/event-stream` to receive `run_started`, `tool_call`, `tool_result`, `answer`, and `run_finished` events live (emitted with `X-Accel-Buffering: no`), or omit it to get one JSON `AgentRunResult`. Once a run has started every outcome is HTTP 200 with a terminal `run_finished` whose `status` is `completed`, `iteration_limit`, `deadline_exceeded`, or `failed`; `governance_status` (`verified` / `unverified` / `mixed` / `none`) is server-derived from which execution tools succeeded and tells the UI when to show the **UNVERIFIED** banner. Each run writes one `agent_run` audit event (question, per-call metadata, token usage, linked `query_id`s) alongside the individual tool-call audit rows that share its `trace_id`. The model is told to answer in GitHub-flavored Markdown and never HTML — a short summary with the key figures, a pipe table for multi-row results, caveats as bullets — and the server passes that text through untouched; rendering it is the client's job.

In the Web Console the same flow is available at **Ask the Agent** (sidebar item `04`, `/agent`): a list of your conversations on the left, the selected thread on the right. Each turn shows the question, the answer with its governance banner and run status; a *Details* toggle expands that turn's tool trace, run summary, and the result table of its last execution, and *Run again* prefills the composer with the same question.

Answers are rendered as **GitHub-flavored Markdown** (tables, lists, emphasis, inline and fenced code) through `react-markdown` with raw HTML shown as text, never rendered, and a copy button exports the Markdown source. Above the answer the console draws a **chart of the turn's executed result** (ECharts, lazy-loaded only when a chart is shown). The chart is inferred on the client from the result's typed columns — a time dimension becomes a line, a categorical breakdown a bar, a single metric over at most eight categories can also be a pie, and a second dimension with a handful of values becomes one series per value — so its numbers are always the query's own and stored conversations get charts too. A Bar / Line / Pie switcher overrides the choice, the toolbox offers *save as image* and a data view, and results that cannot be drawn legibly (no axis column, more than fifty categories or five hundred time points) simply get no chart.

#### Conversations

Persistence is opt-in per run: add `conversation_id` to the `/ask` body and the server loads that conversation's recent turns as context, then appends the run as its next turn (the terminal `run_finished` echoes `conversation_id` and `conversation_seq`; `conversation_seq: null` means the turn could not be saved). Without `conversation_id` nothing is stored — the run is exactly the single-shot request described above.

| Endpoint | Purpose |
| --- | --- |
| `POST /api/v1/agent/conversations` | Create an empty conversation (`{ "title": "optional" }`); an empty title is derived from the first question. |
| `GET /api/v1/agent/conversations?limit&offset` | List the caller's conversations, newest first, as summaries only. |
| `GET /api/v1/agent/conversations/{id}` | One conversation with its full turn history; stored results are re-redacted for the reader's *current* SQL visibility. |
| `DELETE /api/v1/agent/conversations/{id}` | Delete a conversation and its turns (204). |

Conversations are **private to their owner**: every statement is scoped to `(tenant_id, user_id)`, and another user's id is indistinguishable from an unknown one (`CONVERSATION_NOT_FOUND` 404) — answers are computed under the asker's RLS/CLS, so they are never shown to anyone else. What is replayed to the model is bounded: the last `SL_AGENT_CONVERSATION_CONTEXT_TURNS` turns, each as the question, your answer, and a digest of the tool calls made (tool, arguments, outcome, `query_id`) — stored row data is never replayed, the model calls the tools again when it needs data. Each run's `agent_run` audit event records the `conversation_id` and turn sequence alongside its existing fields.

### Stdio MCP Server (`semantic-layer-mcp`)

The `semantic-layer-mcp` console script supports two modes:

- **Proxy mode (default, `--mode proxy`):** Forwards tool calls over HTTPS (or HTTP when `SL_STDIO_ALLOW_INSECURE_HTTP=true`) to `/api/v1/agent/tools/*` using a Bearer JWT.
  - Required env vars: `SL_SERVER_URL`, `SL_STDIO_AUTH_JWT`
  - If `SL_STDIO_AUTH_JWT` is omitted, it falls back to pinned local identity vars (`SL_STDIO_TENANT_ID`, `SL_STDIO_USER_ID`, optional `SL_STDIO_ROLES`, `SL_STDIO_ORG_SCOPES`).
- **Local mode (`--mode local`):** Runs the MCP server in-process using either `SL_STDIO_AUTH_JWT` or pinned identity env vars (`SL_STDIO_TENANT_ID`, `SL_STDIO_USER_ID`, optional `SL_STDIO_ROLES`, `SL_STDIO_ORG_SCOPES`).

For production agents connecting over HTTP, generate a revocable agent-scoped MCP JWT from the Web Console (**MCP Tokens**) or `POST /api/v1/admin/mcp-tokens`. Raw tokens are shown once and never stored in PostgreSQL; revocation takes effect immediately on API and MCP requests.

## REST API Overview

- **Health & Observability:** `GET /healthz`, `GET /readyz`, `GET /metrics`
- **Auth (`/api/v1/auth`):** `GET /me`, `POST /login`, `POST /change-password`
- **Agent Tools (`/api/v1/agent`):** `GET /ping`, `POST /tools/search_semantic_assets`, `POST /tools/get_model_details`, `POST /tools/lookup_dimension_values`, `POST /tools/execute_semantic_query`, `POST /tools/execute_exploratory_query`, `POST /tools/explain_query_lineage`, `POST /ask` (built-in agent; SSE or JSON; optional `conversation_id`), `POST`/`GET /api/v1/agent/conversations`, `GET`/`DELETE /api/v1/agent/conversations/{id}` (owner-private conversations)
- **Admin (`/api/v1/admin`):**
  - DataSources: `GET/POST /datasources`, `PUT/DELETE /datasources/{id}`, `POST /datasources/{id}/test`, `POST /datasources/{id}/crawl`, `GET /datasources/{id}/snapshots`
  - Models: `GET /models`, `GET /models/{domain}/versions`, `POST /models/{domain}/validate`, `POST|PUT /models/{domain}/publish`, `GET /models/{domain}/export`
  - Audit: `GET /audit/queries`
  - Local Users: `GET/POST /users`, `GET /users/tenants`, `GET/PATCH /users/{id}`, `POST /users/{id}/reset-password`, `POST /users/{id}/revoke-sessions`, `GET /users/{id}/audit-events`, `GET /users/audit/export`
  - MCP Tokens: `GET /mcp-tokens/options`, `GET/POST /mcp-tokens`, `POST /mcp-tokens/{id}/revoke`
  - System Settings (platform admin): `GET/PUT /system-settings`, `POST /system-settings/test-embedding`, `GET /system-settings/audit-events`

## CLI (`semanticctl`)

```bash
# Model validation & GitOps
semanticctl validate ./models/sales --json
semanticctl apply sales ./models/sales --server-url http://localhost:8000 --token "$SL_ADMIN_TOKEN"
semanticctl export sales --out ./exported/sales --server-url http://localhost:8000 --token "$SL_ADMIN_TOKEN"
semanticctl crawl analytics_pg --schema public --server-url http://localhost:8000 --token "$SL_ADMIN_TOKEN"

# Database migrations & monthly audit partition maintenance
semanticctl db migrate
semanticctl db maintain --retention-days 30 --admin-retention-days 365 --months-ahead 2

# Security & dev helpers
semanticctl dev-token --tenant-id default --user-id dev-admin --roles admin
semanticctl rotate-keys

# Local user administration (via Admin API; supports SL_SERVER_URL / SL_ADMIN_TOKEN)
semanticctl user list --tenant-id default
semanticctl user create alice --tenant-id default --roles analyst
semanticctl user update <user_id> --version 1 --roles analyst,viewer
semanticctl user disable <user_id> --version 2 --reason "Offboarding request"
semanticctl user enable <user_id> --version 3
semanticctl user reset-password <user_id> --version 4 --reason "User lost password"
semanticctl user revoke-sessions <user_id> --version 5 --reason "Security rotation"
semanticctl user audit <user_id>
```

## Example YAML Model & Query DSL

### Minimal Domain Bundle (`sales.yaml`)

```yaml
version: "1.0"
domain: sales
datasource: analytics_pg
timezone: UTC

entities:
  - name: orders
    primary_key: order_id
    physical_source:
      table: public.orders
      partition:
        column: order_date
        dimension: order_date
        physical_format: date
        require_filter: true
        max_range_days: 366
    default_time_dimension: order_date
    rls_policies:
      - name: tenant_isolation
        column: tenant_id
        context_key: tenant_id
        operator: eq
    measures:
      - name: amount
        column: total_amount
        type: decimal
    dimensions:
      - name: order_date
        column: order_date
        type: date
      - name: status
        column: status
        type: string

metrics:
  - name: gmv
    type: atomic
    entity: orders
    expression: SUM(amount)
```

### Example `SemanticQueryDSL` Request

```json
{
  "domain": "sales",
  "metrics": ["gmv"],
  "dimensions": ["status"],
  "time_dimension": {
    "name": "order_date",
    "granularity": "day",
    "date_range": ["2026-12-01", "2026-12-07"]
  },
  "filters": [
    { "field": "status", "operator": "eq", "value": "paid" }
  ],
  "limit": 100,
  "dry_run": true
}
```

## Configuration

All backend configuration is loaded from `SL_*` environment variables (or `.env`). Platform admins can also persist overrides for editable settings via the **System Settings** page or `PUT /api/v1/admin/system-settings`.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `SL_META_DB_DSN` | Yes | — | PostgreSQL metadata database DSN (`pgvector` + `pg_trgm`) |
| `SL_MASTER_KEY` | Yes | — | Base64-encoded 32-byte AES-256-GCM envelope master key |
| `SL_MASTER_KEY_ID` / `SL_MASTER_KEYS_JSON` | No | `v1` / — | Active key ID and optional multi-key ring for rotation |
| `SL_JWT_SECRET` | For HS256 / login | — | Signing secret (at least 32 UTF-8 bytes) |
| `SL_JWT_PUBLIC_KEY` / `SL_JWT_ALGORITHMS` | No | `HS256` | Asymmetric JWT verification (mutually exclusive with `SL_JWT_SECRET`) |
| `SL_HMAC_SECRET` | No | — | Gateway HMAC-SHA256 secret (at least 32 UTF-8 bytes) |
| `SL_AUTO_MIGRATE` | No | `false` | Run SQL migrations and ensure audit partitions on startup |
| `SL_DEVELOPMENT_MODE` | No | `false` | Enables development bootstrap password check relaxation |
| `SL_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` | No | — | Optional bootstrap admin account seeded at startup |
| `SL_ADMIN_ROLES` / `SL_PLATFORM_ADMIN_ROLES` | No | `admin,semantic_admin` / `platform_admin` | Role names granting admin / platform-admin access |
| `SL_EXPLORATORY_QUERY_ROLES` | No | — | Roles eligible to request published-model exploratory aggregations; domain and entity policy must also opt in |
| `SL_HIDE_SQL_ROLES` / `SL_UNBOUNDED_SCAN_ROLES` | No | — | Roles with SQL redaction or partition-scan bypass |
| `SL_CORS_ALLOWED_ORIGINS` | No | `localhost:5173, 127.0.0.1:5173, localhost:3000` | Allowed CORS origins |
| `SL_EMBED_BASE_URL` / `SL_EMBED_MODEL` / `SL_EMBED_API_KEY` | No | `http://localhost:8080/v1` / `BAAI/bge-m3` | OpenAI-compatible embedding service for hybrid search |
| `SL_SEARCH_W_VEC` / `SL_SEARCH_W_BM25` | No | `0.6` / `0.4` | RRF weights for vector and BM25 search |
| `SL_LLM_BASE_URL` / `SL_LLM_MODEL` / `SL_LLM_API_KEY` | No | — | Built-in agent LLM (OpenAI-compatible, tool calling); unset keeps the agent dark |
| `SL_AGENT_*` | No | see above | Agent loop caps, deadline, per-caller rate limit, model-facing row cap, and conversation context/retention caps |
| `SL_MCP_STATELESS_HTTP` | No | `true` | Streamable HTTP MCP stateless mode |
| `SL_MCP_ALLOWED_HOSTS` / `SL_MCP_ALLOWED_ORIGINS` | No | loopback hosts | MCP transport security allowlists |
| `SL_OTEL_EXPORTER_OTLP_ENDPOINT` | No | — | Optional OTLP trace exporter endpoint |

See [backend/src/semantic_layer/config.py](backend/src/semantic_layer/config.py) for the complete list of settings and validation rules.

## Testing & Verification

### Backend

```bash
cd backend
pytest -m unit          # Unit tests (no external DB required)
pytest -m integration   # Integration tests (requires configured DB services)
ruff check src tests
```

### Frontend

```bash
cd frontend
pnpm typecheck          # TypeScript check
pnpm test               # Vitest unit & component tests
pnpm build              # Production Vite build
pnpm test:e2e           # Playwright E2E smoke & user-management tests
```

## Documentation

- [PRD.md](PRD.md) — Product requirements
- [TECH_SPEC.md](TECH_SPEC.md) — Architecture & specification index
- [01-architecture.md](docs/spec/01-architecture.md) — System context, topology & runtime flows
- [02-yaml-dsl-schema.md](docs/spec/02-yaml-dsl-schema.md) — YAML SSOT, Query DSL & static validation
- [03-compiler-engine.md](docs/spec/03-compiler-engine.md) — Compiler pipeline, join planner & CTE merging
- [04-security-guardrails.md](docs/spec/04-security-guardrails.md) — Auth, RLS, AST guard & execution limits
- [05-retrieval-mcp-api.md](docs/spec/05-retrieval-mcp-api.md) — Hybrid retrieval, MCP & REST API contracts
- [06-storage-ops.md](docs/spec/06-storage-ops.md) — Metadata DDL, crawler, pools & operations
