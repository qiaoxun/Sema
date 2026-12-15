# 01 — System Architecture & Runtime Topology

## 1. System Context

**SemanticLayer for Agent** operates as a **truly stateless**, horizontally scalable (`≥2` replicas) control plane and deterministic query compilation proxy backed by PostgreSQL + `pgvector`.

```mermaid
flowchart TB
    subgraph Clients["AI Agents & Admin Users"]
        AgentHTTP["AI Agent Runtime\n(MCP Streamable HTTP / REST)"]
        AgentStdio["Local IDE / CLI Agent\n(mcp_stdio: HTTP proxy default / --local)"]
        Engineer["Data Engineer / CI\n(semanticctl CLI / Admin API / GitOps)"]
    end

    Gateway["Auth Gateway / Ingress\n(TLS + JWT / HMAC Context Signing)"]

    subgraph SL["SemanticLayer Service Pods (>=2 Stateless Replicas, Python 3.12 / FastAPI)"]
        Auth["Auth Context Extractor\n(FR-401)"]
        MCP["MCP Server\n(stateless_http=True & Stdio)"]
        REST["OpenAPI REST Router\n(Agent, Admin, /healthz, /readyz)"]
        IRCache["Per-Pod IR Cache\n(Startup Warm-up + LISTEN/NOTIFY)"]
        Retriever["Hybrid Retriever\n(pgvector + BM25 RRF / BM25 fallback)"]
        Compiler["Deterministic Compiler\n(anyio Threadpool: SQLGlot + Planner + Guardrails)"]
        ModelMgr["YAML Model Manager\n& Static Validator (FR-201/203)"]
        Crawler["Schema Crawler\n(FR-102)"]
        ExecPool["Isolated DataSource\nConnection Pool Manager"]
        Audit["Async Audit & OTel\nEmitter (FR-601)"]
    end

    subgraph MetaDB["Internal Metadata Store (PostgreSQL 16 + pgvector)"]
        MetaTables["datasources / model_versions\nsemantic_assets / audit_logs"]
        VecIndex["pgvector HNSW +\njieba tsvector GIN"]
        NotifyBus["LISTEN/NOTIFY\n(domain_published)"]
    end

    EmbedSvc["Embedding Service\n(OpenAI-compat / Local BGE-M3)"]

    subgraph Warehouses["Customer Read-Only DataSources"]
        PG["PostgreSQL"]
        MySQL["MySQL 8.0+"]
        Doris["Apache Doris"]
    end

    AgentHTTP --> Gateway --> Auth
    AgentStdio -->|Default HTTPS + JWT| Gateway
    AgentStdio -.->|--local dev mode| Auth
    Engineer --> Gateway
    Auth --> MCP
    Auth --> REST

    MCP --> Retriever
    MCP --> Compiler
    REST --> Retriever
    REST --> Compiler
    REST --> ModelMgr
    REST --> Crawler

    Compiler --> IRCache
    IRCache <-->|Startup warm + NOTIFY + 30s fallback| NotifyBus
    IRCache --> MetaTables

    Retriever --> VecIndex
    Retriever -->|250ms timeout + circuit breaker| EmbedSvc
    ModelMgr -->|Atomic pre-embed| EmbedSvc
    ModelMgr --> MetaTables
    ModelMgr --> VecIndex
    ModelMgr -->|NOTIFY on commit| NotifyBus
    Crawler --> ExecPool
    Compiler --> ExecPool
    Compiler --> Audit
    ExecPool --> PG
    ExecPool --> MySQL
    ExecPool --> Doris
    Audit --> MetaTables
```

---

## 2. Technology Stack

| Layer | Choice | Rationale |
| --- | --- | --- |
| **Language & Runtime** | Python 3.12 (`asyncio`) | Native ecosystem for AI/MCP, mature SQL AST tooling (`sqlglot`), Chinese NLP (`jieba`). |
| **Web & API Framework** | FastAPI + Uvicorn + Pydantic v2 | Strict JSON Schema generation for OpenAPI & MCP tools, async I/O, high-throughput request validation. |
| **MCP Transport** | Official `mcp` Python SDK (`FastMCP`, `stateless_http=True`) | Stateless per-request Streamable HTTP enables horizontal scaling without Redis/sticky sessions; `mcp_stdio.py` defaults to a thin HTTPS proxy (keeping `SL_MASTER_KEY` & DB access server-side) with an optional `--local` in-process mode. |
| **SQL AST & Transpiler** | `sqlglot` (offloaded via `anyio.to_thread.run_sync`) | Programmatic AST building, expression parsing, read-only AST walking, and dialect lowering across PG, MySQL, and Doris; bounded threadpool prevents event-loop stalls on cancellation timers and health probes. |
| **Metadata & Search DB** | PostgreSQL 16 + `pgvector` (`psycopg` v3 async) | Single operational component (`PRD Sec 6`) providing relational metadata, versioned YAML snapshots, HNSW vector search, `tsvector` GIN full-text search, and `LISTEN/NOTIFY` cache invalidation. |
| **Tokenization** | `jieba` + regex identifier splitter (threadpool-offloaded) | Enables Chinese phrase segmentation and `snake_case`/`camelCase` token normalization for PostgreSQL `tsvector` BM25 scoring. |
| **Target DB Drivers** | `psycopg[binary,pool]` (PG), `asyncmy` (MySQL & Doris with custom Doris type decoders) | Pure non-blocking async execution, bind parameter support, and connection-level query cancellation (`pg_cancel_backend` / `KILL QUERY`). |
| **CLI & HTTP Client** | `typer` (`semanticctl`) + `httpx` | GitOps CLI (`validate`/`apply`/`export`/`crawl`), plus async HTTP client with circuit breaker for `EmbedSvc` and `mcp_stdio` remote mode. |
| **Secrets Encryption** | `cryptography` (AES-256-GCM envelope encryption) | Protects stored warehouse passwords and API keys at rest (`FR-101`, `Sec 6`). |
| **Observability** | `opentelemetry-sdk` + `prometheus-client` + `structlog` | Structured JSON audit/app logs, trace propagation (`trace_id`), and Prometheus latency/error/guardrail metrics. |

