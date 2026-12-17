from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.compiler.dialect import DialectName
from semantic_layer.execution.drivers._common import maybe_await
from semantic_layer.execution.pool_manager import DatasourceNotFoundError
from semantic_layer.retrieval.enum_lookup import WarehouseAdapterResolver
from semantic_layer.storage.db import MetadataDB

_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PG_PART_STRATEGY_MAP = {
    "r": "RANGE",
    "range": "RANGE",
    "l": "LIST",
    "list": "LIST",
    "h": "HASH",
    "hash": "HASH",
}


class CrawledColumnSpec(BaseModel):
    """Physical column metadata stored inside schema_snapshots.columns_json."""

    model_config = ConfigDict(frozen=True)

    name: str
    type: str
    nullable: bool
    comment: str | None = None
    is_pk: bool = False


class CrawledTableSnapshot(BaseModel):
    """Crawled physical table snapshot matching schema_snapshots columns."""

    model_config = ConfigDict(frozen=True)

    schema_name: str
    table_name: str
    table_comment: str | None = None
    columns_json: list[CrawledColumnSpec] = Field(default_factory=list)
    partition_info: dict[str, Any] | None = None


class StoredTableSnapshot(CrawledTableSnapshot):
    """Persisted physical table snapshot including crawl timestamp."""

    crawled_at: datetime | None = None


def _validate_identifier(value: str, *, kind: str) -> str:
    if not _SAFE_IDENTIFIER_RE.match(value):
        raise ValueError(f"Unsafe {kind} identifier: {value!r}")
    return value


