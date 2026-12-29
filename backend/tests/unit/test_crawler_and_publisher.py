from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Self
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.retrieval.search import PostgresSemanticAssetStore
from semantic_layer.storage.crawler import (
    CrawledColumnSpec,
    CrawledTableSnapshot,
    SchemaCrawler,
)
from semantic_layer.storage.enum_store import PostgresEnumSampleStore
from semantic_layer.storage.publisher import (
    DomainNotFoundError,
    ModelPublisher,
    PublishResult,
    PublishValidationError,
)

# ---------------------------------------------------------------------------
# Shared Fake MetadataDB & Fake Warehouse Adapters
# ---------------------------------------------------------------------------


@dataclass
class _FakeMetaCursor:
    conn: _FakeMetaConnection
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(sql.split())
        self.conn.db.executed.append((normalized, params))
        if self.conn.db.on_db_execute is not None:
            self.conn.db.on_db_execute(normalized)

        if normalized.startswith("SELECT id FROM datasources WHERE name = %s"):
            name = params[0]
            ds_id = self.conn.db.datasources.get(name)
            self._rows = [(ds_id,)] if ds_id is not None else []
            return

        if normalized.startswith("INSERT INTO schema_snapshots"):
            (
                snap_id,
                ds_id,
                schema_name,
                table_name,
                table_comment,
                columns_json,
                partition_info,
            ) = params
            key = (str(ds_id), schema_name, table_name)
            self.conn.db.schema_snapshots[key] = {
                "id": str(snap_id),
                "datasource_id": str(ds_id),
                "schema_name": schema_name,
                "table_name": table_name,
                "table_comment": table_comment,
                "columns_json": json.loads(columns_json),
                "partition_info": json.loads(partition_info) if partition_info else None,
            }
            self._rows = []
            return

        if normalized.startswith("SELECT pg_advisory_xact_lock"):
            self.conn.db.advisory_locks.append(params[0])
            self._rows = [(None,)]
            return

        if normalized.startswith("SELECT id, tenant_id FROM domains WHERE name = %s FOR UPDATE"):
            existing = self.conn.db.domains.get(params[0])
            self._rows = (
                [(existing["id"], existing["tenant_id"])] if existing is not None else []
            )
            return

        if normalized.startswith("INSERT INTO domains"):
            dom_id, name, tenant_id, display_name, ds_id = params
            existing = self.conn.db.domains.get(name)
            if existing is None:
                self.conn.db.domains[name] = {
                    "id": dom_id,
                    "name": name,
                    "tenant_id": tenant_id,
                    "display_name": display_name,
                    "datasource_id": ds_id,
                    "published_version_id": None,
                }
                resolved_id = dom_id
            else:
                if tenant_id is not None:
                    existing["tenant_id"] = tenant_id
                existing["display_name"] = display_name
                existing["datasource_id"] = ds_id
                resolved_id = existing["id"]
            self._rows = [(resolved_id,)]
            return

        if "COALESCE(MAX(version_num), 0) + 1" in normalized:
            domain_id = params[0]
            nums = [
                mv["version_num"]
                for mv in self.conn.db.model_versions.values()
                if mv["domain_id"] == domain_id
            ]
            self._rows = [(max(nums, default=0) + 1,)]
            return

        if normalized.startswith("UPDATE model_versions SET status = 'archived'"):
            domain_id = params[0]
            for mv in self.conn.db.model_versions.values():
                if mv["domain_id"] == domain_id and mv["status"] == "published":
                    mv["status"] = "archived"
            self._rows = []
            return

        if normalized.startswith("INSERT INTO model_versions"):
            (
                ver_id,
                domain_id,
                version_num,
                yaml_bundle_json,
                compiled_ir_json,
                checksum_sha256,
                created_by,
            ) = params
            self.conn.db.model_versions[ver_id] = {
                "id": ver_id,
                "domain_id": domain_id,
                "version_num": version_num,
                "status": "published",
                "yaml_bundle": json.loads(yaml_bundle_json),
                "compiled_ir": json.loads(compiled_ir_json),
                "checksum_sha256": checksum_sha256,
                "created_by": created_by,
            }
            self._rows = []
            return

        if normalized.startswith("DELETE FROM semantic_assets"):
            target_id = params[0]
            self.conn.db.semantic_assets = [
                row for row in self.conn.db.semantic_assets if row["domain_id"] != target_id
            ]
            self._rows = []
            return

        if normalized.startswith("INSERT INTO semantic_assets"):
            (
                asset_id,
                domain_id,
                version_id,
                asset_type,
                asset_name,
                metadata_json,
                search_text,
                tsv_input,
                embedding,
            ) = params
            self.conn.db.semantic_assets.append(
                {
                    "id": asset_id,
                    "domain_id": domain_id,
                    "version_id": version_id,
                    "asset_type": asset_type,
                    "asset_name": asset_name,
                    "metadata_json": json.loads(metadata_json),
                    "search_text": search_text,
                    "tsv_input": tsv_input,
                    "embedding": embedding,
                }
            )
            self._rows = []
            return

        if normalized.startswith("UPDATE domains SET published_version_id"):
            ver_id, dom_id = params
            for dom in self.conn.db.domains.values():
                if dom["id"] == dom_id:
                    dom["published_version_id"] = ver_id
            self._rows = []
            return

        if normalized.startswith("SELECT pg_notify"):
            channel, payload = params
            self.conn.db.notifications.append((channel, payload))
            self._rows = [(None,)]
            return

        if "FROM domains d" in normalized and "mv.yaml_bundle" in normalized:
            domain_name = params[0]
            dom = self.conn.db.domains.get(domain_name)
            if dom is None or dom["published_version_id"] is None:
                self._rows = []
                return
            mv = self.conn.db.model_versions.get(dom["published_version_id"])
            if mv is None:
                self._rows = []
                return
            self._rows = [
                (
                    dom["name"],
                    mv["version_num"],
                    mv["checksum_sha256"],
                    dom["tenant_id"],
                    mv["yaml_bundle"],
                )
            ]
            return

        if "FROM semantic_assets sa" in normalized and "JOIN domains d" in normalized:
            domain_name, entity_name = params
            dom = self.conn.db.domains.get(domain_name)
            if dom is None or dom["published_version_id"] is None:
                self._rows = []
                return
            pub_ver = dom["published_version_id"]
            matches = [
                (row["metadata_json"],)
                for row in self.conn.db.semantic_assets
                if row["domain_id"] == dom["id"]
                and row["version_id"] == pub_ver
                and row["asset_type"] == "entity"
                and row["asset_name"] == entity_name
            ]
            self._rows = matches[:1]
            return

        raise AssertionError(f"Unhandled fake MetaDB SQL: {normalized}")

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class _FakeMetaConnection:
    db: _FakeMetaDB

    def cursor(self) -> _FakeMetaCursor:
        return _FakeMetaCursor(conn=self)

    @asynccontextmanager
    async def transaction(self):
        self.db.transaction_starts += 1
        if self.db.on_transaction_start is not None:
            self.db.on_transaction_start()
        yield self


