from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from semantic_layer.auth.crypto import CredentialCipher
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.storage.db import MetadataDB

_SELECT_COLUMNS = (
    "id, name, tenant_id, dialect, host, port, database_name, username, "
    "encrypted_secret, secret_kid, ssl_mode, pool_config, max_limit_rows, "
    "query_timeout_sec, created_at, updated_at"
)


def compute_config_hash(
    *,
    dialect: DialectName,
    host: str,
    port: int,
    database_name: str,
    username: str,
    encrypted_secret: bytes,
    secret_kid: str,
    ssl_mode: str,
    pool_config: dict[str, Any],
    query_timeout_sec: int,
) -> str:
    """Compute a deterministic config version digest without exposing credentials."""
    secret_digest = hashlib.sha256(encrypted_secret).hexdigest()
    payload = json.dumps(
        {
            "dialect": dialect,
            "host": host,
            "port": port,
            "database_name": database_name,
            "username": username,
            "secret_digest": secret_digest,
            "secret_kid": secret_kid,
            "ssl_mode": ssl_mode,
            "pool_config": pool_config,
            "query_timeout_sec": query_timeout_sec,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class DatasourcePublic(BaseModel):
    """Public datasource summary with credentials strictly omitted."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    name: str
    tenant_id: str | None = None
    dialect: DialectName
    host: str
    port: int
    database_name: str
    username: str
    secret_kid: str
    ssl_mode: str = "require"
    pool_config: dict[str, Any] = Field(default_factory=dict)
    max_limit_rows: int = 500
    query_timeout_sec: int = 30
    config_hash: str
    created_at: datetime
    updated_at: datetime

    @property
    def dsn_version(self) -> str:
        """Alias for config_hash used by pool cache keys."""
        return self.config_hash


class DatasourceRecord(BaseModel):
    """Internal datasource record holding encrypted credentials excluded from serialization."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    name: str
    tenant_id: str | None = None
    dialect: DialectName
    host: str
    port: int
    database_name: str
    username: str
    encrypted_secret: bytes = Field(exclude=True, repr=False)
    secret_kid: str
    ssl_mode: str = "require"
    pool_config: dict[str, Any] = Field(default_factory=dict)
    max_limit_rows: int = 500
    query_timeout_sec: int = 30
    config_hash: str
    created_at: datetime
    updated_at: datetime

    @property
    def dsn_version(self) -> str:
        """Alias for config_hash used by pool cache keys."""
        return self.config_hash

    def to_public(self) -> DatasourcePublic:
        """Return a redacted public projection safe for API responses."""
        return DatasourcePublic(
            id=self.id,
            name=self.name,
            tenant_id=self.tenant_id,
            dialect=self.dialect,
            host=self.host,
            port=self.port,
            database_name=self.database_name,
            username=self.username,
            secret_kid=self.secret_kid,
            ssl_mode=self.ssl_mode,
            pool_config=dict(self.pool_config),
            max_limit_rows=self.max_limit_rows,
            query_timeout_sec=self.query_timeout_sec,
            config_hash=self.config_hash,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class DatasourceCreateInput(BaseModel):
    """Input payload for creating an encrypted warehouse datasource."""

    name: str = Field(min_length=1)
    dialect: DialectName
    host: str = Field(min_length=1)
    port: int = Field(gt=0, le=65535)
    database_name: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: SecretStr
    tenant_id: str | None = None
    ssl_mode: str = "require"
    pool_config: dict[str, Any] = Field(default_factory=dict)
    max_limit_rows: int = Field(default=500, ge=1, le=5000)
    query_timeout_sec: int = Field(default=30, ge=1, le=86400)


class DatasourceUpdateInput(BaseModel):
    """Partial update payload for modifying a datasource."""

    name: str | None = Field(default=None, min_length=1)
    dialect: DialectName | None = None
    host: str | None = Field(default=None, min_length=1)
    port: int | None = Field(default=None, gt=0, le=65535)
    database_name: str | None = Field(default=None, min_length=1)
    username: str | None = Field(default=None, min_length=1)
    password: SecretStr | None = None
    tenant_id: str | None = None
    ssl_mode: str | None = None
    pool_config: dict[str, Any] | None = None
    max_limit_rows: int | None = Field(default=None, ge=1, le=5000)
    query_timeout_sec: int | None = Field(default=None, ge=1, le=86400)


def _row_to_record(row: tuple[Any, ...]) -> DatasourceRecord:
    (
        raw_id,
        name,
        tenant_id,
        dialect,
        host,
        port,
        database_name,
        username,
        raw_secret,
        secret_kid,
        ssl_mode,
        raw_pool_config,
        max_limit_rows,
        query_timeout_sec,
        created_at,
        updated_at,
    ) = row
    ds_id = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
    encrypted_secret = bytes(raw_secret)
    if isinstance(raw_pool_config, str):
        pool_config: dict[str, Any] = json.loads(raw_pool_config)
    else:
        pool_config = dict(raw_pool_config or {})

    config_hash = compute_config_hash(
        dialect=dialect,
        host=host,
        port=int(port),
        database_name=database_name,
        username=username,
        encrypted_secret=encrypted_secret,
        secret_kid=secret_kid,
        ssl_mode=ssl_mode,
        pool_config=pool_config,
        query_timeout_sec=int(query_timeout_sec),
    )
    return DatasourceRecord(
        id=ds_id,
        name=name,
        tenant_id=tenant_id,
        dialect=dialect,
        host=host,
        port=int(port),
        database_name=database_name,
        username=username,
        encrypted_secret=encrypted_secret,
        secret_kid=secret_kid,
        ssl_mode=ssl_mode,
        pool_config=pool_config,
        max_limit_rows=int(max_limit_rows),
        query_timeout_sec=int(query_timeout_sec),
        config_hash=config_hash,
        created_at=created_at,
        updated_at=updated_at,
    )


class PostgresDatasourceStore:
    """PostgreSQL store for datasources with AES-256-GCM envelope encryption."""

    def __init__(self, meta_db: MetadataDB, cipher: CredentialCipher) -> None:
        self._db = meta_db
        self._cipher = cipher

    async def create(
        self,
        data: DatasourceCreateInput,
        *,
        tenant_id: str | None = None,
    ) -> DatasourceRecord:
        """Persist a new datasource, encrypting its password with AAD=str(id)."""
        ds_id = uuid.uuid4()
        effective_tenant_id = tenant_id if tenant_id is not None else data.tenant_id
        encrypted_secret, secret_kid = self._cipher.encrypt(
            data.password.get_secret_value(),
            str(ds_id),
        )
        pool_config_json = json.dumps(data.pool_config, separators=(",", ":"))

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO datasources (
                    id, name, tenant_id, dialect, host, port, database_name, username,
                    encrypted_secret, secret_kid, ssl_mode, pool_config,
                    max_limit_rows, query_timeout_sec
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                RETURNING {_SELECT_COLUMNS}
                """,
                (
                    ds_id,
                    data.name,
                    effective_tenant_id,
                    data.dialect,
                    data.host,
                    data.port,
                    data.database_name,
                    data.username,
                    encrypted_secret,
                    secret_kid,
                    data.ssl_mode,
                    pool_config_json,
                    data.max_limit_rows,
                    data.query_timeout_sec,
                ),
            )
            row = await cur.fetchone()
        assert row is not None
        return _row_to_record(row)

    async def get_by_id(self, datasource_id: UUID | str) -> DatasourceRecord | None:
        """Fetch a datasource record by UUID."""
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM datasources WHERE id = %s",
                (ds_id,),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def get_by_name(self, name: str) -> DatasourceRecord | None:
        """Fetch a datasource record by unique name."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM datasources WHERE name = %s",
                (name,),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def list(
        self,
        tenant_id: str | None = None,
        *,
        include_global: bool = False,
    ) -> list[DatasourceRecord]:
        """List datasources, optionally scoped to a tenant (strictly unless include_global=True)."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            if tenant_id is None:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM datasources ORDER BY name ASC"
                )
            elif include_global:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM datasources "
                    "WHERE tenant_id = %s OR tenant_id IS NULL ORDER BY name ASC",
                    (tenant_id,),
                )
            else:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM datasources "
                    "WHERE tenant_id = %s ORDER BY name ASC",
                    (tenant_id,),
                )
            rows = await cur.fetchall()
        return [_row_to_record(row) for row in rows]

    async def update(
        self,
        datasource_id: UUID | str,
        patch: DatasourceUpdateInput,
    ) -> DatasourceRecord | None:
        """Apply partial updates to an existing datasource and re-encrypt if password changed."""
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        fields_set = patch.model_fields_set
        assignments: list[str] = []
        params: list[Any] = []

        direct_fields = (
            "name",
            "dialect",
            "host",
            "port",
            "database_name",
            "username",
            "tenant_id",
            "ssl_mode",
            "max_limit_rows",
            "query_timeout_sec",
        )
        for field_name in direct_fields:
            if field_name in fields_set:
                value = getattr(patch, field_name)
                if value is None and field_name != "tenant_id":
                    continue
                assignments.append(f"{field_name} = %s")
                params.append(value)

        if "pool_config" in fields_set and patch.pool_config is not None:
            assignments.append("pool_config = %s::jsonb")
            params.append(json.dumps(patch.pool_config, separators=(",", ":")))

        if "password" in fields_set and patch.password is not None:
            encrypted_secret, secret_kid = self._cipher.encrypt(
                patch.password.get_secret_value(),
                str(ds_id),
            )
            assignments.append("encrypted_secret = %s")
            params.append(encrypted_secret)
            assignments.append("secret_kid = %s")
            params.append(secret_kid)

        if not assignments:
            return await self.get_by_id(ds_id)

        assignments.append("updated_at = now()")
        params.append(ds_id)

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"UPDATE datasources SET {', '.join(assignments)} "
                f"WHERE id = %s RETURNING {_SELECT_COLUMNS}",
                tuple(params),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def delete(self, datasource_id: UUID | str) -> bool:
        """Delete a datasource by ID, returning True if a row was removed."""
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM datasources WHERE id = %s RETURNING id",
                (ds_id,),
            )
            row = await cur.fetchone()
        return row is not None

    def decrypt_password(self, record: DatasourceRecord) -> str:
        """Decrypt the stored password for a datasource using its ID as AAD."""
        raw = self._cipher.decrypt(
            record.encrypted_secret,
            record.secret_kid,
            str(record.id),
        )
        return raw.decode("utf-8")

    async def rotate_keys(self) -> int:
        """Re-encrypt all rows whose secret_kid differs from cipher.active_kid."""
        active_kid = self._cipher.active_kid
        rotated = 0

        async with self._db.pool.connection() as conn, conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM datasources "
                    "WHERE secret_kid <> %s FOR UPDATE",
                    (active_kid,),
                )
                rows = await cur.fetchall()

            for row in rows:
                record = _row_to_record(row)
                plaintext = self.decrypt_password(record)
                new_secret, new_kid = self._cipher.encrypt(plaintext, str(record.id))
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE datasources "
                        "SET encrypted_secret = %s, secret_kid = %s, updated_at = now() "
                        "WHERE id = %s",
                        (new_secret, new_kid, record.id),
                    )
                rotated += 1

        return rotated
