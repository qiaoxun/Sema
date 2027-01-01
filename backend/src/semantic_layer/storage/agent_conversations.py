"""Owner-private, server-persisted conversations for the built-in agent.

Every statement is scoped to (tenant_id, user_id): a conversation is visible only to the user
whose questions produced it, so answers computed under that user's RLS/CLS never reach anyone else.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError

from semantic_layer.agent.models import (
    AgentConversationDetail,
    AgentConversationPage,
    AgentConversationPublic,
    AgentRunStatus,
    AgentTurnPublic,
    AgentTurnToolCall,
    LLMUsage,
    NewConversationTurn,
)
from semantic_layer.config import DEFAULT_AGENT_CONVERSATION_MAX_PER_USER
from semantic_layer.retrieval.models import AgentToolErrorPayload
from semantic_layer.storage.db import MetadataDB

TITLE_MAX_CHARS = 60

_CONVERSATION_COLUMNS = "id, tenant_id, user_id, title, created_at, updated_at"
_TURN_COLUMNS = (
    "id, conversation_id, seq, question, dry_run, domain, run_id, trace_id, status, "
    "answer, governance_status, query_ids, tool_calls, usage, error, duration_ms, created_at"
)

# Count and latest status come from the turns without loading any turn payload.
_LIST_SQL = """
SELECT c.id, c.tenant_id, c.user_id, c.title, c.created_at, c.updated_at,
       COUNT(t.id)::int AS turn_count,
       (
           SELECT t2.status FROM agent_conversation_turns t2
           WHERE t2.conversation_id = c.id ORDER BY t2.seq DESC LIMIT 1
       ) AS last_status
FROM agent_conversations c
LEFT JOIN agent_conversation_turns t ON t.conversation_id = c.id
WHERE c.tenant_id = %s AND c.user_id = %s
GROUP BY c.id
ORDER BY c.updated_at DESC, c.id DESC
LIMIT %s OFFSET %s
"""

# Keeps the caller's N most recent conversations; turns of pruned rows cascade away.
_PRUNE_SQL = """
DELETE FROM agent_conversations
WHERE tenant_id = %s AND user_id = %s
  AND id NOT IN (
      SELECT id FROM agent_conversations
      WHERE tenant_id = %s AND user_id = %s
      ORDER BY updated_at DESC, id DESC
      LIMIT %s
  )