@dataclass
class _FakeMetaPool:
    db: _FakeMetaDB

    @asynccontextmanager
    async def connection(self):
        yield _FakeMetaConnection(db=self.db)


@dataclass
class _FakeMetaDB:
    datasources: dict[str, UUID] = field(default_factory=dict)
    schema_snapshots: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    domains: dict[str, dict[str, Any]] = field(default_factory=dict)
    model_versions: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    semantic_assets: list[dict[str, Any]] = field(default_factory=list)
    advisory_locks: list[str] = field(default_factory=list)
    notifications: list[tuple[str, str]] = field(default_factory=list)
    executed: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    transaction_starts: int = 0
    on_transaction_start: Any = None
    on_db_execute: Any = None

    def __post_init__(self) -> None:
        self.pool = _FakeMetaPool(db=self)


class _FakeWarehouseAdapter:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.released = False
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.queries.append((sql, tuple(params)))
        return await self._handler(sql, tuple(params))

    async def release(self) -> None:
        self.released = True


class _FakePoolManager:
    def __init__(self, adapters: dict[str, tuple[_FakeWarehouseAdapter, str]]) -> None:
        self._adapters = adapters

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[_FakeWarehouseAdapter, str, None]:
        adapter, dialect = self._adapters[datasource]
        return adapter, dialect, None


