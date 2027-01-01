"""Real-PostgreSQL coverage for AgentConversationStore (needs SL_TEST_POSTGRES_URL).

The conversation tables are self-contained, so the test applies only migration 011 instead of
the full schema; everything else goes through the store exactly as production does.
"""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest

from semantic_layer.agent.models import AgentTurnToolCall, NewConversationTurn
from semantic_layer.storage.agent_conversations import AgentConversationStore
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.migrations import discover_migrations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_CONVERSATION_MIGRATION = "011_agent_conversations"


@pytest.fixture
async def store() -> AgentConversationStore:
    """One fresh pool per test against the explicitly configured Postgres (skipped when unset)."""
    dsn = os.environ.get("SL_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("SL_TEST_POSTGRES_URL is not configured; integration service unavailable")
    meta_db = MetadataDB(dsn)
    await meta_db.open()
    try:
        migration = next(item for item in discover_migrations() if item.version == _CONVERSATION_MIGRATION)
        async with meta_db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(migration.sql)
        yield AgentConversationStore(meta_db)
    finally:
        await meta_db.close()


@pytest.fixture
def tenant_id() -> str:
    return f"it-{uuid4().hex[:12]}"


async def _cleanup(store: AgentConversationStore, tenant_id: str) -> None:
    async with store._db.pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("DELETE FROM agent_conversations WHERE tenant_id = %s", (tenant_id,))


def _turn(question: str, *, query_id: str = "qry_1") -> NewConversationTurn:
    return NewConversationTurn(
        question=question,
        run_id=f"run_{uuid4().hex[:8]}",
        trace_id="tr_it",
        status="completed",
        answer=f"answer to {question}",
        governance_status="verified",
        query_ids=[query_id],
        tool_calls=[
            AgentTurnToolCall(
                turn=1,
                tool="execute_semantic_query",
                status="success",
                query_id=query_id,
                arguments={"metrics": ["gmv"]},
                result={"rows": [{"gmv": 42}], "lineage_summary": {"compiled_sql": "SELECT SUM(amount)"}},
            )
        ],
        duration_ms=5,
    )


async def test_conversation_lifecycle_is_private_to_its_owner(
    store: AgentConversationStore, tenant_id: str
) -> None:
    try:
        created = await store.create(tenant_id=tenant_id, user_id="alice")
        assert created.title == "" and created.turn_count == 0

        # Another user cannot see, extend, or delete it: every path answers "not found".
        conversation_id: UUID = created.id
        assert (
            await store.get_conversation(conversation_id=conversation_id, tenant_id=tenant_id, user_id="bob")
            is None
        )
        assert (
            await store.load_context(
                conversation_id=conversation_id, tenant_id=tenant_id, user_id="bob", max_turns=6
            )
            is None
        )
        assert (
            await store.append_turn(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                user_id="bob",
                turn=_turn("sneaky"),
            )
            is None
        )
        assert (
            await store.delete_conversation(conversation_id=conversation_id, tenant_id=tenant_id, user_id="bob")
            is False
        )

        # The owner builds up the thread; the first question becomes the title.
        assert (
            await store.append_turn(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                user_id="alice",
                turn=_turn("GMV this year?"),
            )
            == 1
        )
        assert (
            await store.append_turn(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                user_id="alice",
                turn=_turn("Now by region?", query_id="qry_2"),
            )
            == 2
        )

        page = await store.list_conversations(tenant_id=tenant_id, user_id="alice")
        assert page.total == 1
        assert page.items[0].title == "GMV this year?"
        assert page.items[0].turn_count == 2
        assert page.items[0].last_status == "completed"
        assert (await store.list_conversations(tenant_id=tenant_id, user_id="bob")).items == []

        detail = await store.get_conversation(
            conversation_id=conversation_id, tenant_id=tenant_id, user_id="alice"
        )
        assert detail is not None
        assert [turn.seq for turn in detail.turns] == [1, 2]
        assert detail.turns[1].tool_calls[0].result == {
            "rows": [{"gmv": 42}],
            "lineage_summary": {"compiled_sql": "SELECT SUM(amount)"},
        }

        # Context keeps the latest N turns in order and never carries results.
        context = await store.load_context(
            conversation_id=conversation_id, tenant_id=tenant_id, user_id="alice", max_turns=1
        )
        assert context is not None
        assert [turn.question for turn in context] == ["Now by region?"]
        assert context[0].tool_calls[0].result is None
        assert context[0].tool_calls[0].arguments == {"metrics": ["gmv"]}

        assert (
            await store.delete_conversation(
                conversation_id=conversation_id, tenant_id=tenant_id, user_id="alice"
            )
            is True
        )
        assert (
            await store.get_conversation(conversation_id=conversation_id, tenant_id=tenant_id, user_id="alice")
            is None
        )
    finally:
        await _cleanup(store, tenant_id)


async def test_create_prunes_the_oldest_conversations_beyond_the_cap(
    store: AgentConversationStore, tenant_id: str
) -> None:
    try:
        ids = [
            (await store.create(tenant_id=tenant_id, user_id="alice", max_per_user=3)).id
            for _ in range(5)
        ]
        await store.append_turn(
            conversation_id=ids[0], tenant_id=tenant_id, user_id="alice", turn=_turn("pruned with its turns")
        )

        page = await store.list_conversations(tenant_id=tenant_id, user_id="alice")
        assert page.total == 3
        assert [item.id for item in page.items] == list(reversed(ids[2:]))
        assert ids[0] not in {item.id for item in page.items}

        # Turns of a pruned conversation cascade away.
        async with store._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT COUNT(*) FROM agent_conversation_turns WHERE conversation_id = %s", (ids[0],))
            assert (await cur.fetchone())[0] == 0
    finally:
        await _cleanup(store, tenant_id)


async def test_concurrent_appends_get_distinct_sequences(
    store: AgentConversationStore, tenant_id: str
) -> None:
    import asyncio

    try:
        created = await store.create(tenant_id=tenant_id, user_id="alice")

        sequences = await asyncio.gather(
            *[
                store.append_turn(
                    conversation_id=created.id,
                    tenant_id=tenant_id,
                    user_id="alice",
                    turn=_turn(f"Q{i}"),
                )
                for i in range(4)
            ]
        )

        assert sorted(sequences) == [1, 2, 3, 4]
        detail = await store.get_conversation(conversation_id=created.id, tenant_id=tenant_id, user_id="alice")
        assert detail is not None
        assert sorted(turn.question for turn in detail.turns) == [f"Q{i}" for i in range(4)]
    finally:
        await _cleanup(store, tenant_id)
