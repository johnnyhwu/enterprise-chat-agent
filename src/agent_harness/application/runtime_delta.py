"""Path-aware runtime capability & parameter snapshot diff (spec §6.2, §9.4).

Solves mid-session LLM self-consistency / recency bias when available capabilities
(tools, domain agents, skills, or per-tool / per-agent bound parameters) change between
turns due to UI toggles, AAA permission updates, or ``run_mode`` switches.

Design properties:
- **Zero Core overfitting**: operates solely on generic first-class concepts
  (``tools``, ``agents``, ``skills``, ``tool_params``, ``a2a_metadata``).
- **Zero steady-state overhead**: returns ``None`` (0 extra tokens) when nothing changed.
- **Branch / cancel / compaction safe**: snapshots live on ``USER`` and ``COMPACTION``
  nodes along the active branch path; aborted or guardrail-blocked turns never shadow
  earlier completed baselines.
- **Defense-in-depth**: skips ``omitted_params``, masks sensitive key names as
  ``<redacted>``, and bounds list/string summaries to prevent prompt blow-up.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from agent_harness.domain.session import NodeType, SessionNode

__all__ = [
    "CAPABILITY_SNAPSHOT_KEY",
    "RUNTIME_UPDATE_CLOSE",
    "RUNTIME_UPDATE_KEY",
    "RUNTIME_UPDATE_OPEN",
    "CapabilitySnapshot",
    "build_capability_snapshot",
    "compute_runtime_update",
    "find_previous_snapshot",
    "latest_snapshot_in_nodes",
]

CAPABILITY_SNAPSHOT_KEY = "capability_snapshot"
RUNTIME_UPDATE_KEY = "runtime_update"
RUNTIME_UPDATE_OPEN = "<runtime_update>"
RUNTIME_UPDATE_CLOSE = "</runtime_update>"

_ABORTED_STATUSES = frozenset({"aborted", "cancelled", "canceled", "error", "failed"})
_SENSITIVE_SUBSTRINGS = (
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "apikey",
    "privatekey",
    "auth",
)
_REDACTED = "<redacted>"
_MAX_LIST_ITEMS = 10
_MAX_VALUE_CHARS = 200
_MAX_PARAM_DEPTH = 6


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_sensitive_key(key: str) -> bool:
    norm = _norm_key(key)
    return any(sub in norm for sub in _SENSITIVE_SUBSTRINGS)


def _is_aborted_assistant(node: SessionNode) -> bool:
    if node.node_type is not NodeType.ASSISTANT:
        return False
    p = node.payload or {}
    if p.get("cancelled") is True or p.get("aborted") is True or p.get("error"):
        return True
    status = p.get("status")
    if isinstance(status, str) and status.lower() in _ABORTED_STATUSES:
        return True
    finish = p.get("finish_reason")
    return isinstance(finish, str) and finish.lower() == "error"


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if depth > _MAX_PARAM_DEPTH:
        return "<nested>"
    if isinstance(value, Mapping):
        return {
            str(k): (
                _REDACTED if _is_sensitive_key(str(k)) else _sanitize_value(v, depth=depth + 1)
            )
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, list | tuple):
        return [_sanitize_value(v, depth=depth + 1) for v in value]
    if isinstance(value, set | frozenset):
        return sorted((_sanitize_value(v, depth=depth + 1) for v in value), key=repr)
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


def _sanitize_scoped_params(
    scoped: Mapping[str, Mapping[str, Any]] | None,
    *,
    omitted_by_owner: Mapping[str, Collection[str]] | None = None,
) -> Mapping[str, Mapping[str, Any]]:
    if not scoped:
        return MappingProxyType({})
    omitted_map = omitted_by_owner or {}
    out: dict[str, Mapping[str, Any]] = {}
    for owner in sorted(scoped):
        params = scoped.get(owner)
        if not isinstance(params, Mapping):
            continue
        omitted = set(omitted_map.get(owner, ()))
        cleaned: dict[str, Any] = {}
        for k, v in sorted(params.items(), key=lambda kv: str(kv[0])):
            ks = str(k)
            if ks in omitted:
                continue
            cleaned[ks] = _REDACTED if _is_sensitive_key(ks) else _sanitize_value(v)
        if cleaned:
            out[str(owner)] = MappingProxyType(cleaned)
    return MappingProxyType(out)


def _format_value(value: Any) -> str:
    if isinstance(value, list | tuple):
        total = len(value)
        if total > _MAX_LIST_ITEMS:
            head = [_format_value(item) for item in value[:_MAX_LIST_ITEMS]]
            text = "[" + ", ".join(head) + f", ... (+{total - _MAX_LIST_ITEMS} more)]"
        else:
            text = json.dumps(list(value), ensure_ascii=False, sort_keys=True)
    elif isinstance(value, Mapping):
        text = json.dumps(dict(value), ensure_ascii=False, sort_keys=True)
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False)
    if len(text) > _MAX_VALUE_CHARS:
        return text[: _MAX_VALUE_CHARS - 3] + "..."
    return text


@dataclass(frozen=True, slots=True)
class CapabilitySnapshot:
    """Generic per-turn snapshot of effective capabilities and bound parameters."""

    tools: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    tool_params: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    a2a_metadata: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tools": list(self.tools),
            "agents": list(self.agents),
            "skills": list(self.skills),
            "tool_params": {k: dict(v) for k, v in self.tool_params.items()},
            "a2a_metadata": {k: dict(v) for k, v in self.a2a_metadata.items()},
        }

    @classmethod
    def from_dict(cls, raw: Any) -> CapabilitySnapshot | None:
        if not isinstance(raw, Mapping):
            return None

        def _names(key: str) -> tuple[str, ...]:
            vals = raw.get(key)
            if not isinstance(vals, list | tuple):
                return ()
            return tuple(sorted({str(v) for v in vals if isinstance(v, str) and v}))

        raw_tp = raw.get("tool_params")
        raw_a2a = raw.get("a2a_metadata")
        return cls(
            tools=_names("tools"),
            agents=_names("agents"),
            skills=_names("skills"),
            tool_params=_sanitize_scoped_params(raw_tp if isinstance(raw_tp, Mapping) else None),
            a2a_metadata=_sanitize_scoped_params(raw_a2a if isinstance(raw_a2a, Mapping) else None),
        )


def build_capability_snapshot(
    *,
    tools: Iterable[str] = (),
    agents: Iterable[str] = (),
    skills: Iterable[str] = (),
    tool_params: Mapping[str, Mapping[str, Any]] | None = None,
    a2a_metadata: Mapping[str, Mapping[str, Any]] | None = None,
    omitted_tool_params: Mapping[str, Collection[str]] | None = None,
) -> CapabilitySnapshot:
    """Build a canonical, redacted :class:`CapabilitySnapshot` for the current turn."""
    return CapabilitySnapshot(
        tools=tuple(sorted({str(t) for t in tools if t})),
        agents=tuple(sorted({str(a) for a in agents if a})),
        skills=tuple(sorted({str(s) for s in skills if s})),
        tool_params=_sanitize_scoped_params(tool_params, omitted_by_owner=omitted_tool_params),
        a2a_metadata=_sanitize_scoped_params(a2a_metadata),
    )


def find_previous_snapshot(path: Sequence[SessionNode]) -> CapabilitySnapshot | None:
    """Find the most recent completed-turn capability snapshot along ``path``.

    Skips ``USER`` nodes whose turn was aborted, cancelled, or never produced a
    non-aborted ``ASSISTANT`` reply so interrupted turns cannot swallow a delta.
    Falls back to a ``COMPACTION`` node's stored snapshot when earlier ``USER`` nodes
    were compacted away.
    """
    completed_turn_ids: set[str] = set()
    for node in path:
        if node.node_type is NodeType.ASSISTANT and not _is_aborted_assistant(node):
            tid = (node.payload or {}).get("turn_id")
            if isinstance(tid, str) and tid:
                completed_turn_ids.add(tid)

    saw_completed_assistant = False
    for node in reversed(path):
        if node.node_type is NodeType.ASSISTANT and not _is_aborted_assistant(node):
            saw_completed_assistant = True
            continue
        p = node.payload or {}
        if node.node_type is NodeType.USER and CAPABILITY_SNAPSHOT_KEY in p:
            tid = p.get("turn_id")
            if isinstance(tid, str) and tid:
                if tid not in completed_turn_ids:
                    continue
            elif not saw_completed_assistant:
                continue
            snap = CapabilitySnapshot.from_dict(p.get(CAPABILITY_SNAPSHOT_KEY))
            if snap is not None:
                return snap
        elif node.node_type is NodeType.COMPACTION and CAPABILITY_SNAPSHOT_KEY in p:
            snap = CapabilitySnapshot.from_dict(p.get(CAPABILITY_SNAPSHOT_KEY))
            if snap is not None:
                return snap
    return None


def latest_snapshot_in_nodes(
    nodes: Sequence[SessionNode], *, fallback: Any = None
) -> dict[str, Any] | None:
    """Return the newest raw snapshot dict from ``nodes`` (or ``fallback``) for compaction."""
    for node in reversed(nodes):
        p = node.payload or {}
        if node.node_type in (NodeType.USER, NodeType.COMPACTION) and CAPABILITY_SNAPSHOT_KEY in p:
            snap = CapabilitySnapshot.from_dict(p.get(CAPABILITY_SNAPSHOT_KEY))
            if snap is not None:
                return snap.to_dict()
    snap = CapabilitySnapshot.from_dict(fallback)
    return snap.to_dict() if snap is not None else None


def _diff_params(
    label: str,
    prev_map: Mapping[str, Mapping[str, Any]],
    curr_map: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    lines: list[str] = []
    owners = sorted(set(prev_map) | set(curr_map))
    for owner in owners:
        prev_p = prev_map.get(owner) or {}
        curr_p = curr_map.get(owner) or {}
        if dict(prev_p) == dict(curr_p):
            continue
        parts: list[str] = []
        for k in sorted(set(prev_p) | set(curr_p)):
            in_prev = k in prev_p
            in_curr = k in curr_p
            if in_curr and (not in_prev or prev_p[k] != curr_p[k]):
                if curr_p[k] == _REDACTED:
                    parts.append(f"{k}=<updated>")
                else:
                    parts.append(f"{k}={_format_value(curr_p[k])}")
            elif in_prev and not in_curr:
                parts.append(f"{k} cleared")
        if parts:
            lines.append(
                f"- Updated parameters for {label} '{owner}': {', '.join(parts)}. "
                "Re-evaluate earlier answers that depended on previous settings."
            )
    return lines


def compute_runtime_update(
    previous: CapabilitySnapshot | None, current: CapabilitySnapshot
) -> str | None:
    """Compute a concise ``<runtime_update>`` block if capabilities or params changed."""
    if previous is None or previous == current:
        return None

    lines: list[str] = []
    categories = (
        ("tools", previous.tools, current.tools),
        ("domain agents", previous.agents, current.agents),
        ("skills", previous.skills, current.skills),
    )
    for label, prev_items, curr_items in categories:
        prev_set = set(prev_items)
        curr_set = set(curr_items)
        added = sorted(curr_set - prev_set)
        removed = sorted(prev_set - curr_set)
        if added:
            lines.append(
                f"- Newly enabled {label}: {', '.join(added)}. "
                "Disregard earlier statements in this conversation claiming these were "
                "unavailable; they are now active."
            )
        if removed:
            lines.append(
                f"- Newly disabled {label}: {', '.join(removed)}. "
                "Do not assume they are still available."
            )

    lines.extend(_diff_params("tool", previous.tool_params, current.tool_params))
    lines.extend(_diff_params("domain agent", previous.a2a_metadata, current.a2a_metadata))

    if not lines:
        return None
    return (
        f"{RUNTIME_UPDATE_OPEN}\nChanges since previous turn:\n"
        + "\n".join(lines)
        + f"\n{RUNTIME_UPDATE_CLOSE}"
    )