def _embedding_client(
    vectors: list[list[float]] | None = None,
    *,
    status_code: int = 200,
    on_call: Any = None,
) -> EmbeddingClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if on_call is not None:
            on_call()
        if status_code >= 400:
            return httpx.Response(status_code, json={"error": "upstream unavailable"})
        payload = json.loads(request.content.decode("utf-8"))
        inputs = payload["input"]
        count = 1 if isinstance(inputs, str) else len(inputs)
        data = []
        for idx in range(count):
            vec = vectors[idx] if vectors is not None else [0.1 * (idx + 1), 0.2, 0.3, 0.4]
            data.append({"index": idx, "embedding": vec})
        return httpx.Response(200, json={"data": data})

    dim = len(vectors[0]) if vectors else 4
    return EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=dim,
        transport=httpx.MockTransport(handler),
    )


def _valid_single_yaml(domain: str = "sales", datasource: str = "prod_pg") -> str:
    return f"""
version: "1.0"
domain: {domain}
display_name: Sales Analytics
datasource: {datasource}
timezone: Asia/Shanghai
entities:
  - name: sales_order
    display_name: 销售订单
    description: 交易订单明细表
    primary_key: order_id
    default_time_dimension: order_date
    caveats:
      - 排除测试订单
    physical_source:
      table: dwd.fact_sales_order
    dimensions:
      - name: order_id
        column: order_id
        type: string
      - name: order_date
        column: order_date
        type: date
      - name: region
        column: region_code
        type: string
        description: 销售区域
        enum_mapping:
          EAST_CHINA:
            - 华东
            - 华东区
          NORTH_CHINA:
            - 华北
    measures:
      - name: total_amount
        column: total_amount
        type: decimal
metrics:
  - name: gmv
    display_name: 成交额
    type: atomic
    entity: sales_order
    expression: SUM(total_amount)
    unit: CNY
    description: 总成交金额
glossary:
  - term: GMV
    synonyms:
      - 成交额
      - 交易额
    mapped_metrics:
      - gmv
    definition: 商品交易总额
verified_queries:
  - id: vq_gmv_by_region
    question: 各区域成交额是多少？
    dsl:
      metrics:
        - gmv
      dimensions:
        - sales_order.region
"""


# ---------------------------------------------------------------------------
# 1. PostgresSemanticAssetStore vec_candidates IS NOT NULL guard
# ---------------------------------------------------------------------------


def test_build_search_sql_filters_null_embeddings_in_vec_candidates() -> None:
    sql, params = PostgresSemanticAssetStore.build_search_sql(
        version_ids=["11111111-1111-1111-1111-111111111111"],
        tokenized_query="gmv",
        raw_query="gmv",
        query_embedding=[0.1, 0.2, 0.3],
        asset_types=["metric"],
        candidate_limit=10,
    )
    assert "sa.embedding IS NOT NULL" in sql
    vec_cte = sql.split("bm25_candidates")[0]
    assert "AND sa.embedding IS NOT NULL" in vec_cte
    assert sql.count("%s") == len(params)


# ---------------------------------------------------------------------------
# 2. SchemaCrawler (PG / MySQL / Doris)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schema_crawler_rejects_empty_schemas_and_releases_adapter_on_error() -> None:
    meta_db = _FakeMetaDB(datasources={"wh_pg": uuid.uuid4()})

    async def failing_handler(_sql: str, _params: tuple[Any, ...]) -> list[dict[str, Any]]:
        raise RuntimeError("warehouse offline")

    adapter = _FakeWarehouseAdapter(failing_handler)
    crawler = SchemaCrawler(meta_db, _FakePoolManager({"wh_pg": (adapter, "postgresql")}))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="schemas"):
        await crawler.crawl("wh_pg", [])

    with pytest.raises(RuntimeError, match="warehouse offline"):
        await crawler.crawl("wh_pg", ["public"])
    assert adapter.released is True


