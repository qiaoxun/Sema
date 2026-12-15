# SemanticLayer for Agent — V1.0 Technical Architecture & Specification

> **Status:** Design Specification (Pre-Implementation)  
> **Source PRD:** [PRD.md](./PRD.md)  
> **Target Scope:** V1.0 (MVP) with schema/interface hooks for V1.1 (P1) and V2.0 (P2)  
> **Target Stack:** Python 3.12 · FastAPI · Pydantic v2 · SQLGlot · Official MCP Python SDK · PostgreSQL + `pgvector` · `jieba`

---

## Specification Index

| Document | Coverage | Key PRD Requirements |
| --- | --- | --- |
| [01-architecture.md](./docs/spec/01-architecture.md) | System context, component topology, runtime request flows, tech stack, repository layout, non-functional budgets | Sec 1, 2, 5, 6 |
| [02-yaml-dsl-schema.md](./docs/spec/02-yaml-dsl-schema.md) | Declarative YAML SSOT specification (all 6 asset classes, RLS, partition, virtual views), Semantic Query DSL schema, static validator (`FR-203`) | Sec 3, FR-201, FR-203, FR-301 |
| [03-compiler-engine.md](./docs/spec/03-compiler-engine.md) | End-to-end compilation pipeline: multigraph Join planner (`FR-302`), role-playing aliases, `UNION ALL` + `GROUP BY` anti-fan-out CTEs (`FR-303`), derived/composite metric expansion (`FR-304`), half-open time lowering, multi-dialect AST (`FR-305`) | FR-301 to FR-306 |
| [04-security-guardrails.md](./docs/spec/04-security-guardrails.md) | Auth context propagation (`FR-401`), per-entity scan-level RLS (`FR-402`), read-only AST whitelist & `virtual_view` validation, partition-key guardrails, `limit + 1` truncation, dialect timeouts & active cancellation (`FR-404`), AES-256-GCM secrets | FR-101, FR-401, FR-402, FR-404, Sec 6 |
| [05-retrieval-mcp-api.md](./docs/spec/05-retrieval-mcp-api.md) | Hybrid search (`pgvector` HNSW + `jieba` `tsvector` + RRF), pluggable OpenAI-compatible embeddings, two-tier `lookup_dimension_values` with RLS, MCP Server (Streamable HTTP / Stdio) & OpenAPI REST tool contracts, self-healing error catalog | Sec 4.5, FR-301, FR-306 |
| [06-storage-ops.md](./docs/spec/06-storage-ops.md) | PostgreSQL metadata DDL (versioned YAML bundles + IR snapshots + audit logs), schema crawler (`FR-102`), per-datasource isolated connection pools, Prometheus/OTel observability, Docker/Helm deployment & V1.1/V2.0 extension points | FR-101, FR-102, FR-204, FR-601, Sec 6, 7 |

---

## Core Architectural Decisions Summary

1. **Single-DataSource Compilation Boundary:** Entities within a business domain bind to one `DataSource`. Cross-domain queries are permitted only when all referenced entities share the same `DataSource` (no federated cross-engine SQL in V1.0).
2. **Restricted SQLGlot Expression AST:** Metric expressions and filters use SQLGlot-parsed expressions over semantic field/metric names—never opaque raw SQL strings—supporting `NULLIF(denom, 0)` wrapping, subquery/UDF rejection, and dialect-independent transpilation.
3. **Multigraph Join Planner (`FR-302`):** Asymmetric cardinality weights (`1:1=1`, `N:1=2`, `1:N=100`, `M:N=∞`), Yen's `k=2` tie detection, fail-fast `AMBIGUOUS_JOIN_PATH` errors, role-qualified fields + `join_hints`, and prefix-tree path-scoped table aliases.
4. **Anti-Fan-Out Multi-Grain Merge (`FR-303`):** Pre-aggregate each fact grain in its own CTE (`<= 1` row per shared dimension tuple), merge via `UNION ALL` with typed `NULL`s, and collapse with an outer `GROUP BY` + `MAX()`—uniform across PostgreSQL, MySQL, and Apache Doris.
5. **Half-Open Time & Per-Grain Partition Guardrails (`FR-404`):** Inclusive calendar `date_range` lowers to unwrapped half-open `[start, next_day)` predicates matched to physical column types; `require_filter` and `max_range_days` run per grain CTE and reject fast.
6. **Zero-Trust Auth & Scan-Level RLS (`FR-401`, `FR-402`):** Verified JWT/HMAC context on HTTP/Streamable-HTTP and process-pinned identity on MCP Stdio (never LLM-supplied); RLS injected per entity before joins, fail-closed `403` on missing claims.
7. **Self-Contained Metadata & Search (`pgvector` + `tsvector`):** PostgreSQL stores versioned YAML bundles + compiled IR (`draft`/`published` schema ready for V1.1), `pgvector` HNSW embeddings, `jieba`-tokenized `tsvector` for Chinese/English BM25 via RRF, and 30-day partitioned audit logs.