---

## 3. Runtime Request Flows

### 3.1 Agent Query Execution Flow (`execute_semantic_query`)

```mermaid
sequenceDiagram
    autonumber
    participant Agent as AI Agent
    participant Auth as Auth Middleware
    participant Comp as Deterministic Compiler
    participant Meta as Published Model Cache (IR)
    participant Pool as DataSource Pool
    participant DB as Target Warehouse
    participant Audit as Audit Logger

    Agent->>Auth: Tool Call + Bearer JWT / Signed Context
    Auth->>Auth: Verify signature -> CallerContext(tenant, user, roles, org_scopes)
    Auth->>Comp: DSL + CallerContext
    Comp->>Meta: Load active published IR for domain/metrics
    Comp->>Comp: 1. Validate DSL fields, operators & enum aliases (FR-301)
    Comp->>Comp: 2. Partition metrics by grain & plan Join trees (FR-302)
    Comp->>Comp: 3. Lower time bounds & check FR-404 partition guardrails
    Comp->>Comp: 4. Inject per-entity scan-level RLS (FR-402)
    Comp->>Comp: 5. Build CTEs + UNION ALL merge + composite NULLIF (FR-303/304)
    Comp->>Comp: 6. Verify Read-Only AST whitelist & render dialect SQL + binds (FR-305/404)
    alt Validation / Guardrail / Ambiguity Error
        Comp-->>Agent: Structured Self-Healing Error (error_code + suggested_fix)
        Comp->>Audit: Async log failure + trace_id
    else dry_run = true
        Comp-->>Agent: Compiled SQL + applied_filters + metric_definitions (no DB exec)
    else Execute
        Comp->>Pool: Acquire connection (datasource_id, timeout=30s)
        Pool->>DB: SET statement/query timeout + Execute SQL (LIMIT+1)
        DB-->>Pool: Rows (up to limit+1)
        Pool-->>Comp: Result rows (detect is_truncated, enforce byte budget)
        Comp->>Audit: Async log success (query_id, trace_id, sql, latency, row_count)
        Comp-->>Agent: Compact data + row_count + is_truncated + lineage summary
    end
```

### 3.2 Atomic Model Publish & Multi-Pod Cache Sync (`FR-201`, `FR-203`)

1. Data Engineer / CI submits YAML bundle via `semanticctl apply` or Admin REST API (`POST /api/v1/admin/models/{domain}/publish`).
2. `ModelManager` parses YAML with line-number tracking and runs the **Static Validator (`FR-203`)**:
   * Schema syntax, required keys, unique entity/metric names.
   * Single-DataSource invariant across referenced entities.
   * SQLGlot AST parsing of all metric expressions, `virtual_view` SQL (read-only whitelist), and `rls_policies`.
   * Column existence check against latest crawled `schema_snapshots` (warning or strict block per config).
   * Multigraph invariants: duplicate unnamed edges, multiple `is_default`, safe-subgraph cycles.
3. **Atomic Pre-Embedding:** Before altering any database pointers, `ModelManager` compiles the **Intermediate Representation (IR)**, tokenizes asset cards via `jieba`, and generates all embeddings from `EmbedSvc`. If `EmbedSvc` fails or times out, publish aborts cleanly—zero partial/vectorless versions are ever exposed.
4. **Transactional Commit & Cluster Broadcast:** In a single PostgreSQL transaction, persist `model_versions` (`status='published'`), replace `semantic_assets` for the new version, update `domains.published_version_id`, and emit `NOTIFY domain_published, '<domain>:<version_id>'`.
5. **Multi-Pod Synchronization (`storage/ir_cache.py`):** Every pod pre-warms all active `published_version_id` IRs on startup, listens on `domain_published` to atomically reload changed domains in-memory, and runs a lightweight 30-second version-check poll as a fallback against missed notifications.

### 3.3 Health & Readiness Probes

* **`GET /healthz` (Liveness):** Returns `200 OK` if the FastAPI event loop is responsive.
* **`GET /readyz` (Readiness):** Verifies `MetaDB` connectivity, active `LISTEN/NOTIFY` connection, and completed startup IR cache warm-up. **Intentionally decoupled from customer warehouse health** so a single unreachable warehouse does not cause Kubernetes to pull serving pods out of rotation.

