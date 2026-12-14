"""ContextAssembler: per-iteration LLM context with a frozen, cache-friendly prefix.

KV-cache protection (spec §6.2)
-------------------------------
The *prefix* = system prompt (base prompt + AAA-filtered skills digest + allowed
Domain Agents + user-memory snapshot) and the tool schemas. It is rendered
deterministically (sorted, no timestamps) and frozen:

* within a turn the orchestrator reuses the same ``FrozenPrefix`` object for
  every iteration, so message 0 and ``tools`` are byte-identical even if
  ``update_memory`` changes the database mid-turn;
* across turns the memory snapshot is read back from the session tree (the
  ``frozen_context`` payload stored on the first user node of the session, or on
  the latest compaction node), so it stays frozen for the whole session on any
  pod — no in-process cache (stateless pods, defence line 6);
* it is refreshed only when a compaction node is written (spec §6.2.3).

Plugin guidance and per-turn directives (spec §18)
--------------------------------------------------
Enabled plugins' ``prompt_fragment`` texts are part of the frozen prefix (sorted by
plugin id, right after the base prompt), so they appear and disappear together with the
tool schemas they describe. ``TurnPlan.turn_directives`` are never part of the prefix:
they are appended to the *tail* of each request of the current turn only (merged into a
trailing user message) and never persisted, so the cached prefix and the history stay
byte-identical across turns.

Projection (spec §6.3)
----------------------
Only the active branch path is projected. If the path contains a compaction
node, nodes before its ``first_kept_id`` are skipped and replaced by the summary.
Orphaned tool results are dropped and dangling tool calls get a synthetic
"interrupted" result, so the request is always well-formed. Cancelled / errored
assistant nodes (aborted turns) are never replayed to the model. A compaction node
may carry ``pruned_tool_results`` (tool_call_id → stub) from deterministic pruning;
those results are projected as their stub.

Token accounting (anchored hybrid)
----------------------------------
Heuristic counting is CJK-aware (non-ASCII ≈ 1 token/char, ASCII ≈ 4 chars/token).
When the newest usable ASSISTANT node carries provider-reported ``prompt_tokens`` it
is used as an anchor (prompt + completion tokens) and only the nodes after it are
estimated. The anchor is only trusted if that node lies STRICTLY AFTER the latest
compaction node: pre-compaction usage describes a context that no longer exists.

Images (media budget, spec v0.3.0)
----------------------------------
USER / TOOL_RESULT nodes may carry byte-free ``image_refs``; they are projected as
``LLMMessage.images`` and governed by :mod:`agent_harness.application.media_policy`
(tool images live for one turn; user images use 8 → 4 hysteresis with latched
evictions replayed from the path; 1,500 tokens per live image). Latched ids are
carried across compactions in the compaction node's ``evicted_image_ids``.

Tool ordering (KV cache)
------------------------
Tool schemas are emitted as two sorted segments: built-in tools, then plugin / MCP
tools, so adding or removing an MCP tool never shifts the built-in prefix.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_harness.application.media_policy import (
    EVICTED_IMAGE_IDS_KEY,
    MediaBudgetPolicy,
    apply_media_policy,
    replay_user_image_latches,
)
from agent_harness.application.runtime_delta import (
    RUNTIME_UPDATE_KEY,
    CapabilitySnapshot,
    build_capability_snapshot,
    compute_runtime_update,
    find_previous_snapshot,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.llm import (
    IMAGE_REFS_KEY,
    ImagePart,
    LLMMessage,
    LLMRequest,
    MessageRole,
    image_parts_from_refs,
)
from agent_harness.domain.session import (
    INTERRUPTED_TOOL_MESSAGE,
    NodeType,
    SessionNode,
    ToolCallRecord,
)
from agent_harness.domain.skill import SkillDefinition, SkillScope, ToolDefinition
from agent_harness.domain.turn_plan import DIRECTIVES_CLOSE, DIRECTIVES_OPEN
from agent_harness.ports.context import CompactionPort, MemoryPort
from agent_harness.ports.storage import SessionStorePort

logger = logging.getLogger(__name__)

FROZEN_CONTEXT_KEY = "frozen_context"
SUMMARY_KEY = "summary"
PRUNED_KEY = "pruned_tool_results"
EXTERNAL_TOOL_PREFIXES = ("mcp_",)
_ABORTED_STATUSES = frozenset({"cancelled", "canceled", "error", "failed", "aborted"})
TokenCounter = Callable[[str], int]


def approx_tokens(text: str) -> int:
    """CJK-aware estimate: every non-ASCII char ≈ 1 token, ASCII ≈ 4 chars/token.

    Identical to the old ``(len + 3) // 4`` for pure ASCII; CJK text (≈1 token per
    character in practice) is no longer under-counted 4x.
    """
    if not text:
        return 0
    ascii_chars = len(text.encode("ascii", "ignore"))
    return (len(text) - ascii_chars) + (ascii_chars + 3) // 4


def is_aborted_assistant(node: SessionNode) -> bool:
    """True for assistant nodes of cancelled / failed turns."""
    if node.node_type is not NodeType.ASSISTANT:
        return False
    p = node.payload
    if p.get("cancelled") is True or p.get("aborted") is True or p.get("error"):
        return True
    status = p.get("status")
    if isinstance(status, str) and status.lower() in _ABORTED_STATUSES:
        return True
    finish = p.get("finish_reason")
    return isinstance(finish, str) and finish.lower() == "error"


def reported_usage(node: SessionNode) -> tuple[int, int] | None:
    """``(prompt_tokens, completion_tokens)`` reported by the provider, if any."""
    p = node.payload
    usage = p.get("usage")
    source: Mapping[str, Any] = usage if isinstance(usage, Mapping) else p
    prompt = source.get("prompt_tokens", source.get("input_tokens"))
    completion = source.get("completion_tokens", source.get("output_tokens", 0))
    if isinstance(prompt, bool) or not isinstance(prompt, int) or prompt <= 0:
        return None
    if isinstance(completion, bool) or not isinstance(completion, int) or completion < 0:
        completion = 0
    return prompt, completion


def is_external_tool(name: str) -> bool:
    return name.startswith(EXTERNAL_TOOL_PREFIXES) or "__" in name


def order_tool_definitions(
    tools: Iterable[ToolDefinition], builtin_names: Iterable[str] | None = None
) -> list[ToolDefinition]:
    """Two sorted segments: built-ins first, then plugin / MCP tools.

    With ``builtin_names`` the split is exact; without it, MCP-style names
    (``mcp_*`` or ``server__tool``) form the second segment.
    """
    builtins = frozenset(builtin_names) if builtin_names is not None else None

    def segment(t: ToolDefinition) -> int:
        if builtins is not None:
            return 0 if t.name in builtins else 1
        return 1 if is_external_tool(t.name) else 0

    return sorted(tools, key=lambda t: (segment(t), t.name))


@dataclass(frozen=True, slots=True)
class FrozenPrefix:
    system_prompt: str
    tools: tuple[Mapping[str, Any], ...]
    memory_snapshot: str
    fingerprint: str
    memory_from_tree: bool  # False → caller must persist ``frozen_context()`` on the session
    capability_snapshot: CapabilitySnapshot | None = None
    runtime_update: str | None = None

    def frozen_context(self) -> dict[str, Any]:
        return {"memory_snapshot": self.memory_snapshot, "fingerprint": self.fingerprint}


@dataclass(frozen=True, slots=True)
class AssembledContext:
    request: LLMRequest
    prefix: FrozenPrefix
    path: tuple[SessionNode, ...]
    projected: tuple[SessionNode, ...]
    compaction_node: SessionNode | None
    token_estimate: int
    leaf_id: str | None
    visible_node_ids: frozenset[str] = field(default_factory=frozenset)
    visible_branch_ids: frozenset[str] = field(default_factory=frozenset)
    needs_compaction: bool = False
    token_estimate_source: str = "heuristic"
    # tool_call_ids whose results the LLM sees only as a pruning stub (Read-Dedup must skip)
    pruned_call_ids: frozenset[str] = field(default_factory=frozenset)
    #: latched evicted user-image artifact ids (media policy, Golden Rule 2)
    evicted_image_ids: frozenset[str] = field(default_factory=frozenset)


def tool_schema(defn: ToolDefinition, *, extra_hidden: Collection[str] = ()) -> dict[str, Any]:
    return {
        "name": defn.name,
        "description": defn.description,
        "parameters": defn.llm_parameters_schema(extra_hidden),
    }


def effective_skill_digest(
    auth: AuthContext, skills: Iterable[SkillDefinition]
) -> list[tuple[str, str]]:
    """(name, description) of skills this caller may load — AAA-filtered, sorted."""
    out: dict[str, str] = {}
    for s in skills:
        own = s.scope is SkillScope.USER and s.owner_id == auth.user_id
        if own or (s.scope is not SkillScope.USER and auth.capabilities.allows_skill(s.name)):
            out[s.name] = s.description
    return sorted(out.items())


def render_directives(directives: Iterable[str]) -> str:
    items = [d.strip() for d in directives if isinstance(d, str) and d.strip()]
    if not items:
        return ""
    return DIRECTIVES_OPEN + "\n" + "\n".join(f"- {d}" for d in items) + "\n" + DIRECTIVES_CLOSE


def append_directives(messages: list[LLMMessage], directives: Iterable[str]) -> None:
    """Tail-only: merge into a trailing user message, else append a new one."""
    block = render_directives(directives)
    if not block:
        return
    if len(messages) > 1 and messages[-1].role is MessageRole.USER:
        last = messages[-1]
        messages[-1] = dataclasses.replace(last, content=f"{last.content}\n\n{block}")
    else:
        messages.append(LLMMessage(MessageRole.USER, block))


def project_path(path: Sequence[SessionNode]) -> tuple[list[SessionNode], SessionNode | None]:
    """Apply the latest compaction boundary: return (kept nodes, compaction node)."""
    comp_index = next(
        (i for i in range(len(path) - 1, -1, -1) if path[i].node_type is NodeType.COMPACTION),
        None,
    )
    if comp_index is None:
        return list(path), None
    comp = path[comp_index]
    start = comp_index + 1
    if comp.first_kept_id is not None:
        for i in range(comp_index):
            if path[i].id == comp.first_kept_id:
                start = i
                break
    kept = [n for n in path[start:comp_index] if n.node_type is not NodeType.COMPACTION]
    return kept + list(path[comp_index + 1 :]), comp


def _tool_calls(payload: Mapping[str, Any]) -> tuple[ToolCallRecord, ...]:
    calls = []
    for c in payload.get("tool_calls") or ():
        if isinstance(c, Mapping) and isinstance(c.get("tool_call_id"), str):
            calls.append(
                ToolCallRecord(
                    c["tool_call_id"], str(c.get("tool_name", "")), dict(c.get("arguments") or {})
                )
            )
    return tuple(calls)


def node_images(node: SessionNode) -> tuple[ImagePart, ...]:
    """Byte-free image references persisted on a USER / TOOL_RESULT node."""
    return image_parts_from_refs(node.payload.get(IMAGE_REFS_KEY))


def current_turn_start_node(nodes: Sequence[SessionNode]) -> str | None:
    """Id of the first node of the newest turn (its first USER node).

    The newest turn is the ``turn_id`` of the last USER node; mid-turn injected user
    input shares that id, so tool images of earlier iterations stay "current".
    """
    last_user = next(
        (n for n in reversed(nodes) if n.node_type is NodeType.USER),
        None,
    )
    if last_user is None:
        return None
    turn_id = last_user.payload.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id:
        return last_user.id
    for n in nodes:
        if n.node_type is NodeType.USER and n.payload.get("turn_id") == turn_id:
            return n.id
    return last_user.id  # pragma: no cover - last_user itself always matches


def nodes_to_messages(
    nodes: Sequence[SessionNode],
    pruned: Mapping[str, str] | None = None,
    *,
    turn_marker: list[int] | None = None,
) -> list[LLMMessage]:
    """Project nodes into messages. If ``turn_marker`` is given, the index (within the
    returned list) of the newest turn's first message is appended to it."""
    messages: list[LLMMessage] = []
    issued: set[str] = set()
    answered: set[str] = set()
    pruned = pruned or {}
    start_node = current_turn_start_node(nodes) if turn_marker is not None else None
    start_seen = False
    for node in nodes:
        p = node.payload
        if start_node is not None and node.id == start_node:
            start_seen = True
            turn_marker.append(len(messages))  # type: ignore[union-attr]
        if node.node_type is NodeType.USER:
            content = str(p.get("text", ""))
            update = p.get(RUNTIME_UPDATE_KEY)
            if isinstance(update, str) and update.strip():
                content = f"{content}\n\n{update.strip()}" if content else update.strip()
            messages.append(LLMMessage(MessageRole.USER, content, images=node_images(node)))
        elif node.node_type is NodeType.ASSISTANT:
            if is_aborted_assistant(node):
                continue  # aborted turns never pollute later requests
            calls = _tool_calls(p)
            issued.update(c.tool_call_id for c in calls)
            messages.append(
                LLMMessage(MessageRole.ASSISTANT, str(p.get("text", "")), tool_calls=calls)
            )
        elif node.node_type is NodeType.TOOL_RESULT:
            call_id = p.get("tool_call_id")
            if call_id not in issued or call_id in answered:
                continue  # orphan or duplicate: never send an unpaired tool message
            answered.add(call_id)
            stub = pruned.get(call_id)
            messages.append(
                LLMMessage(
                    MessageRole.TOOL,
                    stub if isinstance(stub, str) else str(p.get("content", "")),
                    tool_call_id=call_id,
                    name=p.get("tool_name"),
                    # a pruned result is a stub: its images are gone with its content
                    images=() if isinstance(stub, str) else node_images(node),
                )
            )
        elif node.node_type is NodeType.HITL:
            answer = p.get("answer")
            if isinstance(answer, str):
                messages.append(LLMMessage(MessageRole.USER, f"[Answer to your question] {answer}"))
        elif node.node_type is NodeType.GUARDRAIL_BLOCKED:
            # Generic carrier (spec §21.5 / ADR-18): outer hooks decide whether and how
            # a blocked turn is visible to future LLM calls via ``context_summary``.
            summary = p.get("context_summary")
            if isinstance(summary, str) and summary.strip():
                redacted = p.get("redacted_input")
                if isinstance(redacted, str) and redacted.strip():
                    messages.append(LLMMessage(MessageRole.USER, redacted.strip()))
                messages.append(LLMMessage(MessageRole.ASSISTANT, summary.strip()))
        # compaction nodes are never sent to the model directly (rendered via summary)
    if turn_marker is not None and not start_seen:
        # no USER node in view (e.g. a split-turn compaction kept only the tail of the
        # running turn): everything visible belongs to the current turn
        turn_marker.append(0)
    # dangling tool calls (no result anywhere) → synthetic interrupted result, placed
    # right after their assistant message to keep tool pairing valid
    dangling = issued - answered
    if dangling:
        fixed: list[LLMMessage] = []
        start = turn_marker[-1] if turn_marker else None
        new_start: int | None = None
        for i, msg in enumerate(messages):
            if start is not None and i == start:
                new_start = len(fixed)
            fixed.append(msg)
            for c in msg.tool_calls:
                if c.tool_call_id in dangling:
                    fixed.append(
                        LLMMessage(
                            MessageRole.TOOL,
                            INTERRUPTED_TOOL_MESSAGE,
                            tool_call_id=c.tool_call_id,
                            name=c.tool_name,
                        )
                    )
        if turn_marker:
            turn_marker[-1] = new_start if new_start is not None else len(fixed)
        messages = fixed
    return messages


