"""Per-turn EvidencePool shared by the TKMS, A2A router and Source Reference plugins.

Evidence is keyed by ``(user_id, session_id, turn_id)`` — taken from the verified
``AuthContext`` and the dispatcher context, never from tool arguments — so one tenant's
evidence can never be read while annotating another tenant's answer.

The pool is an in-process *cache*: every evidence item is also persisted in the
``tool_result`` node metadata (``metadata.evidences``), so a turn resumed on another pod
rebuilds its pool from the session tree (see :func:`evidences_from_path`).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.session import NodeType, SessionNode

__all__ = [
    "EVIDENCE_METADATA_KEY",
    "EvidencePool",
    "evidence_from_dict",
    "evidence_to_dict",
    "evidences_from_path",
]

EVIDENCE_METADATA_KEY = "evidences"
MAX_EXCERPT_CHARS = 2_000

_Key = tuple[str, str, str]


def evidence_to_dict(ev: EvidenceItem) -> dict[str, Any]:
    return {
        "source_type": ev.source_type.value,
        "source_title": ev.source_title,
        "source_locator": ev.source_locator,
        "excerpt": ev.excerpt,
        "turn_id": ev.turn_id,
        "tool_call_id": ev.tool_call_id,
    }


def evidence_from_dict(data: Mapping[str, Any]) -> EvidenceItem | None:
    """Tolerant decoder; returns ``None`` for malformed entries."""
    try:
        source_type = EvidenceSourceType(str(data.get("source_type")))
    except ValueError:
        return None
    excerpt = data.get("excerpt")
    if not isinstance(excerpt, str) or not excerpt.strip():
        return None
    return EvidenceItem(
        source_type=source_type,
        source_title=str(data.get("source_title") or "")[:300],
        source_locator=str(data.get("source_locator") or "")[:1_000],
        excerpt=excerpt[:MAX_EXCERPT_CHARS],
        turn_id=data.get("turn_id") if isinstance(data.get("turn_id"), str) else None,
        tool_call_id=(
            data.get("tool_call_id") if isinstance(data.get("tool_call_id"), str) else None
        ),
    )


def evidences_from_path(path: Sequence[SessionNode], turn_id: str) -> list[EvidenceItem]:
    """Rebuild a turn's evidence from persisted ``tool_result`` metadata."""
    start = next(
        (i for i, n in enumerate(path) if n.payload.get("turn_id") == turn_id),
        None,
    )
    if start is None:
        return []
    out: list[EvidenceItem] = []
    for node in path[start:]:
        node_turn_id = node.payload.get("turn_id")
        if node_turn_id is not None and node_turn_id != turn_id:
            break
        if node.node_type is not NodeType.TOOL_RESULT or node.payload.get("is_error"):
            continue
        meta = node.payload.get("metadata") or {}
        for raw in meta.get(EVIDENCE_METADATA_KEY) or ():
            if isinstance(raw, Mapping) and (ev := evidence_from_dict(raw)) is not None:
                if ev.turn_id is not None and ev.turn_id != turn_id:
                    continue
                out.append(ev)
    return out


class EvidencePool:
    """Bounded, tenant-keyed, de-duplicating evidence store for in-flight turns."""

    def __init__(self, *, max_items_per_turn: int = 200, max_turns: int = 10_000) -> None:
        self._max_items = max_items_per_turn
        self._max_turns = max_turns
        self._pools: OrderedDict[_Key, list[EvidenceItem]] = OrderedDict()

    @staticmethod
    def _key(auth: AuthContext, session_id: str | None, turn_id: str | None) -> _Key | None:
        if not session_id or not turn_id:
            return None
        return (auth.user_id, session_id, turn_id)

    def add(
        self,
        auth: AuthContext,
        session_id: str | None,
        turn_id: str | None,
        items: Iterable[EvidenceItem],
    ) -> int:
        key = self._key(auth, session_id, turn_id)
        if key is None:
            return 0
        pool = self._pools.setdefault(key, [])
        self._pools.move_to_end(key)
        seen = {(e.source_type, e.source_locator, e.excerpt) for e in pool}
        added = 0
        for item in items:
            ident = (item.source_type, item.source_locator, item.excerpt)
            if ident in seen or len(pool) >= self._max_items:
                continue
            seen.add(ident)
            pool.append(item)
            added += 1
        while len(self._pools) > self._max_turns:  # stale turns (e.g. crashed mid-flight)
            self._pools.popitem(last=False)
        return added

    def get(
        self, auth: AuthContext, session_id: str | None, turn_id: str | None
    ) -> tuple[EvidenceItem, ...]:
        key = self._key(auth, session_id, turn_id)
        return tuple(self._pools.get(key, ())) if key else ()

    def discard(self, auth: AuthContext, session_id: str | None, turn_id: str | None) -> None:
        key = self._key(auth, session_id, turn_id)
        if key is not None:
            self._pools.pop(key, None)

    def __len__(self) -> int:
        return len(self._pools)
