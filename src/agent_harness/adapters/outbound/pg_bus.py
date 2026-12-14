"""``RealtimeBusPort`` fallback on PostgreSQL (spec §5.4, §10.2, §12.2 chaos test).

* Control signals: ``NOTIFY "ctrl:{session_id}"`` / ``LISTEN`` on a dedicated connection.
* SSE buffer: ``turn_events`` rows; ``event_seq`` (BIGSERIAL) is the monotonic
  ``event_id``. Appends take a per-session transaction advisory lock so commit order
  equals ``event_seq`` order within a session (replay can never skip a row).
  Each append also ``NOTIFY "stream:{session_id}"`` to wake live replayers, with a
  polling fallback in case a notification is missed.

Every statement runs inside a tenant transaction (``SET LOCAL app.current_user_id``)
and also filters on ``user_id`` explicitly; foreign sessions surface as not found.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from agent_harness.adapters.outbound._common import dumps, require_uuid, tenant_transaction
from agent_harness.adapters.outbound._events import (
    control_channel,
    decode_signal,
    encode_signal,
    stream_key,
    verify_session,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import SessionNotFoundError, ValidationError
from agent_harness.domain.events import ControlSignal, StreamEvent, StreamEventType

__all__ = ["PostgresBusAdapter", "parse_event_seq"]

MAX_NOTIFY_BYTES = 7_900  # PostgreSQL NOTIFY payload limit is 8000 bytes


def parse_event_seq(event_id: str | None) -> int:
    if event_id is None or event_id == "":
        return 0
    text = str(event_id).strip()
    if not text.isdigit() or len(text) > 19:
        raise ValidationError(f"invalid Last-Event-ID: {event_id!r}")
    return int(text)


def _payload(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    return dict(value or {})


class PostgresBusAdapter:
    """``RealtimeBusPort`` over an asyncpg pool (used when Redis is unavailable)."""

    def __init__(
        self,
        pool: Any,
        *,
        poll_interval_seconds: float = 1.0,
        replay_batch: int = 500,
    ) -> None:
        self._pool = pool
        self._poll = poll_interval_seconds
        self._batch = replay_batch

    async def _check_session(self, conn: Any, auth: AuthContext, session_id: str) -> str:
        sid = require_uuid(session_id, SessionNotFoundError)
        found = await conn.fetchval(
            "SELECT 1 FROM sessions WHERE id = $1 AND user_id = $2", sid, auth.user_id
        )
        if not found:
            raise SessionNotFoundError(session_id)
        return sid

    async def _authorize(self, auth: AuthContext, session_id: str) -> str:
        await verify_session(auth, session_id, None)
        async with tenant_transaction(self._pool, auth) as conn:
            return await self._check_session(conn, auth, session_id)

    # -- control -------------------------------------------------------------------------

    async def publish_control(self, auth: AuthContext, signal: ControlSignal) -> None:
        await verify_session(auth, signal.session_id, None)
        payload = encode_signal(signal)
        if len(payload.encode("utf-8")) > MAX_NOTIFY_BYTES:
            raise ValidationError("control signal payload too large for NOTIFY")
        async with tenant_transaction(self._pool, auth) as conn:
            sid = await self._check_session(conn, auth, signal.session_id)
            # Delivered on COMMIT; only subscribers that passed the ownership check listen.
            await conn.execute("SELECT pg_notify($1, $2)", control_channel(sid), payload)

    async def subscribe_control(
        self, auth: AuthContext, session_id: str
    ) -> AsyncIterator[ControlSignal]:
        sid = await self._authorize(auth, session_id)
        queue: asyncio.Queue[str] = asyncio.Queue()

        def _on_notify(_conn: Any, _pid: int, _channel: str, payload: str) -> None:
            queue.put_nowait(payload)

        async with self._pool.acquire() as conn:
            await conn.add_listener(control_channel(sid), _on_notify)
            try:
                while True:
                    raw = await queue.get()
                    try:
                        signal = decode_signal(raw)
                    except (ValueError, KeyError, TypeError):
                        continue
                    if signal.session_id == sid:
                        yield signal
            finally:
                await conn.remove_listener(control_channel(sid), _on_notify)

    # -- stream buffer -------------------------------------------------------------------

    async def append_stream_event(self, auth: AuthContext, event: StreamEvent) -> str:
        await verify_session(auth, event.session_id, None)
        turn_id = require_uuid(event.turn_id, ValidationError)
        payload = dict(event.payload)
        if event.request_id is not None:
            payload.setdefault("_request_id", event.request_id)
        async with tenant_transaction(self._pool, auth) as conn:
            sid = await self._check_session(conn, auth, event.session_id)
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", sid)
            seq = await conn.fetchval(
                "INSERT INTO turn_events (session_id, user_id, turn_id, event_type, payload) "
                "VALUES ($1, $2, $3, $4, $5::jsonb) RETURNING event_seq",
                sid,
                auth.user_id,
                turn_id,
                event.event_type.value,
                dumps(payload),
            )
            await conn.execute("SELECT pg_notify($1, $2)", stream_key(sid), str(seq))
        return str(seq)

    async def _fetch_after(self, auth: AuthContext, sid: str, cursor: int) -> list[Mapping]:
        async with tenant_transaction(self._pool, auth) as conn:
            return await conn.fetch(
                "SELECT event_seq, session_id, turn_id, event_type, payload, created_at "
                "FROM turn_events WHERE session_id = $1 AND user_id = $2 AND event_seq > $3 "
                "ORDER BY event_seq ASC LIMIT $4",
                sid,
                auth.user_id,
                cursor,
                self._batch,
            )

    async def replay_and_stream(
        self, auth: AuthContext, session_id: str, last_event_id: str | None
    ) -> AsyncIterator[StreamEvent]:
        cursor = parse_event_seq(last_event_id)
        sid = await self._authorize(auth, session_id)
        wake = asyncio.Event()

        def _on_notify(*_args: Any) -> None:
            wake.set()

        async with self._pool.acquire() as listen_conn:
            await listen_conn.add_listener(stream_key(sid), _on_notify)
            try:
                while True:
                    wake.clear()
                    rows = await self._fetch_after(auth, sid, cursor)
                    for row in rows:
                        cursor = int(row["event_seq"])
                        payload = _payload(row["payload"])
                        request_id = payload.pop("_request_id", None)
                        yield StreamEvent(
                            event_type=StreamEventType(row["event_type"]),
                            session_id=str(row["session_id"]),
                            turn_id=str(row["turn_id"]),
                            payload=payload,
                            event_id=str(cursor),
                            request_id=request_id,
                            created_at=row.get("created_at"),
                        )
                    if len(rows) >= self._batch:
                        continue  # more history to replay
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), timeout=self._poll)
            finally:
                await listen_conn.remove_listener(stream_key(sid), _on_notify)