class ContextAssembler:
    def __init__(
        self,
        sessions: SessionStorePort,
        *,
        base_system_prompt: str,
        memory: MemoryPort | None = None,
        compaction: CompactionPort | None = None,
        context_window: int = 128_000,
        compaction_ratio: float = 0.7,
        reserve_tokens: int = 0,
        token_counter: TokenCounter = approx_tokens,
        model: str | None = None,
        builtin_tool_names: Iterable[str] | None = None,
        media_policy: MediaBudgetPolicy | None = None,
    ) -> None:
        if not 0 < compaction_ratio <= 1:
            raise ValueError("compaction_ratio must be in (0, 1]")
        self._sessions = sessions
        self._base = base_system_prompt
        self._memory = memory
        self._compaction = compaction
        self._window = context_window
        self._ratio = compaction_ratio
        self._reserve = reserve_tokens
        self._count = token_counter
        self._model = model
        self._builtin_names = (
            frozenset(builtin_tool_names) if builtin_tool_names is not None else None
        )
        self._media = media_policy or MediaBudgetPolicy()

    @property
    def media_policy(self) -> MediaBudgetPolicy:
        return self._media

    # ------------------------------------------------------------------ prefix
    def render_prefix(
        self,
        auth: AuthContext,
        *,
        memory_snapshot: str,
        skills: Iterable[SkillDefinition] = (),
        tools: Iterable[ToolDefinition] = (),
        memory_from_tree: bool = True,
        prompt_fragments: Iterable[tuple[str, str]] = (),
        hidden_tool_params: Mapping[str, Collection[str]] | None = None,
    ) -> FrozenPrefix:
        parts = [self._base.rstrip()]
        fragments = sorted(
            (pid, text.strip()) for pid, text in prompt_fragments if text and text.strip()
        )
        if fragments:
            parts.append("## Tool guidance\n" + "\n\n".join(text for _, text in fragments))
        digest = effective_skill_digest(auth, skills)
        if digest:
            parts.append(
                "## Available skills (call load_skill to read one)\n"
                + "\n".join(f"- {name}: {desc}" for name, desc in digest)
            )
        agents = sorted(auth.capabilities.domain_agents, key=lambda a: a.name)
        if agents:
            parts.append(
                "## Available domain agents (call_agent)\n"
                + "\n".join(f"- {a.name}: {a.description}" for a in agents)
            )
        if memory_snapshot.strip():
            parts.append(
                f"## User memory (frozen for this session)\n<memory>\n{memory_snapshot.strip()}\n</memory>"
            )
        system_prompt = "\n\n".join(parts)
        hidden_map = hidden_tool_params or {}
        schemas = tuple(
            tool_schema(t, extra_hidden=hidden_map.get(t.name, ()))
            for t in order_tool_definitions(tools, self._builtin_names)
        )
        fingerprint = hashlib.sha256(
            (
                system_prompt + "\x00" + json.dumps(schemas, sort_keys=True, ensure_ascii=False)
            ).encode()
        ).hexdigest()
        return FrozenPrefix(system_prompt, schemas, memory_snapshot, fingerprint, memory_from_tree)

    async def prepare_prefix(
        self,
        auth: AuthContext,
        session_id: str,
        *,
        skills: Iterable[SkillDefinition] = (),
        tools: Iterable[ToolDefinition] = (),
        leaf_id: str | None = None,
        prompt_fragments: Iterable[tuple[str, str]] = (),
        hidden_tool_params: Mapping[str, Collection[str]] | None = None,
        tool_params: Mapping[str, Mapping[str, Any]] | None = None,
        a2a_metadata: Mapping[str, Mapping[str, Any]] | None = None,
        omitted_tool_params: Mapping[str, Collection[str]] | None = None,
    ) -> FrozenPrefix:
        """Freeze the prefix for a turn (memory read from the tree when present)."""
        skill_list = tuple(skills)
        tool_list = tuple(tools)
        path = await self._sessions.get_active_path(auth, session_id, leaf_id)
        snapshot = frozen_memory_from_path(path)
        from_tree = snapshot is not None
        if snapshot is None:
            snapshot = await self._memory.load_session_snapshot(auth) if self._memory else ""
        prefix = self.render_prefix(
            auth,
            memory_snapshot=snapshot,
            skills=skill_list,
            tools=tool_list,
            memory_from_tree=from_tree,
            prompt_fragments=prompt_fragments,
            hidden_tool_params=hidden_tool_params,
        )
        curr_cap = build_capability_snapshot(
            tools=(t.name for t in tool_list),
            agents=(a.name for a in auth.capabilities.domain_agents),
            skills=(name for name, _ in effective_skill_digest(auth, skill_list)),
            tool_params=tool_params,
            a2a_metadata=a2a_metadata,
            omitted_tool_params=omitted_tool_params,
        )
        prev_cap = find_previous_snapshot(path)
        runtime_update = compute_runtime_update(prev_cap, curr_cap)
        return dataclasses.replace(
            prefix, capability_snapshot=curr_cap, runtime_update=runtime_update
        )

    # ------------------------------------------------------------------ assembly
    async def assemble(
        self,
        auth: AuthContext,
        session_id: str,
        prefix: FrozenPrefix,
        *,
        leaf_id: str | None = None,
        allow_tool_calls: bool = True,
        directives: Sequence[str] = (),
    ) -> AssembledContext:
        path = tuple(await self._sessions.get_active_path(auth, session_id, leaf_id))
        projected, comp = project_path(path)
        messages = [LLMMessage(MessageRole.SYSTEM, prefix.system_prompt)]
        pruned: Mapping[str, str] = {}
        if comp is not None:
            summary = str(comp.payload.get(SUMMARY_KEY, ""))
            raw_pruned = comp.payload.get(PRUNED_KEY)
            if isinstance(raw_pruned, Mapping):
                pruned = {str(k): str(v) for k, v in raw_pruned.items()}
            if summary.strip() or not pruned:  # a prune-only checkpoint has no summary
                messages.append(
                    LLMMessage(
                        MessageRole.USER, f"<previous-summary>\n{summary}\n</previous-summary>"
                    )
                )
        marker: list[int] = []
        offset = len(messages)
        messages.extend(nodes_to_messages(projected, pruned, turn_marker=marker))
        seed = _seed_evictions(comp)
        latched = replay_user_image_latches(
            (node_images(n) for n in projected if n.node_type is NodeType.USER),
            self._media,
            seed,
        )
        messages, latched = apply_media_policy(
            messages,
            current_turn_start_idx=offset + (marker[0] if marker else 0),
            policy=self._media,
            latched_evicted_ids=latched,
        )
        append_directives(messages, directives)
        request = LLMRequest(
            messages=tuple(messages),
            tools=prefix.tools if allow_tool_calls else (),
            model=self._model,
            allow_tool_calls=allow_tool_calls,
        )
        estimate, source = self.anchored_estimate(request, path, projected, pruned)
        needs = self._needs_compaction(estimate, projected)
        return AssembledContext(
            request=request,
            prefix=prefix,
            path=path,
            projected=tuple(projected),
            compaction_node=comp,
            token_estimate=estimate,
            leaf_id=path[-1].id if path else None,
            visible_node_ids=frozenset(n.id for n in path),
            visible_branch_ids=frozenset(n.branch_id for n in path if n.branch_id),
            needs_compaction=needs,
            token_estimate_source=source,
            pruned_call_ids=frozenset(pruned),
            evicted_image_ids=frozenset(latched),
        )

    def anchored_estimate(
        self,
        request: LLMRequest,
        path: Sequence[SessionNode],
        projected: Sequence[SessionNode],
        pruned: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:
        """``(tokens, source)``: provider-anchored when a fresh anchor exists, else
        the full heuristic estimate (``source`` is ``"anchored"`` / ``"heuristic"``)."""
        anchor = find_usage_anchor(path, projected)
        if anchor is None:
            return self.estimate_tokens(request), "heuristic"
        index, (prompt, completion) = anchor
        anchor_node = projected[index]
        if completion <= 0:
            completion = self.estimate_node_tokens(anchor_node, pruned)
        trailing = sum(self.estimate_node_tokens(n, pruned) for n in projected[index + 1 :])
        return prompt + completion + trailing, "anchored"

    def estimate_node_tokens(
        self, node: SessionNode, pruned: Mapping[str, str] | None = None
    ) -> int:
        p = node.payload
        if node.node_type is NodeType.TOOL_RESULT:
            stub = (pruned or {}).get(str(p.get("tool_call_id")))
            if isinstance(stub, str):
                return 4 + self._count(stub)
            images = len(node_images(node)) * self._media.image_token_estimate
            return 4 + self._count(str(p.get("content", ""))) + images
        if node.node_type is NodeType.ASSISTANT and is_aborted_assistant(node):
            return 0
        if node.node_type is NodeType.HITL:
            answer = p.get("answer")
            return 4 + self._count(answer) if isinstance(answer, str) else 0
        if node.node_type is NodeType.GUARDRAIL_BLOCKED:
            summary = p.get("context_summary")
            if not (isinstance(summary, str) and summary.strip()):
                return 0
            total = 4 + self._count(summary.strip())
            redacted = p.get("redacted_input")
            if isinstance(redacted, str) and redacted.strip():
                total += 4 + self._count(redacted.strip())
            return total
        if node.node_type not in (NodeType.USER, NodeType.ASSISTANT):
            return 0
        total = 4 + self._count(str(p.get("text", "")))
        if node.node_type is NodeType.USER:
            update = p.get(RUNTIME_UPDATE_KEY)
            if isinstance(update, str) and update.strip():
                total += self._count(update.strip())
            total += len(node_images(node)) * self._media.image_token_estimate
        for c in _tool_calls(p):
            total += self._count(c.tool_name) + self._count(
                json.dumps(dict(c.arguments), default=str)
            )
        return total

    def estimate_tokens(self, request: LLMRequest) -> int:
        total = sum(self._count(json.dumps(t, sort_keys=True)) for t in request.tools)
        for m in request.messages:
            # Golden Rule 3: a fixed estimate per live image, never the encoded size
            total += 4 + self._count(m.content) + len(m.images) * self._media.image_token_estimate
            for c in m.tool_calls:
                total += self._count(c.tool_name) + self._count(
                    json.dumps(dict(c.arguments), default=str)
                )
        return total

    def _needs_compaction(self, estimate: int, projected: Sequence[SessionNode]) -> bool:
        if self._compaction is None:
            return False
        if estimate > self._window * self._ratio:
            return True
        if self._reserve and estimate > self._window - self._reserve:
            return True
        try:
            return bool(self._compaction.should_compact(projected, self._window))
        except Exception:  # a buggy policy must not break the turn
            logger.exception("CompactionPort.should_compact failed")
            return False

    # ------------------------------------------------------------------ compaction
    async def compact(
        self, auth: AuthContext, session_id: str, ctx: AssembledContext
    ) -> SessionNode | None:
        """Ask ``CompactionPort`` for a summary and append it non-destructively.

        The refreshed memory snapshot is stored in the node's ``frozen_context``
        so the next prefix picks it up. Returns ``None`` if compaction is not
        configured, the port fails, or the proposed cut is illegal (e.g. it lands on
        a tool_result).
        """
        if self._compaction is None or not ctx.path:
            return None
        previous = (
            str(ctx.compaction_node.payload.get(SUMMARY_KEY, "")) if ctx.compaction_node else None
        )
        try:
            proposed = await self._compaction.compact(
                auth, session_id, ctx.path, previous_summary=previous
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # spec §6.3.4: a failed compaction never breaks the turn
            logger.exception("compaction failed; continuing with the uncompacted context")
            return None
        if proposed.node_type is not NodeType.COMPACTION or SUMMARY_KEY not in proposed.payload:
            logger.error("CompactionPort returned a non-compaction node; ignored")
            return None
        by_id = {n.id: n for n in ctx.path}
        if proposed.first_kept_id is not None:
            kept = by_id.get(proposed.first_kept_id)
            if kept is None or kept.node_type is NodeType.TOOL_RESULT:
                logger.error("illegal compaction cut point %s; ignored", proposed.first_kept_id)
                return None
        snapshot = ctx.prefix.memory_snapshot
        if self._memory:
            try:
                snapshot = await self._memory.load_session_snapshot(auth)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "memory snapshot load failed during compaction; reusing existing snapshot"
                )
        payload = {**dict(proposed.payload), FROZEN_CONTEXT_KEY: {"memory_snapshot": snapshot}}
        if ctx.evicted_image_ids:
            # latches survive the compaction boundary (never flip-flop back in)
            payload[EVICTED_IMAGE_IDS_KEY] = sorted(ctx.evicted_image_ids)
        node = dataclasses.replace(
            proposed, session_id=session_id, parent_id=ctx.leaf_id, payload=payload
        )
        try:
            return await self._sessions.append_node(auth, node)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("failed to persist compaction node; continuing uncompacted")
            return None


def find_usage_anchor(
    path: Sequence[SessionNode], projected: Sequence[SessionNode]
) -> tuple[int, tuple[int, int]] | None:
    """Index (in ``projected``) + usage of the newest trustworthy usage anchor.

    Stale-usage guard: the anchor must be an ASSISTANT node positioned strictly after
    the latest COMPACTION node on the path; usage reported before a compaction
    measured the old, larger context and must never be reused.
    """
    last_comp = max(
        (i for i, n in enumerate(path) if n.node_type is NodeType.COMPACTION), default=-1
    )
    after_comp = {n.id for n in path[last_comp + 1 :]}
    for i in range(len(projected) - 1, -1, -1):
        node = projected[i]
        if node.node_type is not NodeType.ASSISTANT or node.id not in after_comp:
            continue
        if is_aborted_assistant(node):
            continue
        usage = reported_usage(node)
        if usage is not None:
            return i, usage
    return None


def _seed_evictions(comp: SessionNode | None) -> set[str]:
    if comp is None:
        return set()
    raw = comp.payload.get(EVICTED_IMAGE_IDS_KEY)
    if not isinstance(raw, list | tuple):
        return set()
    return {v for v in raw if isinstance(v, str)}


def frozen_memory_from_path(path: Sequence[SessionNode]) -> str | None:
    for node in reversed(path):
        frozen = node.payload.get(FROZEN_CONTEXT_KEY)
        if isinstance(frozen, Mapping) and isinstance(frozen.get("memory_snapshot"), str):
            return frozen["memory_snapshot"]
    return None
