from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Self
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from semantic_layer.auth.context import CallerContext
from semantic_layer.storage.admin_audit import AdminAuditStore
from semantic_layer.storage.user_management import UserManagementStore
from semantic_layer.storage.users import UserRecord


class _Cursor:
    def __init__(self, db: _Db) -> None:
        self.db = db
        self.row: tuple[Any, ...] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        if "SELECT id, username, password_hash" in query and "FOR UPDATE" in query:
            self.row = self.db.row if params and params[0] == self.db.row[0] else None
            return
        if "UPDATE users SET password_hash = %s" in query:
            assert params is not None
            password_hash, must_change, user_id = params
            assert user_id == self.db.row[0]
            updated = list(self.db.row)
            updated[2] = password_hash
            updated[8] = datetime.now(UTC)
            updated[9] = must_change
            updated[10] += 1
            updated[11] += 1
            self.db.row = tuple(updated)
            self.row = self.db.row
            return
        raise AssertionError(query)

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self.row


class _Connection:
    def __init__(self, db: _Db) -> None:
        self.db = db

    def cursor(self) -> _Cursor:
        return _Cursor(self.db)

    @asynccontextmanager
    async def transaction(self):
        yield self


class _Pool:
    def __init__(self, db: _Db) -> None:
        self.db = db

    @asynccontextmanager
    async def connection(self):
        yield _Connection(self.db)


class _Db:
    def __init__(self, user: UserRecord) -> None:
        self.row = (
            user.id, user.username, user.password_hash, user.tenant_id,
            list(user.roles), list(user.org_scopes), user.is_active,
            user.created_at, user.updated_at, user.must_change_password,
            user.auth_version, user.version, user.last_login_at,
        )
        self.pool = _Pool(self)


@pytest.mark.asyncio
async def test_self_password_change_is_audited_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    user = UserRecord(
        id=uuid4(), username="alice", password_hash="old-hash", tenant_id="tenant-a",
        roles=("analyst",), is_active=True, must_change_password=True,
        auth_version=1, version=3, created_at=now, updated_at=now,
    )
    db = _Db(user)
    ensure_partition = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr("semantic_layer.storage.user_management.ensure_current_admin_audit_partition", ensure_partition)
    monkeypatch.setattr(AdminAuditStore, "record_in_transaction", audit)
    store = UserManagementStore(db)  # type: ignore[arg-type]
    caller = CallerContext(
        tenant_id="tenant-a", user_id="alice", trace_id="tr-password-change"
    )

    updated = await store.change_password(
        user.id,
        password="a new private phrase 2026",
        expected_version=3,
        actor=caller,
    )

    assert updated.version == 4
    assert updated.auth_version == 2
    assert updated.must_change_password is False
    ensure_partition.assert_awaited_once_with(db)
    audit.assert_awaited_once()
    audit_kwargs = audit.await_args.kwargs
    assert audit_kwargs["action"] == "user.password_change"
    assert audit_kwargs["before_state"]["version"] == 3
    assert audit_kwargs["after_state"]["version"] == 4
    assert "password_hash" not in audit_kwargs["after_state"]
