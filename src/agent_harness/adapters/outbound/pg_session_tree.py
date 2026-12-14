"""Session tree / checkpoint / pending-queue persistence adapters.

* ``PostgresSessionTreeAdapter`` — production adapter over an ``asyncpg`` pool.
  Every operation runs inside a transaction that first scopes the connection to
  the caller via ``set_config('app.current_user_id', $1, true)`` (the
  bind-parameter-safe form of ``SET LOCAL app.current_user_id = ...``) so the RLS
  policies in ``migrations/001_initial_schema.sql`` apply; every statement *also*
  filters on ``user_id`` explicitly (defence in depth).
* ``InMemorySessionStoreAdapter`` — dependency-free twin with identical semantics
  for unit tests and CI.

Both implement ``SessionStorePort`` and ``PendingQueuePort``. Cross-tenant access
always surfaces as a ``NotFoundError`` subclass so existence is never leaked.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import itertools
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import asyncpg

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import is_uuid, new_id, utcnow
from agent_harness.domain.errors import (
    CheckpointNotFoundError,
    ConcurrencyConflictError,
    NodeNotFoundError,
    PendingInputNotFoundError,
    SessionNotFoundError,
    ValidationError,
)
from agent_harness.domain.pending_queue import (
    InjectionMode,
    PendingInput,
    PendingStatus,
    ensure_editable,
    ensure_transition,
    validate_content,
)
from agent_harness.domain.session import (
    Session,
    SessionBranch,
    SessionNode,
    TurnCheckpoint,
    TurnStatus,
    build_path,
    derive_branches,
    resolve_child_branch,
    validate_checkpoint_transition,
)

__all__ = ["InMemorySessionStoreAdapter", "PostgresSessionTreeAdapter", "SET_LOCAL_TENANT_SQL"]

# Equivalent to `SET LOCAL app.current_user_id = '<user>'` (is_local = true → reverts at
# COMMIT/ROLLBACK, so pooled connections never leak a tenant), but parameterised.
SET_LOCAL_TENANT_SQL = "SELECT set_config('app.current_user_id', $1, true)"

MAX_PAGE_SIZE = 200
MAX_TITLE_CHARS = 512
_EPOCH = datetime.min.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- shared validation


def _require_auth(auth: AuthContext) -> AuthContext:
    if not isinstance(auth, AuthContext):
        raise ValidationError("a verified AuthContext is required")
    return auth


def _check_page(limit: int, offset: int = 0) -> None:
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValidationError(f"limit must be within 1..{MAX_PAGE_SIZE}")
    if offset < 0:
        raise ValidationError("offset must be >= 0")


def _check_title(title: str) -> str:
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_CHARS:
        raise ValidationError("invalid session title")
    return title


def _check_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValidationError("node payload must be a mapping")
    try:
        json.dumps(payload)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"node payload is not JSON-serialisable: {exc}") from exc
    return copy.deepcopy(dict(payload))


def _modes(modes: Sequence[InjectionMode] | None) -> list[InjectionMode]:
    return list(InjectionMode) if modes is None else [InjectionMode(m) for m in modes]


# =========================================================================== PostgreSQL


def _s(value: Any) -> str | None:
    return None if value is None else str(value)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str | bytes) else value


_SESSION_COLS = (
    "id, user_id, title, active_leaf_id, status, active_turn_id, revision, created_at, updated_at"
)
_NODE_COLS = (
    "id, session_id, user_id, parent_id, branch_id, node_type, payload, first_kept_id, "
    "token_count, created_at"
)
_CKPT_COLS = "turn_id, session_id, user_id, phase, iteration, state_snapshot, updated_at"
_PENDING_COLS = (
    "id, session_id, user_id, content, attachment_ids, injection_mode, status, "
    "consumed_by_turn_id, created_at, updated_at"
)


def _row_session(r: Mapping[str, Any]) -> Session:
    return Session(
        id=str(r["id"]),
        user_id=r["user_id"],
        title=r["title"],
        active_leaf_id=_s(r["active_leaf_id"]),
        status=TurnStatus(r["status"]),
        active_turn_id=_s(r["active_turn_id"]),
        revision=int(r["revision"]),
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def _row_node(r: Mapping[str, Any]) -> SessionNode:
    return SessionNode(
        id=str(r["id"]),
        session_id=str(r["session_id"]),
        user_id=r["user_id"],
        parent_id=_s(r["parent_id"]),
        branch_id=str(r["branch_id"]),
        node_type=r["node_type"],
        payload=_json(r["payload"]),
        first_kept_id=_s(r["first_kept_id"]),
        token_count=int(r["token_count"]),
        created_at=r["created_at"],
    )


def _row_ckpt(r: Mapping[str, Any]) -> TurnCheckpoint:
    return TurnCheckpoint.from_snapshot(
        turn_id=str(r["turn_id"]),
        session_id=str(r["session_id"]),
        user_id=r["user_id"],
        phase=r["phase"],
        iteration=int(r["iteration"]),
        snapshot=_json(r["state_snapshot"]),
        updated_at=r["updated_at"],
    )


def _row_pending(r: Mapping[str, Any]) -> PendingInput:
    return PendingInput(
        id=str(r["id"]),
        session_id=str(r["session_id"]),
        user_id=r["user_id"],
        content=r["content"],
        attachment_ids=tuple(_json(r["attachment_ids"])),
        injection_mode=InjectionMode(r["injection_mode"]),
        status=PendingStatus(r["status"]),
        consumed_by_turn_id=_s(r["consumed_by_turn_id"]),
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


class PostgresSessionTreeAdapter:
    """``SessionStorePort`` + ``PendingQueuePort`` over PostgreSQL with RLS."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    # -- transaction scoping -------------------------------------------------------------
    @asynccontextmanager
    async def _tenant_tx(self, auth: AuthContext) -> AsyncIterator[asyncpg.Connection]:
        _require_auth(auth)
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(SET_LOCAL_TENANT_SQL, auth.user_id)
            yield conn

    @staticmethod
    def _uuid(value: str | None, error: type[Exception]) -> str:
        # Malformed ids can never match a row; fail before reaching the database.
        if not is_uuid(value):
            raise error(str(value))
        return str(value)

    async def _fetch_session(
        self, conn: asyncpg.Connection, auth: AuthContext, session_id: str, *, lock: bool = False
    ) -> Session:
        sid = self._uuid(session_id, SessionNotFoundError)
        sql = f"SELECT {_SESSION_COLS} FROM sessions WHERE id = $1 AND user_id = $2"
        if lock:
            sql += " FOR UPDATE"
        row = await conn.fetchrow(sql, sid, auth.user_id)
        if row is None:
            raise SessionNotFoundError(session_id)
        return _row_session(row)

    async def _fetch_node(
        self, conn: asyncpg.Connection, auth: AuthContext, session_id: str, node_id: str
    ) -> SessionNode:
        nid = self._uuid(node_id, NodeNotFoundError)
        row = await conn.fetchrow(
            f"SELECT {_NODE_COLS} FROM session_nodes "
            "WHERE id = $1 AND session_id = $2 AND user_id = $3",
            nid,
            session_id,
            auth.user_id,
        )
        if row is None:
            raise NodeNotFoundError(node_id)
        return _row_node(row)

    # -- sessions ------------------------------------------------------------------------
    async def create_session(
        self, auth: AuthContext, *, title: str = "New Chat", session_id: str | None = None
    ) -> Session:
        sid = new_id() if session_id is None else self._uuid(session_id, ValidationError)
        _check_title(title)
        async with self._tenant_tx(auth) as conn:
            row = await conn.fetchrow(
                "INSERT INTO sessions (id, user_id, title) VALUES ($1, $2, $3) "
                f"ON CONFLICT (id) DO NOTHING RETURNING {_SESSION_COLS}",
                sid,
                auth.user_id,
                title,
            )
        if row is None:
            raise ConcurrencyConflictError(f"session id {sid} already exists")
        return _row_session(row)

    async def get_session(self, auth: AuthContext, session_id: str) -> Session:
        async with self._tenant_tx(auth) as conn:
            return await self._fetch_session(conn, auth, session_id)

    async def update_session_status(
        self,
        auth: AuthContext,
        session_id: str,
        status: TurnStatus,
        *,
        active_turn_id: str | None = None,
        expected_revision: int | None = None,
    ) -> Session:
        status = TurnStatus(status)
        turn = None if active_turn_id is None else self._uuid(active_turn_id, ValidationError)
        async with self._tenant_tx(auth) as conn:
            current = await self._fetch_session(conn, auth, session_id, lock=True)
            if expected_revision is not None and current.revision != expected_revision:
                raise ConcurrencyConflictError(
                    f"revision mismatch: expected {expected_revision}, found {current.revision}"
                )
            row = await conn.fetchrow(
                "UPDATE sessions SET status = $1, active_turn_id = $2, revision = revision + 1, "
                "updated_at = clock_timestamp() WHERE id = $3 AND user_id = $4 "
                f"RETURNING {_SESSION_COLS}",
                status.value,
                turn,
                current.id,
                auth.user_id,
            )
        return _row_session(row)

    async def list_sessions(
        self, auth: AuthContext, *, limit: int = 50, offset: int = 0
    ) -> list[Session]:
        _check_page(limit, offset)
        async with self._tenant_tx(auth) as conn:
            rows = await conn.fetch(
                f"SELECT {_SESSION_COLS} FROM sessions WHERE user_id = $1 "
                "ORDER BY updated_at DESC, id LIMIT $2 OFFSET $3",
                auth.user_id,
                limit,
                offset,
            )
        return [_row_session(r) for r in rows]

    async def search_sessions(
        self, auth: AuthContext, query: str, *, limit: int = 20
    ) -> list[Session]:
        _check_page(limit)
        if not isinstance(query, str) or not query.strip():
            raise ValidationError("search query must be non-empty")
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        async with self._tenant_tx(auth) as conn:
            rows = await conn.fetch(
                f"SELECT {_SESSION_COLS} FROM sessions s WHERE s.user_id = $1 AND ("
                "  s.title ILIKE $2 ESCAPE '\\' OR EXISTS ("
                "    SELECT 1 FROM session_nodes n WHERE n.session_id = s.id "
                "      AND n.user_id = $1 AND n.payload::text ILIKE $2 ESCAPE '\\'))"
                " ORDER BY s.updated_at DESC, s.id LIMIT $3",
                auth.user_id,
                pattern,
                limit,
            )
        return [_row_session(r) for r in rows]

    async def read_session(
        self, auth: AuthContext, session_id: str, *, max_nodes: int | None = None
    ) -> list[SessionNode]:
        path = await self.get_active_path(auth, session_id)
        if max_nodes is not None:
            if max_nodes < 1:
                raise ValidationError("max_nodes must be >= 1")
            path = path[-max_nodes:]
        return path

    # -- tree ----------------------------------------------------------------------------
    async def append_node(self, auth: AuthContext, node: SessionNode) -> SessionNode:
        payload = _check_payload(node.payload)
        node_id = self._uuid(node.id, ValidationError)
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, node.session_id, lock=True)
            parent: SessionNode | None = None
            continued = False
            if node.parent_id is not None:
                parent = await self._fetch_node(conn, auth, session.id, node.parent_id)
                continued = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM session_nodes WHERE session_id = $1 "
                    "AND user_id = $2 AND parent_id = $3 AND branch_id = $4)",
                    session.id,
                    auth.user_id,
                    parent.id,
                    parent.branch_id,
                )
            if node.first_kept_id is not None:
                await self._fetch_node(conn, auth, session.id, node.first_kept_id)
            branch_id = resolve_child_branch(parent, bool(continued))
            row = await conn.fetchrow(
                "INSERT INTO session_nodes (id, session_id, user_id, parent_id, branch_id, "
                "node_type, payload, first_kept_id, token_count, created_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, clock_timestamp()) "
                f"ON CONFLICT (id) DO NOTHING RETURNING {_NODE_COLS}",
                node_id,
                session.id,
                auth.user_id,
                None if parent is None else parent.id,
                branch_id,
                node.node_type.value,
                json.dumps(payload),
                node.first_kept_id,
                node.token_count,
            )
            if row is None:
                raise ConcurrencyConflictError(f"node id {node_id} already exists")
            await conn.execute(
                "UPDATE sessions SET active_leaf_id = $1, revision = revision + 1, "
                "updated_at = clock_timestamp() WHERE id = $2 AND user_id = $3",
                node_id,
                session.id,
                auth.user_id,
            )
        return _row_node(row)

    async def get_node(self, auth: AuthContext, session_id: str, node_id: str) -> SessionNode:
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            return await self._fetch_node(conn, auth, session.id, node_id)

    async def get_active_path(
        self, auth: AuthContext, session_id: str, leaf_id: str | None = None
    ) -> list[SessionNode]:
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            leaf = leaf_id if leaf_id is not None else session.active_leaf_id
            if leaf is None:
                return []
            leaf = self._uuid(leaf, NodeNotFoundError)
            rows = await conn.fetch(
                f"WITH RECURSIVE path AS ("
                f"  SELECT {_NODE_COLS}, 0 AS depth FROM session_nodes "
                f"   WHERE id = $1 AND session_id = $2 AND user_id = $3 "
                f"  UNION ALL "
                f"  SELECT {', '.join('p.' + c.strip() for c in _NODE_COLS.split(','))}, "
                f"         path.depth + 1 "
                f"    FROM session_nodes p JOIN path ON p.id = path.parent_id "
                f"   WHERE p.session_id = $2 AND p.user_id = $3 AND path.depth < 100000"
                f") SELECT {_NODE_COLS} FROM path ORDER BY depth DESC",
                leaf,
                session.id,
                auth.user_id,
            )
        if not rows:
            raise NodeNotFoundError(leaf)
        return [_row_node(r) for r in rows]

    async def move_leaf(self, auth: AuthContext, session_id: str, target_node_id: str) -> Session:
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id, lock=True)
            target = await self._fetch_node(conn, auth, session.id, target_node_id)
            row = await conn.fetchrow(
                "UPDATE sessions SET active_leaf_id = $1, revision = revision + 1, "
                "updated_at = clock_timestamp() WHERE id = $2 AND user_id = $3 "
                f"RETURNING {_SESSION_COLS}",
                target.id,
                session.id,
                auth.user_id,
            )
        return _row_session(row)

    async def list_branches(self, auth: AuthContext, session_id: str) -> list[SessionBranch]:
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            rows = await conn.fetch(
                f"SELECT {_NODE_COLS} FROM session_nodes WHERE session_id = $1 AND user_id = $2 "
                "ORDER BY created_at ASC, id",
                session.id,
                auth.user_id,
            )
        return derive_branches([_row_node(r) for r in rows], session.active_leaf_id)

    # -- checkpoints ---------------------------------------------------------------------
    async def save_checkpoint(self, auth: AuthContext, ckpt: TurnCheckpoint) -> TurnCheckpoint:
        turn_id = self._uuid(ckpt.turn_id, ValidationError)
        snapshot = json.dumps(ckpt.state_snapshot())
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, ckpt.session_id)
            prev_row = await conn.fetchrow(
                f"SELECT {_CKPT_COLS} FROM turn_checkpoints WHERE turn_id = $1 AND user_id = $2 "
                "FOR UPDATE",
                turn_id,
                auth.user_id,
            )
            previous = None if prev_row is None else _row_ckpt(prev_row)
            validate_checkpoint_transition(previous, ckpt)
            if previous is None:
                row = await conn.fetchrow(
                    "INSERT INTO turn_checkpoints (turn_id, session_id, user_id, phase, iteration, "
                    "state_snapshot, updated_at) VALUES ($1, $2, $3, $4, $5, $6::jsonb, "
                    f"clock_timestamp()) ON CONFLICT (turn_id) DO NOTHING RETURNING {_CKPT_COLS}",
                    turn_id,
                    session.id,
                    auth.user_id,
                    ckpt.phase.value,
                    ckpt.iteration,
                    snapshot,
                )
                if row is None:
                    raise ConcurrencyConflictError(f"turn id {turn_id} already in use")
            else:
                row = await conn.fetchrow(
                    "UPDATE turn_checkpoints SET phase = $1, iteration = $2, "
                    "state_snapshot = $3::jsonb, updated_at = clock_timestamp() "
                    f"WHERE turn_id = $4 AND user_id = $5 RETURNING {_CKPT_COLS}",
                    ckpt.phase.value,
                    ckpt.iteration,
                    snapshot,
                    turn_id,
                    auth.user_id,
                )
        return _row_ckpt(row)

    async def get_checkpoint(self, auth: AuthContext, turn_id: str) -> TurnCheckpoint:
        tid = self._uuid(turn_id, CheckpointNotFoundError)
        async with self._tenant_tx(auth) as conn:
            row = await conn.fetchrow(
                f"SELECT {_CKPT_COLS} FROM turn_checkpoints WHERE turn_id = $1 AND user_id = $2",
                tid,
                auth.user_id,
            )
        if row is None:
            raise CheckpointNotFoundError(turn_id)
        return _row_ckpt(row)

    async def get_latest_checkpoint(
        self, auth: AuthContext, session_id: str
    ) -> TurnCheckpoint | None:
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            row = await conn.fetchrow(
                f"SELECT {_CKPT_COLS} FROM turn_checkpoints WHERE session_id = $1 AND user_id = $2 "
                "ORDER BY updated_at DESC LIMIT 1",
                session.id,
                auth.user_id,
            )
        return None if row is None else _row_ckpt(row)

    # -- pending queue -------------------------------------------------------------------
    async def enqueue(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        injection_mode: InjectionMode = InjectionMode.NEXT_ITER,
        attachment_ids: Sequence[str] = (),
    ) -> PendingInput:
        validate_content(content)
        mode = InjectionMode(injection_mode)
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            row = await conn.fetchrow(
                "INSERT INTO pending_inputs (id, session_id, user_id, content, attachment_ids, "
                "injection_mode, status, created_at, updated_at) VALUES ($1, $2, $3, $4, "
                "$5::jsonb, $6, 'queued', clock_timestamp(), clock_timestamp()) "
                f"RETURNING {_PENDING_COLS}",
                new_id(),
                session.id,
                auth.user_id,
                content,
                json.dumps(list(attachment_ids)),
                mode.value,
            )
        return _row_pending(row)

    async def _fetch_pending(
        self,
        conn: asyncpg.Connection,
        auth: AuthContext,
        session_id: str,
        pending_id: str,
        *,
        lock: bool = False,
    ) -> PendingInput:
        session = await self._fetch_session(conn, auth, session_id)
        pid = self._uuid(pending_id, PendingInputNotFoundError)
        sql = (
            f"SELECT {_PENDING_COLS} FROM pending_inputs "
            "WHERE id = $1 AND session_id = $2 AND user_id = $3"
        )
        if lock:
            sql += " FOR UPDATE"
        row = await conn.fetchrow(sql, pid, session.id, auth.user_id)
        if row is None:
            raise PendingInputNotFoundError(pending_id)
        return _row_pending(row)

    async def get_pending(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput:
        async with self._tenant_tx(auth) as conn:
            return await self._fetch_pending(conn, auth, session_id, pending_id)

    async def list_pending(
        self, auth: AuthContext, session_id: str, *, status: PendingStatus | None = None
    ) -> list[PendingInput]:
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            rows = await conn.fetch(
                f"SELECT {_PENDING_COLS} FROM pending_inputs WHERE session_id = $1 "
                "AND user_id = $2 AND ($3::text IS NULL OR status = $3) "
                "ORDER BY created_at ASC, id",
                session.id,
                auth.user_id,
                None if status is None else PendingStatus(status).value,
            )
        return [_row_pending(r) for r in rows]

    async def update_pending(
        self,
        auth: AuthContext,
        session_id: str,
        pending_id: str,
        *,
        content: str | None = None,
        injection_mode: InjectionMode | None = None,
    ) -> PendingInput:
        if content is None and injection_mode is None:
            raise ValidationError("nothing to update")
        if content is not None:
            validate_content(content)
        async with self._tenant_tx(auth) as conn:
            current = await self._fetch_pending(conn, auth, session_id, pending_id, lock=True)
            ensure_editable(current.status)
            row = await conn.fetchrow(
                "UPDATE pending_inputs SET content = $1, injection_mode = $2, "
                "updated_at = clock_timestamp() WHERE id = $3 AND user_id = $4 "
                "AND status = 'queued' "
                f"RETURNING {_PENDING_COLS}",
                current.content if content is None else content,
                (
                    current.injection_mode
                    if injection_mode is None
                    else InjectionMode(injection_mode)
                ).value,
                current.id,
                auth.user_id,
            )
        return _row_pending(row)

    async def cancel_pending(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput:
        async with self._tenant_tx(auth) as conn:
            current = await self._fetch_pending(conn, auth, session_id, pending_id, lock=True)
            ensure_transition(current.status, PendingStatus.CANCELLED)
            row = await conn.fetchrow(
                "UPDATE pending_inputs SET status = 'cancelled', updated_at = clock_timestamp() "
                f"WHERE id = $1 AND user_id = $2 AND status = 'queued' RETURNING {_PENDING_COLS}",
                current.id,
                auth.user_id,
            )
        return _row_pending(row)

    async def consume_pending(
        self,
        auth: AuthContext,
        session_id: str,
        *,
        turn_id: str,
        modes: Sequence[InjectionMode] | None = None,
    ) -> list[PendingInput]:
        tid = self._uuid(turn_id, ValidationError)
        mode_values = [m.value for m in _modes(modes)]
        async with self._tenant_tx(auth) as conn:
            session = await self._fetch_session(conn, auth, session_id)
            rows = await conn.fetch(
                "UPDATE pending_inputs SET status = 'consumed', consumed_by_turn_id = $3, "
                "updated_at = clock_timestamp() WHERE id IN ("
                "  SELECT id FROM pending_inputs WHERE session_id = $1 AND user_id = $2 "
                "   AND status = 'queued' AND injection_mode = ANY($4::text[]) "
                "   ORDER BY created_at ASC, id FOR UPDATE SKIP LOCKED"
                f") RETURNING {_PENDING_COLS}",
                session.id,
                auth.user_id,
                tid,
                mode_values,
            )
        items = [_row_pending(r) for r in rows]
        items.sort(key=lambda p: (p.created_at or _EPOCH, p.id))
        return items


# =========================================================================== In-memory


class InMemorySessionStoreAdapter:
    """Fast, deterministic twin of ``PostgresSessionTreeAdapter`` for tests/CI.

    Every lookup re-checks ``row.user_id == auth.user_id`` (emulating RLS) and all
    stored / returned payloads are deep-copied so callers cannot mutate state.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._seq = itertools.count(1)
        self._sessions: dict[str, Session] = {}
        self._session_touch: dict[str, int] = {}
        self._nodes: dict[str, SessionNode] = {}
        self._nodes_by_session: dict[str, list[str]] = {}
        self._checkpoints: dict[str, TurnCheckpoint] = {}
        self._checkpoint_touch: dict[str, int] = {}
        self._pending: dict[str, PendingInput] = {}
        self._pending_order: dict[str, int] = {}

    # -- helpers -------------------------------------------------------------------------
    @staticmethod
    def _copy_node(node: SessionNode) -> SessionNode:
        return dataclasses.replace(node, payload=copy.deepcopy(dict(node.payload)))

    def _owned_session(self, auth: AuthContext, session_id: str) -> Session:
        _require_auth(auth)
        session = self._sessions.get(session_id)
        if session is None or session.user_id != auth.user_id:
            raise SessionNotFoundError(session_id)
        return session

    def _owned_node(self, auth: AuthContext, session_id: str, node_id: str | None) -> SessionNode:
        node = self._nodes.get(node_id) if node_id is not None else None
        if node is None or node.user_id != auth.user_id or node.session_id != session_id:
            raise NodeNotFoundError(str(node_id))
        return node

    def _owned_pending(self, auth: AuthContext, session_id: str, pending_id: str) -> PendingInput:
        self._owned_session(auth, session_id)
        item = self._pending.get(pending_id)
        if item is None or item.user_id != auth.user_id or item.session_id != session_id:
            raise PendingInputNotFoundError(pending_id)
        return item

    def _touch(self, session: Session, **changes: Any) -> Session:
        updated = dataclasses.replace(
            session, revision=session.revision + 1, updated_at=utcnow(), **changes
        )
        self._sessions[session.id] = updated
        self._session_touch[session.id] = next(self._seq)
        return updated

    def _session_nodes(self, session_id: str) -> list[SessionNode]:
        return [self._nodes[nid] for nid in self._nodes_by_session.get(session_id, [])]

    # -- sessions ------------------------------------------------------------------------
    async def create_session(
        self, auth: AuthContext, *, title: str = "New Chat", session_id: str | None = None
    ) -> Session:
        _require_auth(auth)
        _check_title(title)
        if session_id is not None and not is_uuid(session_id):
            raise ValidationError("session_id must be a UUID")
        sid = session_id or new_id()
        async with self._lock:
            if sid in self._sessions:
                raise ConcurrencyConflictError(f"session id {sid} already exists")
            now = utcnow()
            session = Session(
                id=sid, user_id=auth.user_id, title=title, created_at=now, updated_at=now
            )
            self._sessions[sid] = session
            self._session_touch[sid] = next(self._seq)
            self._nodes_by_session[sid] = []
            return session

    async def get_session(self, auth: AuthContext, session_id: str) -> Session:
        return self._owned_session(auth, session_id)

    async def update_session_status(
        self,
        auth: AuthContext,
        session_id: str,
        status: TurnStatus,
        *,
        active_turn_id: str | None = None,
        expected_revision: int | None = None,
    ) -> Session:
        status = TurnStatus(status)
        async with self._lock:
            session = self._owned_session(auth, session_id)
            if expected_revision is not None and session.revision != expected_revision:
                raise ConcurrencyConflictError(
                    f"revision mismatch: expected {expected_revision}, found {session.revision}"
                )
            return self._touch(session, status=status, active_turn_id=active_turn_id)

    async def list_sessions(
        self, auth: AuthContext, *, limit: int = 50, offset: int = 0
    ) -> list[Session]:
        _require_auth(auth)
        _check_page(limit, offset)
        mine = [s for s in self._sessions.values() if s.user_id == auth.user_id]
        mine.sort(key=lambda s: self._session_touch[s.id], reverse=True)
        return mine[offset : offset + limit]

    async def search_sessions(
        self, auth: AuthContext, query: str, *, limit: int = 20
    ) -> list[Session]:
        _require_auth(auth)
        _check_page(limit)
        if not isinstance(query, str) or not query.strip():
            raise ValidationError("search query must be non-empty")
        needle = query.casefold()
        hits: list[Session] = []
        for session in await self.list_sessions(auth, limit=MAX_PAGE_SIZE):
            if needle in session.title.casefold() or any(
                needle in json.dumps(n.payload, ensure_ascii=False).casefold()
                for n in self._session_nodes(session.id)
                if n.user_id == auth.user_id
            ):
                hits.append(session)
            if len(hits) >= limit:
                break
        return hits

    async def read_session(
        self, auth: AuthContext, session_id: str, *, max_nodes: int | None = None
    ) -> list[SessionNode]:
        path = await self.get_active_path(auth, session_id)
        if max_nodes is not None:
            if max_nodes < 1:
                raise ValidationError("max_nodes must be >= 1")
            path = path[-max_nodes:]
        return path

    # -- tree ----------------------------------------------------------------------------
    async def append_node(self, auth: AuthContext, node: SessionNode) -> SessionNode:
        payload = _check_payload(node.payload)
        async with self._lock:
            session = self._owned_session(auth, node.session_id)
            if node.id in self._nodes:
                raise ConcurrencyConflictError(f"node id {node.id} already exists")
            parent = None
            continued = False
            if node.parent_id is not None:
                parent = self._owned_node(auth, session.id, node.parent_id)
                continued = any(
                    n.parent_id == parent.id and n.branch_id == parent.branch_id
                    for n in self._session_nodes(session.id)
                )
            if node.first_kept_id is not None:
                self._owned_node(auth, session.id, node.first_kept_id)
            stored = dataclasses.replace(
                node,
                user_id=auth.user_id,  # server-assigned: never trust caller-provided identity
                branch_id=resolve_child_branch(parent, continued),
                payload=payload,
                created_at=utcnow(),
            )
            self._nodes[stored.id] = stored
            self._nodes_by_session[session.id].append(stored.id)
            self._touch(session, active_leaf_id=stored.id)
            return self._copy_node(stored)

    async def get_node(self, auth: AuthContext, session_id: str, node_id: str) -> SessionNode:
        self._owned_session(auth, session_id)
        return self._copy_node(self._owned_node(auth, session_id, node_id))

    async def get_active_path(
        self, auth: AuthContext, session_id: str, leaf_id: str | None = None
    ) -> list[SessionNode]:
        session = self._owned_session(auth, session_id)
        leaf = leaf_id if leaf_id is not None else session.active_leaf_id
        if leaf is None:
            return []
        self._owned_node(auth, session.id, leaf)
        scoped = {n.id: n for n in self._session_nodes(session.id) if n.user_id == auth.user_id}
        return [self._copy_node(n) for n in build_path(scoped, leaf)]

    async def move_leaf(self, auth: AuthContext, session_id: str, target_node_id: str) -> Session:
        async with self._lock:
            session = self._owned_session(auth, session_id)
            target = self._owned_node(auth, session.id, target_node_id)
            return self._touch(session, active_leaf_id=target.id)

    async def list_branches(self, auth: AuthContext, session_id: str) -> list[SessionBranch]:
        session = self._owned_session(auth, session_id)
        return derive_branches(self._session_nodes(session.id), session.active_leaf_id)

    # -- checkpoints ---------------------------------------------------------------------
    async def save_checkpoint(self, auth: AuthContext, ckpt: TurnCheckpoint) -> TurnCheckpoint:
        async with self._lock:
            session = self._owned_session(auth, ckpt.session_id)
            existing = self._checkpoints.get(ckpt.turn_id)
            if existing is not None and existing.user_id != auth.user_id:
                # Same failure mode as the PG unique-key collision: no data disclosed.
                raise ConcurrencyConflictError(f"turn id {ckpt.turn_id} already in use")
            validate_checkpoint_transition(existing, ckpt)
            stored = TurnCheckpoint.from_snapshot(
                turn_id=ckpt.turn_id,
                session_id=session.id,
                user_id=auth.user_id,
                phase=ckpt.phase,
                iteration=ckpt.iteration,
                snapshot=copy.deepcopy(ckpt.state_snapshot()),
                updated_at=utcnow(),
            )
            self._checkpoints[ckpt.turn_id] = stored
            self._checkpoint_touch[ckpt.turn_id] = next(self._seq)
            return stored

    async def get_checkpoint(self, auth: AuthContext, turn_id: str) -> TurnCheckpoint:
        _require_auth(auth)
        ckpt = self._checkpoints.get(turn_id)
        if ckpt is None or ckpt.user_id != auth.user_id:
            raise CheckpointNotFoundError(turn_id)
        return ckpt

    async def get_latest_checkpoint(
        self, auth: AuthContext, session_id: str
    ) -> TurnCheckpoint | None:
        session = self._owned_session(auth, session_id)
        mine = [
            c
            for c in self._checkpoints.values()
            if c.session_id == session.id and c.user_id == auth.user_id
        ]
        if not mine:
            return None
        return max(mine, key=lambda c: self._checkpoint_touch[c.turn_id])

    # -- pending queue -------------------------------------------------------------------
    async def enqueue(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        injection_mode: InjectionMode = InjectionMode.NEXT_ITER,
        attachment_ids: Sequence[str] = (),
    ) -> PendingInput:
        async with self._lock:
            session = self._owned_session(auth, session_id)
            now = utcnow()
            item = PendingInput(
                session_id=session.id,
                user_id=auth.user_id,
                content=content,
                attachment_ids=tuple(attachment_ids),
                injection_mode=InjectionMode(injection_mode),
                created_at=now,
                updated_at=now,
            )
            self._pending[item.id] = item
            self._pending_order[item.id] = next(self._seq)
            return item

    async def get_pending(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput:
        return self._owned_pending(auth, session_id, pending_id)

    async def list_pending(
        self, auth: AuthContext, session_id: str, *, status: PendingStatus | None = None
    ) -> list[PendingInput]:
        session = self._owned_session(auth, session_id)
        wanted = None if status is None else PendingStatus(status)
        items = [
            p
            for p in self._pending.values()
            if p.session_id == session.id
            and p.user_id == auth.user_id
            and (wanted is None or p.status is wanted)
        ]
        items.sort(key=lambda p: self._pending_order[p.id])
        return items

    async def update_pending(
        self,
        auth: AuthContext,
        session_id: str,
        pending_id: str,
        *,
        content: str | None = None,
        injection_mode: InjectionMode | None = None,
    ) -> PendingInput:
        if content is None and injection_mode is None:
            raise ValidationError("nothing to update")
        async with self._lock:
            current = self._owned_pending(auth, session_id, pending_id)
            ensure_editable(current.status)
            updated = dataclasses.replace(
                current,
                content=current.content if content is None else content,
                injection_mode=(
                    current.injection_mode
                    if injection_mode is None
                    else InjectionMode(injection_mode)
                ),
                updated_at=utcnow(),
            )
            self._pending[current.id] = updated
            return updated

    async def cancel_pending(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput:
        async with self._lock:
            current = self._owned_pending(auth, session_id, pending_id)
            ensure_transition(current.status, PendingStatus.CANCELLED)
            updated = dataclasses.replace(
                current, status=PendingStatus.CANCELLED, updated_at=utcnow()
            )
            self._pending[current.id] = updated
            return updated

    async def consume_pending(
        self,
        auth: AuthContext,
        session_id: str,
        *,
        turn_id: str,
        modes: Sequence[InjectionMode] | None = None,
    ) -> list[PendingInput]:
        if not turn_id:
            raise ValidationError("turn_id is required")
        allowed = set(_modes(modes))
        async with self._lock:
            queued = [
                p
                for p in await self.list_pending(auth, session_id, status=PendingStatus.QUEUED)
                if p.injection_mode in allowed
            ]
            consumed: list[PendingInput] = []
            for item in queued:
                ensure_transition(item.status, PendingStatus.CONSUMED)
                updated = dataclasses.replace(
                    item,
                    status=PendingStatus.CONSUMED,
                    consumed_by_turn_id=turn_id,
                    updated_at=utcnow(),
                )
                self._pending[item.id] = updated
                consumed.append(updated)
            return consumed
