from __future__ import annotations

import json
from typing import Any

from semantic_layer.retrieval.enum_lookup import EnumSampleStore
from semantic_layer.storage.db import MetadataDB

_SAMPLE_KEYS = ("enum_values", "sample_values", "samples", "values", "enum_keys")


class PostgresEnumSampleStore(EnumSampleStore):
    """Tier-1 enum sample store backed by published entity semantic_assets.metadata_json."""

    def __init__(self, meta_db: MetadataDB) -> None:
        self._db = meta_db

    async def get_samples(
        self,
        *,
        domain: str,
        entity: str,
        dimension: str,
    ) -> list[str]:
        """Return cached enum values for the active published domain entity dimension."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT sa.metadata_json
                FROM semantic_assets sa
                JOIN domains d ON d.id = sa.domain_id
                WHERE d.name = %s
                  AND d.published_version_id IS NOT NULL
                  AND sa.version_id = d.published_version_id
                  AND sa.asset_type = 'entity'
                  AND sa.asset_name = %s
                LIMIT 1
                """,
                (domain, entity),
            )
            row = await cur.fetchone()

        if row is None or row[0] is None:
            return []

        raw_meta = row[0]
        metadata: dict[str, Any] = (
            json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta)
        )
        dimensions = metadata.get("dimensions")
        if not isinstance(dimensions, list):
            return []

        for dim_entry in dimensions:
            if not isinstance(dim_entry, dict) or dim_entry.get("name") != dimension:
                continue
            for key in _SAMPLE_KEYS:
                raw_values = dim_entry.get(key)
                if isinstance(raw_values, list) and raw_values:
                    return list(
                        dict.fromkeys(
                            str(val).strip()
                            for val in raw_values
                            if val is not None and str(val).strip()
                        )
                    )
            return []

        return []


__all__ = ["PostgresEnumSampleStore"]
