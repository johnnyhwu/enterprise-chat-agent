"""``NonDestructiveCompactionAdapter`` (spec §6.3).

* Trigger: estimated tokens of the *effective* context (latest compaction summary +
  nodes from its ``first_kept_id``, with pruned tool outputs counted as their stub)
  exceed ``trigger_ratio`` (70%) of the window.
* Cut point: keep roughly the last ``keep_recent_tokens`` tokens. The first kept node
  is never a ``tool_result`` (we walk back to the assistant node that issued the call)
  nor a ``compaction`` node, so every kept tool result keeps its tool call.
* Split turn: when the cut lands inside a turn (its user request is summarised but
  part of its tool loop is kept) the summary gains a ``**Turn Context (split
  turn):**`` section (original request + progress so far). If the effective window
  is a single tool loop larger than ``keep_recent_tokens`` (no legal cut keeps that
  budget) we cut at the newest legal point instead of failing.
* Pre-LLM deterministic pruning: oversized and duplicate old tool outputs (never the
  newest turn) are replaced by short stubs before the transcript reaches the LLM.
  With ``context_window`` set and a *cold* KV cache (idle > ``cache_ttl_seconds``;
  the provider prefix cache is gone, so rewriting history is free) a prune-only
  checkpoint is emitted without any LLM call — but only if it brings the context
  down to ``prune_target_ratio`` (hysteresis below the trigger, so we do not
  oscillate around the threshold). With a warm cache we go straight to a full
  compaction: pruning alone would bust the cache for a marginal gain.
* Summary: an incremental, structured summary (Goal / Constraints / Progress / Key
  Decisions / Active Artifacts / Next Steps) from ``LLMEnginePort`` with tool calls
  disabled. A ``length``-truncated summary is NEVER persisted: we retry once with a
  doubled budget (and low reasoning effort where supported), then fall back to the
  deterministic extractive summary, so compaction never fails open.
* Mechanical context (never paraphrased by the LLM): an ``## Anchor Index`` of exact
  URLs / UUIDs / file paths / error codes, cumulative ``<read-files>`` and
  ``<modified-files>`` provenance across compaction cycles, and
  ``[SKILL_PRUNED: ...]`` reminders for skills whose instructions were compacted
  away.
* Non-destructive: the result is a new ``compaction`` node appended after the leaf;
  history is never modified.

Payload conventions read here (tolerant): text in ``content`` or ``text``; assistant
``tool_calls`` as a list of ``{tool_call_id|id, tool_name|name, arguments}``;
tool results carry ``tool_call_id`` / ``tool_name`` / ``content`` / ``metadata``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from agent_harness.adapters.outbound._common import estimate_tokens_for_text, require_auth
from agent_harness.application.runtime_delta import (
    CAPABILITY_SNAPSHOT_KEY,
    RUNTIME_UPDATE_KEY,
    latest_snapshot_in_nodes,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.llm import (
    IMAGE_REFS_KEY,
    FinishReason,
    LLMMessage,
    LLMRequest,
    MessageRole,
)
from agent_harness.domain.session import NodeType, SessionNode
from agent_harness.ports.llm import LLMEnginePort

__all__ = [
    "MECHANICAL_MARKER",
    "PRUNED_KEY",
    "SUMMARY_SECTIONS",
    "TURN_CONTEXT_HEADING",
    "NonDestructiveCompactionAdapter",
    "effective_window",
    "estimate_node_tokens",
    "file_provenance",
    "harvest_anchors",
    "plan_tool_output_pruning",
    "render_mechanical_context",
    "select_cut_index",
    "strip_mechanical_context",
]

logger = logging.getLogger(__name__)

SUMMARY_SECTIONS = (
    "Goal",
    "Constraints",
    "Progress",
    "Key Decisions",
    "Active Artifacts",
    "Next Steps",
)

SUMMARY_SYSTEM_PROMPT = (
    "You compress an agent conversation into a checkpoint summary that replaces the older "
    "messages. Output Markdown with exactly these level-2 sections, in order: "
    + ", ".join(f"'## {s}'" for s in SUMMARY_SECTIONS)
    + ". Be factual and concise; keep file paths, numbers, ids and user constraints verbatim. "
    "If <previous-summary> is given, update it incrementally instead of starting over. "
    "<runtime_update> blocks mark mid-session changes to enabled tools, domain agents, skills, "
    "or parameters; reflect the latest active state and do not carry superseded unavailability "
    "statements forward as active constraints. "
    "Do not call tools."
)

_PATH_KEYS = ("path", "virtual_path", "file", "filename", "output_path")

PRUNED_KEY = "pruned_tool_results"
MECHANICAL_MARKER = "<!-- harness:mechanical-context -->"
TURN_CONTEXT_HEADING = "**Turn Context (split turn):**"
SKILL_TOOL = "load_skill"
READ_TOOLS = frozenset({"read_file"})
WRITE_TOOLS = frozenset({"write_file", "apply_patch"})
EXEC_TOOLS = frozenset({"exec"})
ANCHOR_CATEGORIES = ("urls", "uuids", "paths", "error_codes")
_ANCHOR_TITLES = {
    "urls": "URLs",
    "uuids": "IDs",
    "paths": "Paths",
    "error_codes": "Error codes",
}
_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]}]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PATH_RE = re.compile(
    r"(?<![\w/.:@-])(?:\.{1,2}/|~/|/)?(?:[\w.\-]+/)+[\w\-]+(?:\.[A-Za-z0-9]{1,10})?"
    r"(?![\w/])"
)
_ERROR_RE = re.compile(
    r"\b(?:[A-Z][A-Z0-9]{1,9}-\d{3,6}"  # ORA-00942, PROJ-1234
    r"|ERR_[A-Z0-9_]{2,}"  # ERR_CONNECTION_REFUSED
    r"|E(?:NOENT|ACCES|PERM|CONNREFUSED|CONNRESET|TIMEDOUT|EXIST|ISDIR|NOTDIR|NOSPC"
    r"|PIPE|ADDRINUSE|AGAIN|NOMEM|INVAL|HOSTUNREACH)"
    r"|HTTP[ /]?[45]\d{2}"
    r"|[A-Z][A-Za-z0-9]*(?:Error|Exception))\b"
)


def node_text(node: SessionNode) -> str:
    payload = node.payload or {}
    for key in ("content", "text", "summary"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ""


def node_tool_calls(node: SessionNode) -> list[Mapping[str, Any]]:
    calls = (node.payload or {}).get("tool_calls") or []
    return [c for c in calls if isinstance(c, Mapping)]


#: Golden Rule 3: fixed per-image estimate (image refs are tiny JSON, the pixels are not)
IMAGE_TOKEN_ESTIMATE = 1_500


def node_image_labels(node: SessionNode) -> list[str]:
    """Names of the images referenced by a node — pure payload read, zero storage I/O."""
    refs = (node.payload or {}).get(IMAGE_REFS_KEY)
    if not isinstance(refs, list | tuple):
        return []
    labels = []
    for ref in refs:
        if isinstance(ref, Mapping) and isinstance(ref.get("artifact_id"), str):
            label = ref.get("filename") or ref.get("virtual_path") or ref["artifact_id"]
            labels.append(str(label))
    return labels


def estimate_node_tokens(node: SessionNode) -> int:
    if node.token_count > 0:
        return node.token_count
    payload = dict(node.payload)
    images = len(node_image_labels(node))
    payload.pop(IMAGE_REFS_KEY, None)
    try:
        raw = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        raw = str(payload)
    return 4 + estimate_tokens_for_text(raw) + images * IMAGE_TOKEN_ESTIMATE


def effective_window(path: Sequence[SessionNode]) -> tuple[SessionNode | None, int]:
    """Return ``(latest compaction node, index of its first kept node)``.

    Without a compaction the effective context starts at index 0. A compaction whose
    ``first_kept_id`` is not on the path is ignored (defensive: never drop context).
    """
    for i in range(len(path) - 1, -1, -1):
        node = path[i]
        if node.node_type is NodeType.COMPACTION and node.first_kept_id:
            ids = [n.id for n in path[:i]]
            if node.first_kept_id in ids:
                return node, ids.index(node.first_kept_id)
    return None, 0


def select_cut_index(
    path: Sequence[SessionNode],
    *,
    start: int,
    keep_recent_tokens: int,
    token_counter: Callable[[SessionNode], int] = estimate_node_tokens,
) -> int | None:
    """Index of the first node to keep, or ``None`` when nothing can be compacted.

    Guarantees ``start < cut <= last`` and that ``path[cut]`` is neither a tool result
    nor a compaction node.
    """

    def is_conversation(node: SessionNode) -> bool:
        return node.node_type is not NodeType.COMPACTION

    candidates = [i for i in range(start, len(path)) if is_conversation(path[i])]
    if len(candidates) < 2:
        return None
    kept = 0
    cut = candidates[-1]
    for i in reversed(candidates):
        kept += token_counter(path[i])
        cut = i
        if kept >= keep_recent_tokens:
            break
    # Never start the kept region on a tool result (or a compaction node).
    while cut > start and path[cut].node_type in (NodeType.TOOL_RESULT, NodeType.COMPACTION):
        cut -= 1
    if path[cut].node_type in (NodeType.TOOL_RESULT, NodeType.COMPACTION):
        return None
    # Something must remain to summarise.
    if not any(is_conversation(path[i]) for i in range(start, cut)):
        return None
    return cut


class NonDestructiveCompactionAdapter:
    """``CompactionPort`` producing append-only ``compaction`` nodes."""

    def __init__(
        self,
        llm: LLMEnginePort | None = None,
        *,
        trigger_ratio: float = 0.7,
        keep_recent_tokens: int = 20_000,
        summary_max_tokens: int = 2_000,
        max_transcript_chars: int = 200_000,
        token_counter: Callable[[SessionNode], int] = estimate_node_tokens,
        prune_tool_output_chars: int = 4_000,
        context_window: int | None = None,
        prune_target_ratio: float = 0.5,
        cache_ttl_seconds: float = 300.0,
        cache_warm: Callable[[Sequence[SessionNode]], bool] | None = None,
        clock: Callable[[], datetime] | None = None,
        max_anchors_per_category: int = 40,
    ) -> None:
        if not 0 < trigger_ratio <= 1:
            raise ValueError("trigger_ratio must be in (0, 1]")
        if not 0 < prune_target_ratio <= trigger_ratio:
            raise ValueError("prune_target_ratio must be in (0, trigger_ratio]")
        self._llm = llm
        self._ratio = trigger_ratio
        self._keep = keep_recent_tokens
        self._summary_max_tokens = summary_max_tokens
        self._max_transcript = max_transcript_chars
        self._count = token_counter
        self._prune_chars = prune_tool_output_chars
        self._window = context_window
        self._prune_target = prune_target_ratio
        self._cache_ttl = cache_ttl_seconds
        self._cache_warm = cache_warm
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_anchors = max_anchors_per_category

    # -- CompactionPort ------------------------------------------------------------------

    def effective_tokens(
        self, path: Sequence[SessionNode], *, pruned: Mapping[str, str] | None = None
    ) -> int:
        compaction, start = effective_window(path)
        if pruned is None:
            pruned = _pruned_map(compaction)
        total = 0
        for n in path[start:]:
            if n.node_type is NodeType.COMPACTION:
                continue
            stub = pruned.get(_result_call_id(n)) if n.node_type is NodeType.TOOL_RESULT else None
            total += 4 + estimate_tokens_for_text(stub) if stub is not None else self._count(n)
        if compaction is not None:
            total += estimate_tokens_for_text(node_text(compaction))
        return total

    def should_compact(self, path: Sequence[SessionNode], context_window: int) -> bool:
        if context_window <= 0 or not path:
            return False
        return self.effective_tokens(path) > self._ratio * context_window

    async def compact(
        self,
        auth: AuthContext,
        session_id: str,
        path: Sequence[SessionNode],
        *,
        previous_summary: str | None = None,
    ) -> SessionNode:
        require_auth(auth)
        if not path:
            raise ValidationError("cannot compact an empty path")
        if any(n.session_id != session_id for n in path):
            raise ValidationError("path contains nodes from another session")
        if any(n.user_id and n.user_id != auth.user_id for n in path):
            raise ValidationError("path contains nodes owned by another user")

        previous, start = effective_window(path)
        if previous_summary is None and previous is not None:
            previous_summary = node_text(previous) or None
        prior = dict(previous.payload) if previous is not None else {}
        prior_pruned = _pruned_map(previous)
        protect_from = _newest_turn_index(path)

        # -- 1. cold cache: try a deterministic prune-only checkpoint (no LLM call)
        prune_only = self._prune_only(
            auth, session_id, path, start, previous_summary, prior, prior_pruned, protect_from
        )
        if prune_only is not None:
            return prune_only

        # -- 2. full compaction
        cut = select_cut_index(
            path, start=start, keep_recent_tokens=self._keep, token_counter=self._count
        )
        forced_split = False
        if cut is None:
            cut = self._split_turn_cut(path, start)
            forced_split = cut is not None
        if cut is None:
            raise ValidationError("nothing to compact: no valid cut point")
        to_summarize = [n for n in path[start:cut] if n.node_type is not NodeType.COMPACTION]
        kept = [n for n in path[cut:] if n.node_type is not NodeType.COMPACTION]

        pruned = {
            **prior_pruned,
            **plan_tool_output_pruning(
                path[start:], max_chars=self._prune_chars, protect_from=protect_from - start
            ),
        }
        previous_body = strip_mechanical_context(previous_summary) if previous_summary else None

        source = "fallback"
        rejected: str | None = None
        summary: str | None = None
        if self._llm is not None:
            try:
                summary, rejected = await self._summarize_llm(
                    auth, to_summarize, previous_body, pruned
                )
                source = "llm" if summary else source
            except Exception as exc:  # degrade to the deterministic summary
                logger.warning("LLM compaction failed, using fallback: %r", exc)
                summary = None
        if not summary:
            summary = fallback_summary(to_summarize, previous_body)
            source = "fallback"

        turn_context = split_turn_context(path, cut)
        if turn_context:
            summary = f"{summary.rstrip()}\n\n{turn_context}"

        anchors = harvest_anchors(
            to_summarize,
            previous=prior.get("anchors"),
            extra_text=previous_body or "",
            limit=self._max_anchors,
        )
        read_files, modified_files = file_provenance(
            to_summarize,
            previous_read=prior.get("read_files"),
            previous_modified=prior.get("modified_files"),
        )
        pruned_skills = pruned_skill_names(
            to_summarize, kept, previous=prior.get("pruned_skills"), pruned=pruned
        )
        mechanical = render_mechanical_context(anchors, read_files, modified_files, pruned_skills)
        if mechanical:
            summary = f"{summary.rstrip()}\n\n{mechanical}"

        kept_ids = {_result_call_id(n) for n in kept if n.node_type is NodeType.TOOL_RESULT}
        payload: dict[str, Any] = {
            "summary": summary,
            "first_kept_node_id": path[cut].id,
            "compacted_node_ids": [n.id for n in to_summarize],
            "tokens_before": self.effective_tokens(path),
            "summary_source": source,
            "incremental": previous_summary is not None,
            "split_turn": bool(turn_context),
            "anchors": anchors,
            "read_files": read_files,
            "modified_files": modified_files,
            "pruned_skills": pruned_skills,
        }
        kept_pruned = {k: v for k, v in pruned.items() if k in kept_ids}
        if kept_pruned:
            payload[PRUNED_KEY] = kept_pruned
        if forced_split:
            payload["forced_split"] = True
        if rejected:
            payload["summary_rejected"] = rejected
        cap_snap = latest_snapshot_in_nodes(
            to_summarize, fallback=prior.get(CAPABILITY_SNAPSHOT_KEY)
        )
        if cap_snap is not None:
            payload[CAPABILITY_SNAPSHOT_KEY] = cap_snap
        return SessionNode(
            session_id=session_id,
            node_type=NodeType.COMPACTION,
            parent_id=path[-1].id,
            first_kept_id=path[cut].id,
            user_id=auth.user_id,
            token_count=estimate_tokens_for_text(summary),
            payload=payload,
        )

    # -- pruning / split turn ------------------------------------------------------------

    def is_cache_warm(self, path: Sequence[SessionNode]) -> bool:
        """Is the provider's prefix KV cache probably still warm?

        Unknown timestamps count as warm (the conservative choice: no history rewrite).
        """
        if self._cache_warm is not None:
            return bool(self._cache_warm(path))
        stamps = [n.created_at for n in path if n.created_at is not None]
        if not stamps:
            return True
        last = max(stamps)
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return (self._clock() - last).total_seconds() <= self._cache_ttl

    def _prune_only(
        self,
        auth: AuthContext,
        session_id: str,
        path: Sequence[SessionNode],
        start: int,
        previous_summary: str | None,
        prior: Mapping[str, Any],
        prior_pruned: Mapping[str, str],
        protect_from: int,
    ) -> SessionNode | None:
        if not self._window or self.is_cache_warm(path) or start >= len(path):
            return None
        fresh = plan_tool_output_pruning(
            path[start:], max_chars=self._prune_chars, protect_from=protect_from - start
        )
        fresh = {k: v for k, v in fresh.items() if k not in prior_pruned}
        if not fresh:
            return None
        live = {_result_call_id(n) for n in path[start:] if n.node_type is NodeType.TOOL_RESULT}
        merged = {k: v for k, v in {**prior_pruned, **fresh}.items() if k in live}
        before = self.effective_tokens(path)
        summary = previous_summary or ""
        # the prune-only node carries the previous summary over unchanged
        after = self.effective_tokens(path, pruned=merged)
        if after > self._prune_target * self._window:
            return None  # hysteresis: not enough headroom, do a full compaction instead
        payload: dict[str, Any] = {
            "summary": summary,
            "first_kept_node_id": path[start].id,
            "compacted_node_ids": [],
            "tokens_before": before,
            "tokens_after": after,
            "summary_source": "prune",
            "incremental": previous_summary is not None,
            PRUNED_KEY: merged,
        }
        for key in ("anchors", "read_files", "modified_files", "pruned_skills"):
            if key in prior:
                payload[key] = prior[key]
        return SessionNode(
            session_id=session_id,
            node_type=NodeType.COMPACTION,
            parent_id=path[-1].id,
            first_kept_id=path[start].id,
            user_id=auth.user_id,
            token_count=estimate_tokens_for_text(summary),
            payload=payload,
        )

    def _split_turn_cut(self, path: Sequence[SessionNode], start: int) -> int | None:
        """Newest legal cut when the whole effective window is one oversized tool loop."""
        window = path[start:]
        if any(n.node_type is NodeType.USER for n in window):
            return None  # a normal cut was impossible for another reason
        if self.effective_tokens(path) <= self._keep:
            return None
        legal = [
            i
            for i in range(start + 1, len(path))
            if path[i].node_type in (NodeType.ASSISTANT, NodeType.HITL)
        ]
        for i in reversed(legal):
            if any(path[j].node_type is not NodeType.COMPACTION for j in range(start, i)):
                return i
        return None

    # -- summarisation -------------------------------------------------------------------

    def _transcript(
        self, nodes: Sequence[SessionNode], pruned: Mapping[str, str] | None = None
    ) -> str:
        lines: list[str] = []
        pruned = pruned or {}
        for node in nodes:
            text = node_text(node)
            # images are flattened to their names: zero ArtifactStore / MinIO reads
            images = "".join(f" [image: {label}]" for label in node_image_labels(node))
            if node.node_type is NodeType.TOOL_RESULT:
                text = pruned.get(_result_call_id(node), text)
                name = (node.payload or {}).get("tool_name", "tool")
                lines.append(f"[tool_result {name}] {text[:2_000]}{images}")
            elif node.node_type is NodeType.ASSISTANT:
                calls = ", ".join(
                    f"{c.get('tool_name') or c.get('name')}({json.dumps(c.get('arguments', {}), default=str)[:300]})"
                    for c in node_tool_calls(node)
                )
                lines.append(f"[assistant] {text}" + (f" [calls: {calls}]" if calls else ""))
            elif node.node_type is NodeType.USER:
                update = (node.payload or {}).get(RUNTIME_UPDATE_KEY)
                suffix = f"\n{update.strip()}" if isinstance(update, str) and update.strip() else ""
                lines.append(f"[user] {text}{images}{suffix}")
            else:
                lines.append(f"[{node.node_type.value}] {text}{images}")
        transcript = "\n".join(lines)
        if len(transcript) > self._max_transcript:
            transcript = (
                "[... earliest messages omitted ...]\n" + transcript[-self._max_transcript :]
            )
        return transcript

    async def _summarize_llm(
        self,
        auth: AuthContext,
        nodes: Sequence[SessionNode],
        previous: str | None,
        pruned: Mapping[str, str] | None = None,
    ) -> tuple[str | None, str | None]:
        """``(summary, rejection)``: a truncated summary is never returned."""
        assert self._llm is not None
        user = ""
        if previous:
            user += f"<previous-summary>\n{previous}\n</previous-summary>\n\n"
        user += f"<conversation>\n{self._transcript(nodes, pruned)}\n</conversation>"
        request = LLMRequest(
            messages=(
                LLMMessage(MessageRole.SYSTEM, SUMMARY_SYSTEM_PROMPT),
                LLMMessage(MessageRole.USER, user),
            ),
            allow_tool_calls=False,
            max_tokens=self._summary_max_tokens,
            temperature=0.0,
        )
        response = await self._llm.complete(auth, request)
        if response.finish_reason is FinishReason.LENGTH:
            logger.warning("compaction summary truncated (length); retrying with a larger budget")
            response = await self._llm.complete(auth, _retry_request(request))
            if response.finish_reason is FinishReason.LENGTH:
                logger.error("compaction summary truncated twice; using extractive fallback")
                return None, "length"
        if response.finish_reason is FinishReason.ERROR:
            return None, "error"
        text = response.content.strip()
        if not text:
            return None, "empty"
        return ensure_sections(text), None


def _retry_request(request: LLMRequest) -> LLMRequest:
    """Same request with a doubled output budget (and low effort where supported)."""
    changes: dict[str, Any] = {"max_tokens": max(1, request.max_tokens or 1_000) * 2}
    names = {f.name for f in dataclasses.fields(LLMRequest)}
    for key in ("reasoning_effort", "effort"):
        if key in names:
            changes[key] = "low"
    return dataclasses.replace(request, **changes)


def ensure_sections(summary: str) -> str:
    lowered = summary.lower()
    missing = [s for s in SUMMARY_SECTIONS if f"## {s.lower()}" not in lowered]
    if not missing:
        return summary
    return summary + "".join(f"\n\n## {s}\n- (none recorded)" for s in missing)


def fallback_summary(nodes: Sequence[SessionNode], previous: str | None) -> str:
    """Deterministic extractive summary used when no LLM is available or it fails."""
    users = [node_text(n) for n in nodes if n.node_type is NodeType.USER and node_text(n)]
    tool_counts: dict[str, int] = {}
    artifacts: list[str] = []
    decisions: list[str] = []
    for node in nodes:
        for call in node_tool_calls(node):
            name = str(call.get("tool_name") or call.get("name") or "tool")
            tool_counts[name] = tool_counts.get(name, 0) + 1
            args = call.get("arguments") or {}
            if isinstance(args, Mapping):
                for key in _PATH_KEYS:
                    value = args.get(key)
                    if isinstance(value, str) and value not in artifacts:
                        artifacts.append(value)
        if node.node_type is NodeType.ASSISTANT and node_text(node):
            decisions.append(node_text(node)[:200])

    def bullets(items: Sequence[str], empty: str = "(none recorded)") -> str:
        return "\n".join(f"- {i}" for i in items) if items else f"- {empty}"

    progress = [f"{name} called {count}x" for name, count in sorted(tool_counts.items())]
    progress.append(f"{len(nodes)} earlier messages compacted")
    sections = {
        "Goal": bullets([users[0][:300]] if users else []),
        "Constraints": bullets([]),
        "Progress": bullets(progress),
        "Key Decisions": bullets(decisions[-3:]),
        "Active Artifacts": bullets(artifacts[-20:]),
        "Next Steps": bullets([users[-1][:300]] if users else []),
    }
    body = "\n\n".join(f"## {name}\n{text}" for name, text in sections.items())
    if previous:
        body = f"<previous-summary>\n{previous.strip()}\n</previous-summary>\n\n{body}"
    return body


# =============================================================================================
# Pruning, split turn and mechanical context (pure helpers)
# =============================================================================================


def _result_call_id(node: SessionNode) -> str:
    value = (node.payload or {}).get("tool_call_id")
    return value if isinstance(value, str) else ""


def _call_id(call: Mapping[str, Any]) -> str:
    value = call.get("tool_call_id") or call.get("id")
    return value if isinstance(value, str) else ""


def _call_name(call: Mapping[str, Any]) -> str:
    return str(call.get("tool_name") or call.get("name") or "tool")


def _call_args(call: Mapping[str, Any]) -> Mapping[str, Any]:
    args = call.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    return args if isinstance(args, Mapping) else {}


def _pruned_map(compaction: SessionNode | None) -> dict[str, str]:
    if compaction is None:
        return {}
    raw = (compaction.payload or {}).get(PRUNED_KEY)
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _newest_turn_index(path: Sequence[SessionNode]) -> int:
    """Index of the newest USER node (start of the newest turn), or ``len(path)``."""
    for i in range(len(path) - 1, -1, -1):
        if path[i].node_type is NodeType.USER:
            return i
    return len(path)


def plan_tool_output_pruning(
    nodes: Sequence[SessionNode], *, max_chars: int, protect_from: int
) -> dict[str, str]:
    """Deterministic ``tool_call_id → stub`` plan for old tool outputs.

    * duplicates: an output identical to a later output of the same tool is replaced
      by a pointer to the newer copy;
    * oversized: outputs longer than ``max_chars`` keep a short head preview.

    Nodes at index ``>= protect_from`` (the newest turn) are never touched, and
    ``load_skill`` results are only pruned when a newer identical copy exists.
    """
    protect_from = max(0, protect_from)
    results = [
        (i, n)
        for i, n in enumerate(nodes)
        if n.node_type is NodeType.TOOL_RESULT and _result_call_id(n)
    ]
    newest: dict[tuple[str, str], int] = {}
    for i, n in results:
        content = node_text(n)
        key = (str(n.payload.get("tool_name", "")), hashlib.sha256(content.encode()).hexdigest())
        newest[key] = i
    plan: dict[str, str] = {}
    for i, n in results:
        if i >= protect_from:
            continue
        name = str(n.payload.get("tool_name", "") or "tool")
        content = node_text(n)
        key = (str(n.payload.get("tool_name", "")), hashlib.sha256(content.encode()).hexdigest())
        if newest[key] != i and len(content) > 80:
            plan[_result_call_id(n)] = (
                f"[Duplicate {name} output pruned: identical to a later result]"
            )
        elif len(content) > max_chars and name != SKILL_TOOL:
            preview = content[: min(400, max_chars // 4)].rstrip()
            plan[_result_call_id(n)] = (
                f"{preview}\n[... old {name} output pruned: {len(content)} chars total; "
                "re-run the tool if the details are needed]"
            )
    return plan


def split_turn_context(path: Sequence[SessionNode], cut: int) -> str:
    """``**Turn Context (split turn):**`` section if ``cut`` lands inside a turn."""
    if cut <= 0 or cut >= len(path) or path[cut].node_type is NodeType.USER:
        return ""
    user_idx = next((i for i in range(cut - 1, -1, -1) if path[i].node_type is NodeType.USER), None)
    if user_idx is None:
        return ""
    progress: list[str] = []
    for node in path[user_idx + 1 : cut]:
        if node.node_type is NodeType.ASSISTANT:
            text = node_text(node).strip()
            if text:
                progress.append(f"  - Assistant: {text[:200]}")
            for call in node_tool_calls(node):
                args = json.dumps(dict(_call_args(call)), ensure_ascii=False, default=str)
                progress.append(f"  - Called {_call_name(call)}({args[:160]})")
        elif node.node_type is NodeType.TOOL_RESULT:
            status = "error" if node.payload.get("is_error") else "ok"
            name = node.payload.get("tool_name", "tool")
            progress.append(f"  - {name} → {status}: {node_text(node)[:120]!r}")
    if len(progress) > 30:
        progress = [*progress[:5], f"  - ... ({len(progress) - 25} steps omitted)", *progress[-20:]]
    request = node_text(path[user_idx]).strip() or "(empty request)"
    lines = [
        TURN_CONTEXT_HEADING,
        f"- Original Request: {request[:1_000]}",
        "- Progress So Far:",
        *(progress or ["  - (no steps completed yet)"]),
        "- The rest of this turn's tool loop follows below; continue the task.",
    ]
    return "\n".join(lines)


def _node_texts(node: SessionNode) -> Iterable[str]:
    yield node_text(node)
    for call in node_tool_calls(node):
        yield json.dumps(dict(_call_args(call)), ensure_ascii=False, default=str)
    meta = (node.payload or {}).get("metadata")
    if isinstance(meta, Mapping):
        yield json.dumps(dict(meta), ensure_ascii=False, default=str)


def _merge_ordered(old: Iterable[str], new: Iterable[str], limit: int) -> list[str]:
    seen: dict[str, None] = {}
    for item in [*old, *new]:
        seen.pop(item, None)
        seen[item] = None  # re-insert: most recent mention last
    items = list(seen)
    return items[-limit:] if limit > 0 else items


def harvest_anchors(
    nodes: Sequence[SessionNode],
    *,
    previous: Any = None,
    extra_text: str = "",
    limit: int = 40,
) -> dict[str, list[str]]:
    """Regex-harvest exact needle facts so a summary can never paraphrase them away."""
    found: dict[str, list[str]] = {c: [] for c in ANCHOR_CATEGORIES}
    texts = [extra_text, *(t for n in nodes for t in _node_texts(n))]
    for text in texts:
        if not text:
            continue
        urls = [u.rstrip(".,;:!?") for u in _URL_RE.findall(text)]
        found["urls"].extend(urls)
        rest = _URL_RE.sub(" ", text)
        found["uuids"].extend(m.lower() for m in _UUID_RE.findall(rest))
        found["paths"].extend(
            p.rstrip(".") for p in _PATH_RE.findall(_UUID_RE.sub(" ", rest)) if "/" in p
        )
        found["error_codes"].extend(_ERROR_RE.findall(rest))
    prev = previous if isinstance(previous, Mapping) else {}
    out: dict[str, list[str]] = {}
    for cat in ANCHOR_CATEGORIES:
        old = [str(v) for v in prev.get(cat, []) if isinstance(v, str)]
        merged = _merge_ordered(old, found[cat], limit)
        if merged:
            out[cat] = merged
    return out


def _as_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    return v if v.startswith("/") else "/" + v


def file_provenance(
    nodes: Sequence[SessionNode],
    *,
    previous_read: Any = None,
    previous_modified: Any = None,
) -> tuple[list[str], list[str]]:
    """Cumulative ``(read_files, modified_files)``; a modified file is not listed as read."""
    read = {p for p in (previous_read or []) if isinstance(p, str)}
    modified = {p for p in (previous_modified or []) if isinstance(p, str)}
    for node in nodes:
        for call in node_tool_calls(node):
            name, args = _call_name(call), _call_args(call)
            target = _as_path(args.get("path"))
            if name in READ_TOOLS and target:
                read.add(target)
            elif name in WRITE_TOOLS and target:
                modified.add(target)
            elif name in EXEC_TOOLS:
                read.update(p for f in args.get("files") or [] if (p := _as_path(f)))
        if node.node_type is NodeType.TOOL_RESULT:
            meta = node.payload.get("metadata")
            if isinstance(meta, Mapping):
                produced = meta.get("produced_files") or []
                modified.update(p for f in produced if (p := _as_path(f)))
    return sorted(read - modified), sorted(modified)


def pruned_skill_names(
    summarized: Sequence[SessionNode],
    kept: Sequence[SessionNode],
    *,
    previous: Any = None,
    pruned: Mapping[str, str] | None = None,
) -> list[str]:
    """Skills whose ``load_skill`` output is no longer in the model's context."""

    def loaded(nodes: Sequence[SessionNode], *, live_only: bool) -> set[str]:
        names: set[str] = set()
        for node in nodes:
            for call in node_tool_calls(node):
                if _call_name(call) != SKILL_TOOL:
                    continue
                if live_only and pruned and _call_id(call) in pruned:
                    continue
                skill = _call_args(call).get("name")
                if isinstance(skill, str) and skill:
                    names.add(skill)
        return names

    gone = {s for s in (previous or []) if isinstance(s, str)} | loaded(summarized, live_only=False)
    return sorted(gone - loaded(kept, live_only=True))


