"""``RealtimeBusPort`` over Redis (primary) and an in-memory twin (spec §5.3, §5.4, §10.2).

* Control signals (cancel / force-steer / HITL): Redis Pub/Sub channel ``ctrl:{session_id}``.
* SSE buffer: Redis Stream ``stream:{session_id}`` (``MAXLEN ~ 2000``, 24h TTL). Redis
  stream ids (``<ms>-<seq>``) are the monotonically increasing ``event_id`` used for
  ``Last-Event-ID`` replay; ``XREAD`` from the client's cursor replays the gap and then
  blocks for live events, so replay and live streaming are seamless.

Tenant isolation (defence line 5): every operation verifies the session belongs to
``auth.user_id`` through ``session_check`` (e.g. ``SessionStorePort.get_session``) and
additionally pins the stream to its first writer via ``stream:{session_id}:owner``.
Production wiring MUST pass ``session_check``; the owner pin is defence in depth.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from agent_harness.adapters.outbound._events import (
    SessionCheck,
    control_channel,
    decode_event,
    decode_signal,
    encode_event,
    encode_signal,
    stream_key,
    verify_session,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import utcnow
from agent_harness.domain.errors import SessionNotFoundError, ValidationError
from agent_harness.domain.events import ControlSignal, StreamEvent

__all__ = ["InMemoryRealtimeBusAdapter", "RedisBusAdapter", "parse_stream_id"]

logger = logging.getLogger(__name__)

DEFAULT_STREAM_MAXLEN = 2_000
DEFAULT_STREAM_TTL_SECONDS = 24 * 3600
_STREAM_ID_RE = re.compile(r"^(\d{1,20})-(\d{1,20})$")


def parse_stream_id(event_id: str | None) -> tuple[int, int]:
    """Validate a ``Last-Event-ID`` (``<ms>-<seq>``); ``None`` means "from the start"."""
    if event_id is None or event_id == "":
        return (0, 0)
    match = _STREAM_ID_RE.fullmatch(str(event_id).strip())
    if match is None:
        raise ValidationError(f"invalid Last-Event-ID: {event_id!r}")
    return int(match.group(1)), int(match.group(2))


def _s(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes | bytearray) else str(value)


def _field(fields: Any, name: str) -> Any:
    if name in fields:
        return fields[name]
    return fields.get(name.encode())


class RedisBusAdapter:
    """``RealtimeBusPort`` backed by ``redis.asyncio.Redis``."""

    def __init__(
        self,
        redis: Any,
        *,
        session_check: SessionCheck | None = None,
        stream_maxlen: int = DEFAULT_STREAM_MAXLEN,
        stream_ttl_seconds: int = DEFAULT_STREAM_TTL_SECONDS,
        block_ms: int = 1_000,
        read_batch: int = 500,
        pubsub_poll_seconds: float = 1.0,
    ) -> None:
        self._redis = redis
        self._session_check = session_check
        self._maxlen = stream_maxlen
        self._ttl = stream_ttl_seconds
        self._block_ms = block_ms
        self._batch = read_batch
        self._poll = pubsub_poll_seconds

    async def _authorize(self, auth: AuthContext, session_id: str) -> str:
        sid = await verify_session(auth, session_id, self._session_check)
        key = f"{stream_key(sid)}:owner"
        if await self._redis.set(key, auth.user_id, nx=True, ex=self._ttl):
            return sid
        owner = await self._redis.get(key)
        if owner is None and await self._redis.set(key, auth.user_id, nx=True, ex=self._ttl):
            return sid
        owner = await self._redis.get(key)
        if owner is None or _s(owner) != auth.user_id:
            raise SessionNotFoundError(sid)
        return sid

    async def publish_control(self, auth: AuthContext, signal: ControlSignal) -> None:
        sid = await self._authorize(auth, signal.session_id)
        await self._redis.publish(control_channel(sid), encode_signal(signal))

    async def subscribe_control(
        self, auth: AuthContext, session_id: str
    ) -> AsyncIterator[ControlSignal]:
        sid = await self._authorize(auth, session_id)
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(control_channel(sid))
        try:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=self._poll)
                if not msg or msg.get("type") not in ("message", b"message"):
                    continue
                try:
                    signal = decode_signal(_s(msg["data"]))
                except (ValueError, KeyError, TypeError):
                    logger.warning("dropping malformed control message on %s", sid)
                    continue
                if signal.session_id == sid:
                    yield signal
        finally:
            try:
                await pubsub.unsubscribe(control_channel(sid))
            finally:  # a dead connection makes unsubscribe raise: still release it
                await pubsub.aclose()

    async def append_stream_event(self, auth: AuthContext, event: StreamEvent) -> str:
        sid = await self._authorize(auth, event.session_id)
        if event.created_at is None:
            event = _with_created(event)
        key = stream_key(sid)
        event_id = await self._redis.xadd(
            key, {"data": encode_event(event)}, maxlen=self._maxlen, approximate=True
        )
        await self._redis.expire(key, self._ttl)
        return _s(event_id)

    async def replay_and_stream(
        self, auth: AuthContext, session_id: str, last_event_id: str | None
    ) -> AsyncIterator[StreamEvent]:
        ms, seq = parse_stream_id(last_event_id)
        sid = await self._authorize(auth, session_id)
        key = stream_key(sid)
        cursor = f"{ms}-{seq}"
        while True:
            response = await self._redis.xread(
                {key: cursor}, count=self._batch, block=self._block_ms
            )
            for _stream, entries in response or []:
                for raw_id, fields in entries:
                    cursor = _s(raw_id)
                    raw = _field(fields, "data")
                    if raw is None:
                        continue
                    event = decode_event(_s(raw), cursor)
                    if event.session_id == sid:
                        yield event


def _with_created(event: StreamEvent) -> StreamEvent:
    return StreamEvent(
        event_type=event.event_type,
        session_id=event.session_id,
        turn_id=event.turn_id,
        payload=event.payload,
        event_id=event.event_id,
        request_id=event.request_id,
        created_at=utcnow(),
    )


# =============================================================================================
# In-memory twin
# =============================================================================================


@dataclass(slots=True)
class _SessionLog:
    owner: str
    events: deque[tuple[tuple[int, int], str]] = field(default_factory=deque)
    next_seq: int = 1
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)
    subscribers: set[asyncio.Queue[ControlSignal]] = field(default_factory=set)


class InMemoryRealtimeBusAdapter:
    """Single-process ``RealtimeBusPort`` with the same semantics as :class:`RedisBusAdapter`.

    Event ids use the Redis format ``<seq>-0`` so ``Last-Event-ID`` values behave the same.
    """

    def __init__(
        self,
        *,
        session_check: SessionCheck | None = None,
        stream_maxlen: int = DEFAULT_STREAM_MAXLEN,
        subscriber_queue_size: int = 1_000,
    ) -> None:
        self._session_check = session_check
        self._maxlen = stream_maxlen
        self._queue_size = subscriber_queue_size
        self._logs: dict[str, _SessionLog] = {}

    async def _log(self, auth: AuthContext, session_id: str) -> _SessionLog:
        sid = await verify_session(auth, session_id, self._session_check)
        log = self._logs.get(sid)
        if log is None:
            log = self._logs.setdefault(sid, _SessionLog(owner=auth.user_id))
        if log.owner != auth.user_id:
            raise SessionNotFoundError(sid)
        return log

    async def publish_control(self, auth: AuthContext, signal: ControlSignal) -> None:
        log = await self._log(auth, signal.session_id)
        for queue in list(log.subscribers):
            try:
                queue.put_nowait(signal)
            except asyncio.QueueFull:
                logger.warning("control subscriber queue full for %s", signal.session_id)

    async def subscribe_control(
        self, auth: AuthContext, session_id: str
    ) -> AsyncIterator[ControlSignal]:
        log = await self._log(auth, session_id)
        queue: asyncio.Queue[ControlSignal] = asyncio.Queue(self._queue_size)
        log.subscribers.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            log.subscribers.discard(queue)

    def subscriber_count(self, session_id: str) -> int:
        log = self._logs.get(session_id)
        return len(log.subscribers) if log else 0

    async def append_stream_event(self, auth: AuthContext, event: StreamEvent) -> str:
        log = await self._log(auth, event.session_id)
        if event.created_at is None:
            event = _with_created(event)
        raw = encode_event(event)
        async with log.changed:
            seq = (log.next_seq, 0)
            log.next_seq += 1
            log.events.append((seq, raw))
            while len(log.events) > self._maxlen:
                log.events.popleft()
            log.changed.notify_all()
        return f"{seq[0]}-{seq[1]}"

    async def replay_and_stream(
        self, auth: AuthContext, session_id: str, last_event_id: str | None
    ) -> AsyncIterator[StreamEvent]:
        cursor = parse_stream_id(last_event_id)
        log = await self._log(auth, session_id)
        while True:
            async with log.changed:
                batch = [(eid, raw) for eid, raw in log.events if eid > cursor]
                if not batch:
                    await log.changed.wait()
                    continue
            for eid, raw in batch:
                cursor = eid
                yield decode_event(raw, f"{eid[0]}-{eid[1]}")