---

## 4. Proposed Repository Layout

```text
semantic-layer/
├── pyproject.toml
├── alembic/                        # PostgreSQL schema migrations
├── charts/semantic-layer/          # Helm Chart (API + optional worker + PG secrets)
├── docker/
│   └── Dockerfile
├── src/semantic_layer/
│   ├── main.py                     # FastAPI + MCP Streamable HTTP (stateless_http=True)
│   ├── mcp_stdio.py                # Dual-mode MCP Stdio (HTTPS proxy default / --local dev)
│   ├── config.py                   # Typed settings (Pydantic BaseSettings)
│   ├── cli/
│   │   └── semanticctl.py          # Typer CLI (validate, apply, export, crawl)
│   ├── auth/
│   │   ├── context.py              # CallerContext, JWT/HMAC verification, Stdio loader
│   │   └── crypto.py               # AES-256-GCM envelope encryption for credentials
│   ├── domain/
│   │   ├── yaml_schema.py          # Pydantic models for 6 YAML asset classes
│   │   ├── dsl_schema.py           # Semantic Query DSL & error response models
│   │   ├── ir.py                   # Compiled Intermediate Representation & Multigraph
│   │   └── validator.py            # FR-203 static validator + line-aware YAML parser
│   ├── compiler/
│   │   ├── pipeline.py             # End-to-end compilation orchestrator
│   │   ├── join_planner.py         # Directed multigraph, Yen k=2, prefix tree, aliases
│   │   ├── cte_builder.py          # Per-grain CTEs + UNION ALL / outer GROUP BY merge
│   │   ├── time_compiler.py        # Half-open bounds, TZ lowering, partition guardrails
│   │   ├── rls_injector.py         # Scan-level RLS predicate builder
│   │   ├── expr_compiler.py        # Metric AST resolution, conditional agg, NULLIF
│   │   ├── ast_guard.py            # Read-only AST whitelist & LIMIT+1 injector
│   │   └── dialect.py              # PG / MySQL / Doris SQLGlot rendering + bind params
│   ├── execution/
│   │   ├── pool_manager.py         # Per-DataSource isolated pools + cancellation
│   │   ├── drivers/                # pg.py, mysql.py, doris.py (timeouts, schema crawl)
│   │   └── formatter.py            # Row/byte truncation & FR-306 response packaging
│   ├── retrieval/
│   │   ├── embeddings.py           # Pluggable OpenAI-compat embedding client
│   │   ├── tokenizer.py            # jieba + identifier hybrid tokenizer
│   │   ├── indexer.py              # Asset indexing to pgvector + tsvector
│   │   ├── search.py               # Hybrid RRF retrieval (search_semantic_assets)
│   │   └── enum_lookup.py          # 2-tier lookup_dimension_values + rate limiter
│   ├── storage/
│   │   ├── db.py                   # Async psycopg pool for metadata DB
│   │   ├── ir_cache.py             # Startup warm-up + LISTEN/NOTIFY + 30s fallback cache
│   │   ├── repositories.py         # Datasource, ModelVersion, AuditLog repos
│   │   └── audit.py                # Async buffered audit writer
│   └── api/
│       ├── health.py               # /healthz (liveness) & /readyz (MetaDB + IR warm-up)
│       ├── mcp_server.py           # MCP tool definitions & context wiring
│       ├── agent_router.py         # OpenAPI REST endpoints for the 5 tools
│       └── admin_router.py         # Datasource CRUD, crawl, YAML import/export, audit
└── tests/
    ├── unit/                       # Compiler, join planner, time, RLS, AST guard tests
    ├── integration/                # Testcontainers (PG, MySQL, Doris) end-to-end SQL tests
    └── evals/                      # Golden benchmark harness (accuracy, security injection)
```

---

## 5. Non-Functional Latency & Resource Budgets (PRD Section 6)

| Metric | PRD V1.0 Target | Design Budget Breakdown |
| --- | --- | --- |
| **`search_semantic_assets` P95** | ≤ 500 ms | Embedding API/local call (≤120 ms with LRU cache; 250 ms timeout + circuit breaker degrading gracefully to BM25-only `tsvector`+`pg_trgm`) + PG query (≤40 ms) + serialization (≤10 ms). |
| **DSL-to-SQL Compilation P95** | ≤ 200 ms | Pre-warmed in-memory IR lookup (≤1 ms) + bounded `anyio` threadpool execution of validation, Yen planner, CTE AST, and SQLGlot dialect render (≤55 ms). |
| **Single-Node Concurrency** | ≥ 50 QPS | Async `uvicorn` workers; CPU-bound SQLGlot/Yen/`jieba` steps offloaded to bounded `anyio` threadpool so cancellation timers and `/healthz` never stall; per-datasource pools isolate slow warehouses. |
| **Cold-Start Metadata Sync** | 100 tables ≤ 30 s | Single batched `information_schema` / `pg_catalog` query per schema rather than per-table round trips. |