def render_mechanical_context(
    anchors: Mapping[str, Sequence[str]],
    read_files: Sequence[str],
    modified_files: Sequence[str],
    pruned_skills: Sequence[str],
) -> str:
    parts: list[str] = []
    if any(anchors.get(c) for c in ANCHOR_CATEGORIES):
        lines = ["## Anchor Index", "Exact identifiers from the compacted history (verbatim):"]
        for cat in ANCHOR_CATEGORIES:
            values = anchors.get(cat) or []
            if values:
                lines.append(f"- {_ANCHOR_TITLES[cat]}: " + ", ".join(f"`{v}`" for v in values))
        parts.append("\n".join(lines))
    if read_files:
        parts.append("<read-files>\n" + "\n".join(read_files) + "\n</read-files>")
    if modified_files:
        parts.append("<modified-files>\n" + "\n".join(modified_files) + "\n</modified-files>")
    for skill in pruned_skills:
        parts.append(f"[SKILL_PRUNED: {skill} — reload with load_skill if needed]")
    if not parts:
        return ""
    return MECHANICAL_MARKER + "\n" + "\n\n".join(parts)


def strip_mechanical_context(summary: str) -> str:
    """Drop the regenerated mechanical block before re-summarising incrementally."""
    head, _, _ = summary.partition(MECHANICAL_MARKER)
    return head.rstrip()