def _get_ci(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    if key in row:
        return row[key]
    target = key.casefold()
    for k, v in row.items():
        if k.casefold() == target:
            return v
    return default


def _clean_comment(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _is_nullable_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    return str(value).strip().upper() in {"YES", "TRUE", "1", "T"}


def _extract_partition_columns(expr: Any) -> list[str]:
    if expr is None:
        return []
    if isinstance(expr, (list, tuple)):
        return [str(item).strip() for item in expr if item is not None and str(item).strip()]
    raw = str(expr).strip()
    if not raw:
        return []
    cleaned = raw.replace("`", "").replace('"', "")
    if "(" in cleaned and cleaned.endswith(")"):
        inner = cleaned[cleaned.find("(") + 1 : -1]
        cleaned = inner
    cols = [part.strip().split()[-1] for part in cleaned.split(",") if part.strip()]
    return [col for col in cols if col]


def _normalize_pg_partition_info(strategy: Any, columns: Any) -> dict[str, Any] | None:
    if strategy is None:
        return None
    strat_key = str(strategy).strip().lower()
    part_type = _PG_PART_STRATEGY_MAP.get(strat_key, str(strategy).strip().upper())
    part_cols = _extract_partition_columns(columns)
    return {"type": part_type, "columns": part_cols}


def _build_mysql_partition_info(
    method: Any, expression: Any
) -> dict[str, Any] | None:
    if method is None:
        return None
    part_type = str(method).strip().upper()
    if not part_type:
        return None
    return {"type": part_type, "columns": _extract_partition_columns(expression)}


def _build_doris_partition_info(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    for row in rows:
        raw_key = _get_ci(row, "PartitionKey")
        if raw_key is None:
            continue
        key_text = str(raw_key).strip()
        if not key_text or key_text.upper() == "NULL":
            continue
        cols = [part.strip() for part in key_text.split(",") if part.strip()]
        if not cols:
            continue
        raw_type = _get_ci(row, "PartitionType")
        if raw_type is not None and str(raw_type).strip():
            part_type = str(raw_type).strip().upper()
        else:
            range_text = str(_get_ci(row, "Range") or "").lower()
            part_type = "LIST" if "list" in range_text else "RANGE"
        return {"type": part_type, "columns": cols}
    return None


class SchemaCrawler:
    """FR-102 batched physical schema crawler across PostgreSQL, MySQL, and Apache Doris."""

    def __init__(
        self,
        meta_db: MetadataDB,
        pool_manager: WarehouseAdapterResolver,
        *,
        max_doris_concurrency: int = 8,
    ) -> None:
        if max_doris_concurrency < 1:
            raise ValueError("max_doris_concurrency must be >= 1")
        self._meta_db = meta_db
        self._pool_manager = pool_manager
        self._max_doris_concurrency = max_doris_concurrency

    async def crawl(
        self,
        datasource_name: str,
        schemas: Sequence[str],
    ) -> dict[str, Any]:
        """Crawl target schemas in batched queries and upsert schema_snapshots in one tx."""
        clean_schemas = list(
            dict.fromkeys(s.strip() for s in schemas if isinstance(s, str) and s.strip())
        )
        if not clean_schemas:
            raise ValueError("schemas must be a non-empty list")

        adapter, dialect, _ = await self._pool_manager.resolve_adapter(datasource_name)
        try:
            snapshots = await self._crawl_warehouse(adapter, dialect, clean_schemas)
        finally:
            release = getattr(adapter, "release", None)
            if release is not None:
                await maybe_await(release())

        ds_id = await self._upsert_snapshots(datasource_name, snapshots)
        return {
            "datasource_id": str(ds_id),
            "tables_crawled": len(snapshots),
            "snapshots": [snap.model_dump(mode="json") for snap in snapshots],
        }

    async def list_snapshots(
        self,
        datasource_id: UUID,
        *,
        schema_name: str | None = None,
    ) -> list[StoredTableSnapshot]:
        """Return persisted table snapshots for a datasource ordered by schema_name, table_name."""
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        clean_schema = schema_name.strip() if schema_name is not None else None
        if clean_schema:
            sql = """
            SELECT schema_name, table_name, table_comment, columns_json, partition_info, crawled_at
            FROM schema_snapshots
            WHERE datasource_id = %s AND schema_name = %s
            ORDER BY schema_name, table_name
            """
            params: tuple[Any, ...] = (ds_id, clean_schema)
        else:
            sql = """
            SELECT schema_name, table_name, table_comment, columns_json, partition_info, crawled_at
            FROM schema_snapshots
            WHERE datasource_id = %s
            ORDER BY schema_name, table_name
            """
            params = (ds_id,)

        async with self._meta_db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()

        results: list[StoredTableSnapshot] = []
        for row in rows:
            raw_cols = row[3]
            if isinstance(raw_cols, str):
                raw_cols = json.loads(raw_cols)
            cols = [CrawledColumnSpec.model_validate(col) for col in (raw_cols or ())]

            raw_part = row[4]
            if isinstance(raw_part, str):
                raw_part = json.loads(raw_part)

            results.append(
                StoredTableSnapshot(
                    schema_name=str(row[0]),
                    table_name=str(row[1]),
                    table_comment=row[2],
                    columns_json=cols,
                    partition_info=dict(raw_part) if isinstance(raw_part, Mapping) else None,
                    crawled_at=row[5],
                )
            )
        return results

    async def _crawl_warehouse(
        self,
        adapter: Any,
        dialect: DialectName,
        schemas: list[str],
    ) -> list[CrawledTableSnapshot]:
        if dialect == "postgresql":
            return await self._crawl_postgresql(adapter, schemas)
        if dialect == "mysql":
            return await self._crawl_mysql(adapter, schemas)
        if dialect == "doris":
            return await self._crawl_doris(adapter, schemas)
        raise ValueError(f"Unsupported dialect for schema crawl: {dialect!r}")

    async def _crawl_postgresql(
        self,
        adapter: Any,
        schemas: list[str],
    ) -> list[CrawledTableSnapshot]:
        sql = """
        SELECT
            n.nspname AS schema_name,
            c.relname AS table_name,
            td.description AS table_comment,
            a.attname AS column_name,
            pg_catalog.format_type(a.atttypid, a.atttypmod) AS column_type,
            NOT a.attnotnull AS is_nullable,
            cd.description AS column_comment,
            COALESCE(a.attnum = ANY(i.indkey), false) AS is_pk,
            pt.partstrat::text AS partition_strategy,
            (
                SELECT array_agg(pa.attname ORDER BY ord.n)
                FROM unnest(pt.partattrs) WITH ORDINALITY AS ord(attnum, n)
                JOIN pg_catalog.pg_attribute pa
                  ON pa.attrelid = c.oid AND pa.attnum = ord.attnum
            ) AS partition_columns
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_catalog.pg_description td
               ON td.objoid = c.oid AND td.classoid = 'pg_class'::regclass AND td.objsubid = 0
        LEFT JOIN pg_catalog.pg_attribute a
               ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        LEFT JOIN pg_catalog.pg_description cd
               ON cd.objoid = c.oid AND cd.classoid = 'pg_class'::regclass AND cd.objsubid = a.attnum
        LEFT JOIN pg_catalog.pg_index i
               ON i.indrelid = c.oid AND i.indisprimary
        LEFT JOIN pg_catalog.pg_partitioned_table pt
               ON pt.partrelid = c.oid
        WHERE n.nspname = ANY(%s)
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND NOT c.relispartition
        ORDER BY n.nspname, c.relname, a.attnum
        """
        rows = await adapter.execute(sql, (schemas,))
        tables: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            schema_name = str(_get_ci(row, "schema_name"))
            table_name = str(_get_ci(row, "table_name"))
            key = (schema_name, table_name)
            entry = tables.get(key)
            if entry is None:
                part_cols = _get_ci(row, "partition_columns")
                if part_cols is None:
                    part_cols = _get_ci(row, "pg_partkey")
                entry = {
                    "schema_name": schema_name,
                    "table_name": table_name,
                    "table_comment": _clean_comment(_get_ci(row, "table_comment")),
                    "columns": [],
                    "partition_info": _normalize_pg_partition_info(
                        _get_ci(row, "partition_strategy"),
                        part_cols,
                    ),
                }
                tables[key] = entry

            col_name = _get_ci(row, "column_name")
            if col_name is not None:
                entry["columns"].append(
                    CrawledColumnSpec(
                        name=str(col_name),
                        type=str(_get_ci(row, "column_type") or ""),
                        nullable=_is_nullable_flag(_get_ci(row, "is_nullable")),
                        comment=_clean_comment(_get_ci(row, "column_comment")),
                        is_pk=bool(_get_ci(row, "is_pk")),
                    )
                )

        return [
            CrawledTableSnapshot(
                schema_name=item["schema_name"],
                table_name=item["table_name"],
                table_comment=item["table_comment"],
                columns_json=item["columns"],
                partition_info=item["partition_info"],
            )
            for item in tables.values()
        ]

    async def _crawl_mysql(
        self,
        adapter: Any,
        schemas: list[str],
    ) -> list[CrawledTableSnapshot]:
        placeholders = ", ".join(["%s"] * len(schemas))
        schema_params = tuple(schemas)

        table_rows = await adapter.execute(
            f"""
            SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_COMMENT, TABLE_TYPE
            FROM information_schema.tables
            WHERE TABLE_SCHEMA IN ({placeholders})
              AND TABLE_TYPE IN ('BASE TABLE', 'VIEW')
            ORDER BY TABLE_SCHEMA, TABLE_NAME
            """,
            schema_params,
        )
        col_rows = await adapter.execute(
            f"""
            SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_COMMENT
            FROM information_schema.columns
            WHERE TABLE_SCHEMA IN ({placeholders})
            ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
            """,
            schema_params,
        )
        pk_rows = await adapter.execute(
            f"""
            SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME
            FROM information_schema.key_column_usage
            WHERE TABLE_SCHEMA IN ({placeholders})
              AND CONSTRAINT_NAME = 'PRIMARY'
            """,
            schema_params,
        )
        part_rows = await adapter.execute(
            f"""
            SELECT TABLE_SCHEMA, TABLE_NAME, PARTITION_METHOD, PARTITION_EXPRESSION
            FROM information_schema.partitions
            WHERE TABLE_SCHEMA IN ({placeholders})
              AND PARTITION_NAME IS NOT NULL
            """,
            schema_params,
        )

        pk_cols: dict[tuple[str, str], set[str]] = {}
        for row in pk_rows:
            key = (str(_get_ci(row, "TABLE_SCHEMA")), str(_get_ci(row, "TABLE_NAME")))
            col_name = _get_ci(row, "COLUMN_NAME")
            if col_name is not None:
                pk_cols.setdefault(key, set()).add(str(col_name))

        partitions: dict[tuple[str, str], dict[str, Any]] = {}
        for row in part_rows:
            key = (str(_get_ci(row, "TABLE_SCHEMA")), str(_get_ci(row, "TABLE_NAME")))
            if key in partitions:
                continue
            info = _build_mysql_partition_info(
                _get_ci(row, "PARTITION_METHOD"),
                _get_ci(row, "PARTITION_EXPRESSION"),
            )
            if info is not None:
                partitions[key] = info

        cols_by_table = self._group_mysql_columns(col_rows, pk_cols=pk_cols)
        return [
            CrawledTableSnapshot(
                schema_name=(s := str(_get_ci(row, "TABLE_SCHEMA"))),
                table_name=(t := str(_get_ci(row, "TABLE_NAME"))),
                table_comment=_clean_comment(_get_ci(row, "TABLE_COMMENT")),
                columns_json=cols_by_table.get((s, t), []),
                partition_info=partitions.get((s, t)),
            )
            for row in table_rows
        ]

    async def _crawl_doris(
        self,
        adapter: Any,
        schemas: list[str],
    ) -> list[CrawledTableSnapshot]:
        placeholders = ", ".join(["%s"] * len(schemas))
        schema_params = tuple(schemas)

        table_rows = await adapter.execute(
            f"""
            SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_COMMENT, TABLE_TYPE
            FROM information_schema.tables
            WHERE TABLE_SCHEMA IN ({placeholders})
              AND TABLE_TYPE IN ('BASE TABLE', 'VIEW')
            ORDER BY TABLE_SCHEMA, TABLE_NAME
            """,
            schema_params,
        )

        validated_targets: list[tuple[str, str, str | None, str]] = []
        for row in table_rows:
            schema_name = _validate_identifier(str(_get_ci(row, "TABLE_SCHEMA")), kind="schema")
            table_name = _validate_identifier(str(_get_ci(row, "TABLE_NAME")), kind="table")
            table_comment = _clean_comment(_get_ci(row, "TABLE_COMMENT"))
            table_type = str(_get_ci(row, "TABLE_TYPE") or "BASE TABLE").upper()
            validated_targets.append((schema_name, table_name, table_comment, table_type))

        col_rows = await adapter.execute(
            f"""
            SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_COMMENT
            FROM information_schema.columns
            WHERE TABLE_SCHEMA IN ({placeholders})
            ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
            """,
            schema_params,
        )
        cols_by_table = self._group_mysql_columns(col_rows, use_column_key=True)

        semaphore = asyncio.Semaphore(self._max_doris_concurrency)

        async def _fetch_partitions(
            schema_name: str, table_name: str, table_type: str
        ) -> tuple[tuple[str, str], dict[str, Any] | None]:
            if table_type == "VIEW":
                return (schema_name, table_name), None
            async with semaphore:
                part_rows = await adapter.execute(
                    f"SHOW PARTITIONS FROM {schema_name}.{table_name}"
                )
            return (schema_name, table_name), _build_doris_partition_info(part_rows)

        part_results = await asyncio.gather(
            *[
                _fetch_partitions(schema_name, table_name, table_type)
                for schema_name, table_name, _, table_type in validated_targets
            ]
        )
        partitions_by_table = dict(part_results)

        return [
            CrawledTableSnapshot(
                schema_name=schema_name,
                table_name=table_name,
                table_comment=table_comment,
                columns_json=cols_by_table.get((schema_name, table_name), []),
                partition_info=partitions_by_table.get((schema_name, table_name)),
            )
            for schema_name, table_name, table_comment, _ in validated_targets
        ]

    @staticmethod
    def _group_mysql_columns(
        col_rows: Sequence[Mapping[str, Any]],
        *,
        pk_cols: Mapping[tuple[str, str], set[str]] | None = None,
        use_column_key: bool = False,
    ) -> dict[tuple[str, str], list[CrawledColumnSpec]]:
        grouped: dict[tuple[str, str], list[CrawledColumnSpec]] = {}
        for row in col_rows:
            key = (str(_get_ci(row, "TABLE_SCHEMA")), str(_get_ci(row, "TABLE_NAME")))
            col_name = str(_get_ci(row, "COLUMN_NAME"))
            if use_column_key:
                is_pk = str(_get_ci(row, "COLUMN_KEY") or "").strip().upper() == "PRI"
            else:
                is_pk = col_name in (pk_cols.get(key, set()) if pk_cols else set())

            col_type = _get_ci(row, "COLUMN_TYPE") or _get_ci(row, "DATA_TYPE") or ""
            grouped.setdefault(key, []).append(
                CrawledColumnSpec(
                    name=col_name,
                    type=str(col_type),
                    nullable=_is_nullable_flag(_get_ci(row, "IS_NULLABLE")),
                    comment=_clean_comment(_get_ci(row, "COLUMN_COMMENT")),
                    is_pk=is_pk,
                )
            )
        return grouped

    async def _upsert_snapshots(
        self,
        datasource_name: str,
        snapshots: Sequence[CrawledTableSnapshot],
    ) -> UUID:
        upsert_sql = """
        INSERT INTO schema_snapshots (
            id, datasource_id, schema_name, table_name, table_comment, columns_json, partition_info, crawled_at
        )
        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, now())
        ON CONFLICT (datasource_id, schema_name, table_name)
        DO UPDATE SET
            table_comment = EXCLUDED.table_comment,
            columns_json = EXCLUDED.columns_json,
            partition_info = EXCLUDED.partition_info,
            crawled_at = now()
        """
        async with (
            self._meta_db.pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id FROM datasources WHERE name = %s",
                (datasource_name,),
            )
            row = await cur.fetchone()
            if row is None:
                raise DatasourceNotFoundError(
                    f"Unknown datasource: {datasource_name!r}"
                )
            ds_id = row[0] if isinstance(row[0], UUID) else UUID(str(row[0]))

            for snap in snapshots:
                columns_payload = json.dumps(
                    [col.model_dump(mode="json") for col in snap.columns_json],
                    ensure_ascii=False,
                )
                partition_payload = (
                    json.dumps(snap.partition_info, ensure_ascii=False)
                    if snap.partition_info is not None
                    else None
                )
                await cur.execute(
                    upsert_sql,
                    (
                        uuid.uuid4(),
                        ds_id,
                        snap.schema_name,
                        snap.table_name,
                        snap.table_comment,
                        columns_payload,
                        partition_payload,
                    ),
                )
        return ds_id


__all__ = [
    "CrawledColumnSpec",
    "CrawledTableSnapshot",
    "SchemaCrawler",
    "StoredTableSnapshot",
]