"""


def derive_title(question: str) -> str:
    """First line of the question, cut to TITLE_MAX_CHARS with an ellipsis when shortened."""
    first_line = question.strip().splitlines()[0] if question.strip() else "New conversation"
    if len(first_line) <= TITLE_MAX_CHARS:
        return first_line
    return f"{first_line[: TITLE_MAX_CHARS - 1]}…"


def _as_uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _as_json(value: Any) -> Any:
    if isinstance(value, (str, bytes)):
        return json.loads(value)
    return value


def _stored_tool_calls(raw: Any, *, include_results: bool) -> list[AgentTurnToolCall]:
    """Decode stored tool calls, skipping entries that no longer match the schema."""
    calls: list[AgentTurnToolCall] = []
    for entry in _as_json(raw) or []:
        if not isinstance(entry, dict):
            continue
        try:
            calls.append(
                AgentTurnToolCall.model_validate(
                    {**entry, "result": entry.get("result") if include_results else None}
                )
            )
        except ValidationError:
            continue
    return calls


def _row_to_public(
    row: tuple[Any, ...],
    *,
    turn_count: int,
    last_status: AgentRunStatus | None,
) -> AgentConversationPublic:
    conversation_id, _tenant_id, _user_id, title, created_at, updated_at = row
    return AgentConversationPublic(
        id=_as_uuid(conversation_id),
        title=str(title),
        created_at=created_at,
        updated_at=updated_at,
        turn_count=turn_count,
        last_status=last_status,
    )


def _row_to_turn(row: tuple[Any, ...], *, include_results: bool) -> AgentTurnPublic:
    (
        turn_id,
        _conversation_id,
        seq,
        question,
        dry_run,
        domain,
        run_id,
        trace_id,
        status,
        answer,
        governance_status,
        query_ids,
        tool_calls,
        usage,
        error,
        duration_ms,
        created_at,
    ) = row
    error_payload: AgentToolErrorPayload | None = None
    if error:
        try:
            error_payload = AgentToolErrorPayload.model_validate(_as_json(error))
        except ValidationError:
            error_payload = None
    return AgentTurnPublic(
        id=_as_uuid(turn_id),
        seq=int(seq),
        question=str(question),
        dry_run=bool(dry_run),
        domain=str(domain) if domain is not None else None,
        run_id=str(run_id),
        trace_id=str(trace_id),
        status=status,
        answer=str(answer) if answer is not None else None,
        governance_status=governance_status,
        query_ids=[str(item) for item in _as_json(query_ids) or []],
        tool_calls=_stored_tool_calls(tool_calls, include_results=include_results),
        usage=LLMUsage.model_validate(_as_json(usage) or {}),
        error=error_payload,
        duration_ms=int(duration_ms),
        created_at=created_at,
    )


class AgentConversationStore:
    """PostgreSQL store for caller-private agent conversations and their turns."""

    def __init__(self, meta_db: MetadataDB) -> None:
        self._db = meta_db

    async def create(
        self,
        *,
        tenant_id: str,
        user_id: str,
        title: str | None = None,
        max_per_user: int = DEFAULT_AGENT_CONVERSATION_MAX_PER_USER,
    ) -> AgentConversationPublic:
        """Create a conversation and prune the caller's oldest ones beyond max_per_user."""
        clean_title = (title or "").strip()
        cap = max(1, int(max_per_user))
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    INSERT INTO agent_conversations (id, tenant_id, user_id, title)
                    VALUES (%s, %s, %s, %s)
                    RETURNING {_CONVERSATION_COLUMNS}
                    """,
                    (uuid4(), tenant_id, user_id, clean_title),
                )
                row = await cur.fetchone()
                await cur.execute(_PRUNE_SQL, (tenant_id, user_id, tenant_id, user_id, cap))
        return _row_to_public(row, turn_count=0, last_status=None)

    async def list_conversations(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> AgentConversationPage:
        """List the caller's conversations, newest first, as summaries only."""
        safe_limit = max(1, min(int(limit), 100))
        safe_offset = max(0, int(offset))
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM agent_conversations WHERE tenant_id = %s AND user_id = %s",
                (tenant_id, user_id),
            )
            total = int((await cur.fetchone())[0])
            await cur.execute(_LIST_SQL, (tenant_id, user_id, safe_limit, safe_offset))
            rows = await cur.fetchall()
        return AgentConversationPage(
            items=[
                _row_to_public(row[:6], turn_count=row[6], last_status=row[7])
                for row in rows
            ],
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )

    async def get_conversation(
        self,
        *,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
    ) -> AgentConversationDetail | None:
        """Load a conversation with its turns; None unless it belongs to this caller."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            row = await self._select_owned_conversation(cur, conversation_id, tenant_id, user_id)
            if row is None:
                return None
            await cur.execute(
                f"SELECT {_TURN_COLUMNS} FROM agent_conversation_turns "
                "WHERE conversation_id = %s ORDER BY seq ASC",
                (conversation_id,),
            )
            turn_rows = await cur.fetchall()
        turns = [_row_to_turn(turn_row, include_results=True) for turn_row in turn_rows]
        public = _row_to_public(
            row, turn_count=len(turns), last_status=turns[-1].status if turns else None
        )
        return AgentConversationDetail(**public.model_dump(), turns=turns)

    async def delete_conversation(
        self,
        *,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
    ) -> bool:
        """Delete a conversation (turns cascade); False unless it belongs to this caller."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM agent_conversations WHERE id = %s AND tenant_id = %s AND user_id = %s",
                (conversation_id, tenant_id, user_id),
            )
            deleted = cur.rowcount
        return bool(deleted)

    async def load_context(
        self,
        *,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
        max_turns: int,
    ) -> list[AgentTurnPublic] | None:
        """Return up to max_turns most recent turns in chronological order, results stripped.

        None means the conversation does not exist for this caller (an empty list is a
        conversation with no turns yet).
        """
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            row = await self._select_owned_conversation(cur, conversation_id, tenant_id, user_id)
            if row is None:
                return None
            await cur.execute(
                f"SELECT {_TURN_COLUMNS} FROM agent_conversation_turns "
                "WHERE conversation_id = %s ORDER BY seq DESC LIMIT %s",
                (conversation_id, max(1, int(max_turns))),
            )
            turn_rows = await cur.fetchall()
        return [
            _row_to_turn(turn_row, include_results=False) for turn_row in reversed(turn_rows)
        ]

    async def append_turn(
        self,
        *,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
        turn: NewConversationTurn,
    ) -> int | None:
        """Append a turn as the next seq under the conversation row lock.

        Also fills an empty title from the first question and bumps updated_at. None means the
        conversation no longer exists for this caller (deleted or pruned while the run was going).
        """
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                owned = await self._select_owned_conversation(
                    cur, conversation_id, tenant_id, user_id, for_update=True
                )
                if owned is None:
                    return None
                await cur.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM agent_conversation_turns "
                    "WHERE conversation_id = %s",
                    (conversation_id,),
                )
                next_seq = int((await cur.fetchone())[0]) + 1
                await cur.execute(
                    """
                    INSERT INTO agent_conversation_turns (
                        id, conversation_id, seq, question, dry_run, domain, run_id, trace_id,
                        status, answer, governance_status, query_ids, tool_calls, usage, error,
                        duration_ms
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                        %s
                    )
                    RETURNING seq
                    """,
                    (
                        uuid4(),
                        conversation_id,
                        next_seq,
                        turn.question,
                        turn.dry_run,
                        turn.domain,
                        turn.run_id,
                        turn.trace_id,
                        turn.status,
                        turn.answer,
                        turn.governance_status,
                        _json(turn.query_ids),
                        _json([call.model_dump(mode="json") for call in turn.tool_calls]),
                        _json(turn.usage.model_dump(mode="json")),
                        _json(turn.error.model_dump(mode="json")) if turn.error is not None else None,
                        turn.duration_ms,
                    ),
                )
                (saved_seq,) = await cur.fetchone()
                await cur.execute(
                    "UPDATE agent_conversations "
                    "SET title = CASE WHEN title = '' THEN %s ELSE title END, updated_at = now() "
                    "WHERE id = %s",
                    (derive_title(turn.question), conversation_id),
                )
        return int(saved_seq)

    @staticmethod
    async def _select_owned_conversation(
        cur: Any,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
        *,
        for_update: bool = False,
    ) -> tuple[Any, ...] | None:
        await cur.execute(
            f"SELECT {_CONVERSATION_COLUMNS} FROM agent_conversations "
            f"WHERE id = %s AND tenant_id = %s AND user_id = %s{' FOR UPDATE' if for_update else ''}",
            (conversation_id, tenant_id, user_id),
        )
        return await cur.fetchone()


def _json(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


__all__ = [
    "TITLE_MAX_CHARS",
    "AgentConversationStore",
    "derive_title",
]