@pytest.mark.asyncio
async def test_schema_crawler_postgresql_batch_and_single_transaction_upsert() -> None:
    ds_id = uuid.uuid4()
    meta_db = _FakeMetaDB(datasources={"wh_pg": ds_id})

    async def pg_handler(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "pg_catalog.pg_class" in sql
        assert "pg_attribute" in sql
        assert "pg_description" in sql
        assert "pg_index" in sql and "indisprimary" in sql
        assert "pg_partitioned_table" in sql
        assert params == (["dwd"],)
        return [
            {
                "schema_name": "dwd",
                "table_name": "fact_orders",
                "table_comment": "Orders fact table",
                "column_name": "order_id",
                "column_type": "bigint",
                "is_nullable": False,
                "column_comment": "Primary key",
                "is_pk": True,
                "partition_strategy": "r",
                "partition_columns": ["order_date"],
            },
            {
                "schema_name": "dwd",
                "table_name": "fact_orders",
                "table_comment": "Orders fact table",
                "column_name": "order_date",
                "column_type": "date",
                "is_nullable": False,
                "column_comment": "Partition date",
                "is_pk": False,
                "partition_strategy": "r",
                "partition_columns": ["order_date"],
            },
        ]

    adapter = _FakeWarehouseAdapter(pg_handler)
    crawler = SchemaCrawler(meta_db, _FakePoolManager({"wh_pg": (adapter, "postgresql")}))  # type: ignore[arg-type]
    summary = await crawler.crawl("wh_pg", ["dwd"])

    assert adapter.released is True
    assert len(adapter.queries) == 1
    assert meta_db.transaction_starts == 1
    assert summary["datasource_id"] == str(ds_id)
    assert summary["tables_crawled"] == 1
    snap = CrawledTableSnapshot.model_validate(summary["snapshots"][0])
    assert snap.schema_name == "dwd"
    assert snap.table_name == "fact_orders"
    assert snap.table_comment == "Orders fact table"
    assert snap.columns_json == [
        CrawledColumnSpec(
            name="order_id", type="bigint", nullable=False, comment="Primary key", is_pk=True
        ),
        CrawledColumnSpec(
            name="order_date", type="date", nullable=False, comment="Partition date", is_pk=False
        ),
    ]
    assert snap.partition_info == {"type": "RANGE", "columns": ["order_date"]}
    assert (str(ds_id), "dwd", "fact_orders") in meta_db.schema_snapshots


@pytest.mark.asyncio
async def test_schema_crawler_mysql_batch_queries() -> None:
    ds_id = uuid.uuid4()
    meta_db = _FakeMetaDB(datasources={"wh_mysql": ds_id})

    async def mysql_handler(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        low = sql.lower()
        assert params == ("sales_db",)
        if "information_schema.tables" in low:
            return [
                {
                    "TABLE_SCHEMA": "sales_db",
                    "TABLE_NAME": "orders",
                    "TABLE_COMMENT": "MySQL orders",
                    "TABLE_TYPE": "BASE TABLE",
                }
            ]
        if "information_schema.columns" in low:
            return [
                {
                    "TABLE_SCHEMA": "sales_db",
                    "TABLE_NAME": "orders",
                    "COLUMN_NAME": "id",
                    "COLUMN_TYPE": "bigint",
                    "IS_NULLABLE": "NO",
                    "COLUMN_COMMENT": "Order ID",
                },
                {
                    "TABLE_SCHEMA": "sales_db",
                    "TABLE_NAME": "orders",
                    "COLUMN_NAME": "dt",
                    "COLUMN_TYPE": "date",
                    "IS_NULLABLE": "NO",
                    "COLUMN_COMMENT": "",
                },
            ]
        if "information_schema.key_column_usage" in low:
            return [
                {
                    "TABLE_SCHEMA": "sales_db",
                    "TABLE_NAME": "orders",
                    "COLUMN_NAME": "id",
                }
            ]
        if "information_schema.partitions" in low:
            return [
                {
                    "TABLE_SCHEMA": "sales_db",
                    "TABLE_NAME": "orders",
                    "PARTITION_METHOD": "RANGE",
                    "PARTITION_EXPRESSION": "`dt`",
                }
            ]
        raise AssertionError(f"Unexpected MySQL query: {sql}")

    adapter = _FakeWarehouseAdapter(mysql_handler)
    crawler = SchemaCrawler(meta_db, _FakePoolManager({"wh_mysql": (adapter, "mysql")}))  # type: ignore[arg-type]
    summary = await crawler.crawl("wh_mysql", ["sales_db"])

    assert adapter.released is True
    assert meta_db.transaction_starts == 1
    assert summary["tables_crawled"] == 1
    snap = summary["snapshots"][0]
    assert snap["columns_json"] == [
        {"name": "id", "type": "bigint", "nullable": False, "comment": "Order ID", "is_pk": True},
        {"name": "dt", "type": "date", "nullable": False, "comment": None, "is_pk": False},
    ]
    assert snap["partition_info"] == {"type": "RANGE", "columns": ["dt"]}


@pytest.mark.asyncio
async def test_schema_crawler_doris_bounded_concurrency_and_identifier_validation() -> None:
    ds_id = uuid.uuid4()
    meta_db = _FakeMetaDB(datasources={"wh_doris": ds_id})
    active_partitions = 0
    peak_partitions = 0

    async def doris_handler(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        nonlocal active_partitions, peak_partitions
        low = sql.lower()
        if "information_schema.tables" in low:
            return [
                {
                    "TABLE_SCHEMA": "doris_db",
                    "TABLE_NAME": f"tbl_{idx}",
                    "TABLE_COMMENT": f"Table {idx}",
                    "TABLE_TYPE": "BASE TABLE",
                }
                for idx in range(5)
            ]
        if "information_schema.columns" in low:
            return [
                {
                    "TABLE_SCHEMA": "doris_db",
                    "TABLE_NAME": f"tbl_{idx}",
                    "COLUMN_NAME": "dt",
                    "COLUMN_TYPE": "date",
                    "IS_NULLABLE": "NO",
                    "COLUMN_KEY": "PRI",
                    "COLUMN_COMMENT": "Partition date",
                }
                for idx in range(5)
            ]
        if sql.startswith("SHOW PARTITIONS FROM "):
            active_partitions += 1
            peak_partitions = max(peak_partitions, active_partitions)
            await asyncio.sleep(0.01)
            active_partitions -= 1
            return [{"PartitionKey": "dt", "Range": "[types: [DATE]; keys: [2026-01-01]; )"}]
        raise AssertionError(f"Unexpected Doris query: {sql}")

    adapter = _FakeWarehouseAdapter(doris_handler)
    crawler = SchemaCrawler(
        meta_db,
        _FakePoolManager({"wh_doris": (adapter, "doris")}),  # type: ignore[arg-type]
        max_doris_concurrency=2,
    )
    summary = await crawler.crawl("wh_doris", ["doris_db"])

    assert adapter.released is True
    assert summary["tables_crawled"] == 5
    assert 1 <= peak_partitions <= 2
    assert summary["snapshots"][0]["columns_json"][0]["is_pk"] is True
    assert summary["snapshots"][0]["partition_info"] == {"type": "RANGE", "columns": ["dt"]}

    # Unsafe table identifier must be rejected before interpolating SHOW PARTITIONS
    async def bad_doris_handler(sql: str, _params: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "information_schema.tables" in sql.lower():
            return [
                {
                    "TABLE_SCHEMA": "doris_db",
                    "TABLE_NAME": "evil; DROP TABLE x",
                    "TABLE_COMMENT": "",
                    "TABLE_TYPE": "BASE TABLE",
                }
            ]
        return []

    bad_adapter = _FakeWarehouseAdapter(bad_doris_handler)
    bad_crawler = SchemaCrawler(
        meta_db,
        _FakePoolManager({"wh_doris": (bad_adapter, "doris")}),  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="Unsafe"):
        await bad_crawler.crawl("wh_doris", ["doris_db"])
    assert bad_adapter.released is True


# ---------------------------------------------------------------------------
# 3. ModelPublisher & PostgresEnumSampleStore
# ---------------------------------------------------------------------------


def test_model_publisher_validate_bundle_supports_multifile_with_line_numbers() -> None:
    publisher = ModelPublisher(_FakeMetaDB())  # type: ignore[arg-type]
    files = {
        "domain.yaml": 'version: "1.0"\ndomain: sales\ndatasource: prod_pg\n',
        "entities/orders.yaml": (
            "entities:\n"
            "  - name: sales_order\n"
            "    primary_key: missing_pk\n"
            "    dimensions:\n"
            "      - name: order_id\n"
            "        column: order_id\n"
            "        type: string\n"
        ),
    }
    res = publisher.validate_bundle(files)
    assert res.valid is False
    val002 = next(issue for issue in res.errors if issue.rule_id == "VAL-002")
    assert val002.file_path == "entities/orders.yaml"
    assert val002.line == 3


@pytest.mark.asyncio
async def test_model_publisher_rejects_invalid_bundle_or_domain_mismatch_without_db_write() -> None:
    meta_db = _FakeMetaDB(datasources={"prod_pg": uuid.uuid4()})
    publisher = ModelPublisher(meta_db, embedding_client=_embedding_client())  # type: ignore[arg-type]

    invalid_files = {"domain.yaml": "version: '1.0'\ndomain: sales\nentities: [{name: e, primary_key: nope}]\n"}
    with pytest.raises(PublishValidationError) as exc_info:
        await publisher.publish("sales", invalid_files, created_by="admin-1")
    assert exc_info.value.validation_result.valid is False
    assert meta_db.transaction_starts == 0

    valid_files = {"domain.yaml": _valid_single_yaml(domain="other_domain")}
    with pytest.raises(PublishValidationError) as mismatch_exc:
        await publisher.publish("sales", valid_files, created_by="admin-1")
    assert mismatch_exc.value.validation_result.valid is False
    assert meta_db.transaction_starts == 0


@pytest.mark.asyncio
async def test_model_publisher_transactional_publish_export_and_enum_sample_store() -> None:
    ds_id = uuid.uuid4()
    timeline: list[str] = []
    meta_db = _FakeMetaDB(
        datasources={"prod_pg": ds_id},
        on_transaction_start=lambda: timeline.append("db_tx_start"),
    )
    embed_client = _embedding_client(on_call=lambda: timeline.append("embed_call"))
    publisher = ModelPublisher(meta_db, embedding_client=embed_client)  # type: ignore[arg-type]

    files = {"domain.yaml": _valid_single_yaml()}
    res1 = await publisher.publish(
        "sales",
        files,
        created_by="alice",
        tenant_id="tenant_a",
    )

    assert isinstance(res1, PublishResult)
    assert res1.domain == "sales"
    assert res1.version_num == 1
    assert res1.assets_indexed == 4
    assert res1.warnings == []
    assert len(res1.checksum_sha256) == 64

    # Embedding MUST happen before the DB transaction is opened
    assert timeline == ["embed_call", "db_tx_start"]
    assert meta_db.advisory_locks == ["sales"]
    assert meta_db.notifications == [("domain_published", "sales")]

    # Entity metadata_json carries enriched Tier-1 enum_values
    enum_store = PostgresEnumSampleStore(meta_db)  # type: ignore[arg-type]
    samples = await enum_store.get_samples(
        domain="sales",
        entity="sales_order",
        dimension="region",
    )
    assert samples == ["EAST_CHINA", "NORTH_CHINA"]
    assert (
        await enum_store.get_samples(domain="sales", entity="sales_order", dimension="missing")
        == []
    )
    assert (
        await enum_store.get_samples(domain="unknown", entity="sales_order", dimension="region")
        == []
    )

    # Second publish increments version_num and archives v1
    res2 = await publisher.publish(
        "sales",
        files,
        created_by="bob",
        tenant_id="tenant_a",
    )
    assert res2.version_num == 2
    v1_row = meta_db.model_versions[UUID(res1.version_id)]
    v2_row = meta_db.model_versions[UUID(res2.version_id)]
    assert v1_row["status"] == "archived"
    assert v2_row["status"] == "published"

    exported = await publisher.export_domain("sales")
    assert exported == {
        "domain": "sales",
        "version_num": 2,
        "checksum_sha256": res2.checksum_sha256,
        "tenant_id": "tenant_a",
        "files": files,
    }

    with pytest.raises(DomainNotFoundError):
        await publisher.export_domain("nonexistent")


@pytest.mark.asyncio
async def test_model_publisher_degrades_gracefully_when_embeddings_fail_or_unconfigured() -> None:
    ds_id = uuid.uuid4()
    meta_db = _FakeMetaDB(datasources={"prod_pg": ds_id})
    files = {"domain.yaml": _valid_single_yaml()}

    # Case 1: embedding_client is None
    pub_no_embed = ModelPublisher(meta_db, embedding_client=None)  # type: ignore[arg-type]
    res_no_embed = await pub_no_embed.publish("sales", files, created_by="alice")
    assert res_no_embed.version_num == 1
    assert len(res_no_embed.warnings) == 1
    assert all(asset["embedding"] is None for asset in meta_db.semantic_assets)

    # Case 2: embedding_client raises HTTP 503
    pub_fail_embed = ModelPublisher(
        meta_db,  # type: ignore[arg-type]
        embedding_client=_embedding_client(status_code=503),
    )
    res_fail_embed = await pub_fail_embed.publish("sales", files, created_by="bob")
    assert res_fail_embed.version_num == 2
    assert len(res_fail_embed.warnings) == 1
    assert all(asset["embedding"] is None for asset in meta_db.semantic_assets)

    # Case 3: embedding_client returns None for one of the cards
    class _PartialNoneClient:
        async def embed_documents(self, texts: list[str]) -> list[list[float] | None]:
            return [[0.1, 0.2] if idx == 0 else None for idx in range(len(texts))]

    pub_partial = ModelPublisher(meta_db, embedding_client=_PartialNoneClient())  # type: ignore[arg-type]
    res_partial = await pub_partial.publish("sales", files, created_by="carol")
    assert res_partial.version_num == 3
    assert len(res_partial.warnings) == 1
    v3_assets = [
        asset for asset in meta_db.semantic_assets if str(asset["version_id"]) == res_partial.version_id
    ]
    assert v3_assets[0]["embedding"] == "[0.1,0.2]"
    assert all(asset["embedding"] is None for asset in v3_assets[1:])

    # Cross-tenant re-publish is blocked by ModelPublisher.publish
    from semantic_layer.domain.yaml_schema import DomainBundle
    from semantic_layer.storage.publisher import DomainTenantForbiddenError

    with pytest.raises(ValidationError):
        DomainBundle.model_validate(
            {
                "version": "1.0",
                "domain": "sales",
                "datasource": "prod_pg",
                "allowed_tenants": ["tenant_a"],
            }
        )

    await pub_no_embed.publish(
        "tenant_owned",
        {"domain.yaml": _valid_single_yaml(domain="tenant_owned")},
        created_by="alice",
        tenant_id="tenant_a",
    )
    with pytest.raises(DomainTenantForbiddenError):
        await pub_no_embed.publish(
            "tenant_owned",
            {"domain.yaml": _valid_single_yaml(domain="tenant_owned")},
            created_by="bob",
            tenant_id="tenant_b",
        )


@pytest.mark.asyncio
async def test_postgres_enum_sample_store_reads_fallback_keys() -> None:
    dom_id = uuid.uuid4()
    ver_id = uuid.uuid4()
    meta_db = _FakeMetaDB(
        domains={
            "sales": {
                "id": dom_id,
                "name": "sales",
                "tenant_id": None,
                "display_name": "Sales",
                "datasource_id": uuid.uuid4(),
                "published_version_id": ver_id,
            }
        },
        semantic_assets=[
            {
                "id": uuid.uuid4(),
                "domain_id": dom_id,
                "version_id": ver_id,
                "asset_type": "entity",
                "asset_name": "sales_order",
                "metadata_json": {
                    "name": "sales_order",
                    "dimensions": [
                        {"name": "channel", "type": "string", "sample_values": ["APP", "WEB"]}
                    ],
                },
                "search_text": "sales_order",
                "tsv_input": "sales order",
                "embedding": None,
            }
        ],
    )
    store = PostgresEnumSampleStore(meta_db)  # type: ignore[arg-type]
    assert await store.get_samples(domain="sales", entity="sales_order", dimension="channel") == [
        "APP",
        "WEB",
    ]
