"""Serialisation + ownership helpers shared by the RealtimeBusPort adapters."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any

from agent_harness.adapters.outbound._common import dumps, require_auth
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import SessionNotFoundError, ValidationError
from agent_harness.domain.events import (
    ControlSignal,
    ControlSignalType,
    StreamEvent,
    StreamEventType,
)

SessionCheck = Callable[[AuthContext, str], Awaitable[Any]]

MAX_EVENT_BYTES = 256 * 1024


def control_channel(session_id: str) -> str:
    return f"ctrl:{session_id}"


def stream_key(session_id: str) -> str:
    return f"stream:{session_id}"


def encode_event(event: StreamEvent) -> str:
    body = {
        "event_type": event.event_type.value,
        "session_id": event.session_id,
        "turn_id": event.turn_id,
        "payload": dict(event.payload),
        "request_id": event.request_id,
        "created_at": event.created_at.isoformat() if event.created_at else None,
    }
    raw = dumps(body)
    if len(raw.encode("utf-8")) > MAX_EVENT_BYTES:
        raise ValidationError("stream event payload too large")
    return raw


def decode_event(raw: str | bytes, event_id: str) -> StreamEvent:
    data = json.loads(raw)
    created = data.get("created_at")
    return StreamEvent(
        event_type=StreamEventType(data["event_type"]),
        session_id=data["session_id"],
        turn_id=data["turn_id"],
        payload=data.get("payload") or {},
        event_id=event_id,
        request_id=data.get("request_id"),
        created_at=datetime.fromisoformat(created) if created else None,
    )


def encode_signal(signal: ControlSignal) -> str:
    return dumps(
        {
            "signal_type": signal.signal_type.value,
            "session_id": signal.session_id,
            "turn_id": signal.turn_id,
            "pending_input_id": signal.pending_input_id,
            "payload": dict(signal.payload),
        }
    )


def decode_signal(raw: str | bytes | Mapping[str, Any]) -> ControlSignal:
    data = raw if isinstance(raw, Mapping) else json.loads(raw)
    return ControlSignal(
        signal_type=ControlSignalType(data["signal_type"]),
        session_id=data["session_id"],
        turn_id=data.get("turn_id"),
        pending_input_id=data.get("pending_input_id"),
        payload=data.get("payload") or {},
    )


def check_session_id(session_id: object) -> str:
    if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
        raise SessionNotFoundError(str(session_id))
    if any(ch in session_id for ch in " \t\r\n*?[]{}"):
        raise SessionNotFoundError(session_id)
    return session_id


async def verify_session(
    auth: AuthContext, session_id: str, session_check: SessionCheck | None
) -> str:
    """Common pre-flight: valid AuthContext, well-formed id, optional store-backed check."""
    require_auth(auth)
    sid = check_session_id(session_id)
    if session_check is not None:
        await session_check(auth, sid)  # raises SessionNotFoundError for foreign sessions
    return sid
