"""TurnOrchestrator: the single-turn lifecycle (spec §4, §5.2, §5.3, §6).

::

    acquire session (optimistic lock: idle → running)
    PRE_RUN hooks ── short-circuit ──▶ append guardrail_blocked node, DONE(blocked)
    attachment readiness wait (document ingestion)
    crash-recovery check: close out any interrupted turn from its checkpoint
    freeze prefix (system prompt + skills + agents + memory snapshot + tools)
    append user node, checkpoint ① turn_started
    loop:
        PRE_TURN hooks
        inject queued next_iter / force_steer inputs (iteration boundary)
        assemble context (projection, compaction if over budget)
        LLM stream → THINKING / TEXT_DELTA events          ◀─┐ force_steer / cancel
        tool calls? append assistant node, checkpoint ② awaiting_tools    │ signals
                    dispatch (Pre/AfterTool hooks, dedup, truncation)  ◀─┘ interrupt
                    append each tool_result + cumulative checkpoint
                    checkpoint ③ tools_completed; ask_user → WAITING_HITL
        else:  queued next_iter input? → keep iterating in the same turn
               POST_TURN hooks (citations) → final node, checkpoint ④ final_response
    DONE event; async memory consolidation; ON_ERROR(kind=finally)
    after_turn queue items chain into new turns

Errors run ON_ERROR(kind=error) and close the checkpoint; cancellation runs
ON_ERROR(kind=cancel). Completed tools are never re-run on recovery; in-flight
ones receive a synthetic "interrupted" result.

Resilience shields (v0.2.0, see ``application/resilience.py``):

* tool calls from a ``finish_reason == length`` response are never executed (their
  arguments may be cut off); malformed-JSON and empty-name calls are rejected/dropped;
* a context-overflow error triggers ONE compact-and-retry per turn (never for OOM);
* a text answer cut by ``length`` is continued up to twice (reasoning that exhausted
  the budget steps down to ``reasoning_effort='low'``);
* hitting ``max_iterations`` performs one wrap-up call with ``tool_choice='none'``
  and the tool schemas unchanged (KV-cache friendly) instead of a hard stop;
* :class:`RunawayStreamWatch` aborts verbatim repetition loops mid-stream;
* :class:`LoopGuardrailController` blocks identical failing retries and A→B→A→B cycles;
* real token usage is persisted on assistant nodes and reported in ``DONE``;
* error messages are secret-redacted before reaching the SSE stream.

Per-turn plan (v0.2.1, spec §18): ``run_turn(client_options=...)`` hands the UI options
to PRE_RUN hooks; a consumer ``TurnPlanner`` hook may answer with
``HookResult.modify(turn_plan=TurnPlan(...))``. The plan is clamped ONCE
(``TurnPlan.clamp``) and the narrowed ``AuthContext`` is used for the prefix, tools and
execution. The plan's generic knobs are enforced here: hidden tools / agents / plugins
(their hooks and prompt fragments included), iteration cap, model override, reasoning
effort, first-iteration ``tool_choice``, tail-only directives, namespaced ``tool_params`` /
``a2a_metadata`` and ``require_hitl_tools`` (the call is suspended for human approval
before it runs). The plan is persisted in checkpoints so HITL resumes keep it, and its
audit summary is reported in ``DONE``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from agent_harness.application.attachments import describe_attachment, load_upload_meta
from agent_harness.application.context_assembler import (
    FROZEN_CONTEXT_KEY,
    AssembledContext,
    ContextAssembler,
    FrozenPrefix,
)
from agent_harness.application.hook_bus import HookBus, HookPoint
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.application.resilience import (
    REPETITION_LOOP_INTERRUPTED,
    ErrorClassifier,
    FailoverReason,
    LoopGuardrailController,
    RunawayStreamWatch,
    redact_secrets,
)
from agent_harness.application.runtime_delta import CAPABILITY_SNAPSHOT_KEY, RUNTIME_UPDATE_KEY
from agent_harness.application.tool_dispatcher import (
    SKIPPED_FOR_HITL,
    DispatchResult,
    ReadDedupIndex,
    ToolDispatcher,
    ToolInvocationContext,
    find_identity_args,
)
from agent_harness.domain.artifact import AttachmentStatus
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import (
    ConcurrencyConflictError,
    HarnessError,
    HookExecutionError,
    InvalidStateTransitionError,
    NotFoundError,
    ValidationError,
)
from agent_harness.domain.events import (
    ControlSignal,
    ControlSignalType,
    StreamEvent,
    StreamEventType,
)
from agent_harness.domain.llm import (
    IMAGE_REFS_KEY,
    MALFORMED_ERROR_KEY,
    FinishReason,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MessageRole,
    is_malformed_arguments,
)
from agent_harness.domain.pending_queue import PendingStatus
from agent_harness.domain.runtime import RunMode
from agent_harness.domain.session import (
    INTERRUPTED_TOOL_MESSAGE,
    CheckpointPhase,
    NodeType,
    SessionNode,
    ToolCallRecord,
    ToolResultRecord,
    TurnCheckpoint,
    TurnStatus,
)
from agent_harness.domain.skill import SkillDefinition
from agent_harness.domain.turn_plan import EMPTY_TURN_PLAN, TurnPlan
from agent_harness.ports.context import MemoryPort
from agent_harness.ports.execution import DocumentIngestionPort
from agent_harness.ports.llm import LLMEnginePort
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import ArtifactStorePort, SessionStorePort

logger = logging.getLogger(__name__)

MAX_HITL_ANSWER_CHARS = 10_000
CANCELLED_TEXT = "[Turn cancelled by the user]"
LENGTH_NOTICE = "\n\n[Response truncated: the model reached its output limit.]"
TRUNCATED_TOOL_CALL_MESSAGE = (
    "ERROR: this tool call was NOT executed. Your previous response hit the output token "
    "limit (finish_reason=length), so its tool arguments may be incomplete. Reissue the "
    "call with complete arguments; keep them shorter (e.g. split large writes into parts)."
)
MALFORMED_TOOL_CALL_MESSAGE = (
    "ERROR: this tool call was NOT executed because its arguments were not a valid JSON "
    "object ({error}). Reissue the call with arguments as one well-formed JSON object "
    "matching the tool schema."
)
CONTINUE_PROMPT = (
    "[System: your previous message was cut off by the output limit. Continue exactly "
    "where it stopped. Do not repeat anything already written.]"
)
WRAP_UP_PROMPT = (
    "[System: you have reached the maximum number of tool iterations for this turn. Do "
    "NOT call any more tools. Write your final answer now: summarise what you found and "
    "did, what remains unfinished, and the concrete next steps.]"
)
MAX_ITERATIONS_TEXT = "[Stopped: reached the maximum of {n} iterations]"
HITL_REJECTED_TEMPLATE = (
    "ERROR: the user REJECTED this action. Feedback: {feedback}. Do not repeat the rejected "
    "action; revise your approach based on the feedback."
)
HITL_CANCELLED_ANSWER = "[The user cancelled this request]"
TOOLS_FORBIDDEN_MESSAGE = (
    "ERROR: this tool call was NOT executed: tools are disabled for this step. Answer the "
    "user directly in text."
)
APPROVAL_QUESTION = "Approve running {tools}?"
APPROVAL_OPTIONS = ("approve", "reject")
APPROVE_WORDS = frozenset(
    {"approve", "approved", "yes", "y", "ok", "okay", "allow", "run", "同意", "核准", "是", "確認"}
)
CANCEL_WORDS = frozenset({"cancel", "abort", "stop", "取消"})
TURN_PLAN_KEY = "turn_plan"
CLIENT_OPTIONS_KEY = "client_options"
#: checkpoint ``extra`` keys (per-turn state that must survive HITL / crash resume)
ATTACHMENT_BRANCHES_KEY = "attachment_branch_ids"
DISPATCHED_CALLS_KEY = "dispatched_call_ids"
MAX_CLIENT_OPTIONS_BYTES = 16 * 1024

SkillsProvider = Callable[[AuthContext], Awaitable[Sequence[SkillDefinition]]]
#: ``(auth, *, visible_tools, disabled_plugins) -> [(plugin_id, fragment), ...]``
#: (``PluginLoader.prompt_fragments`` satisfies it).
PromptFragmentProvider = Callable[..., Sequence[tuple[str, str]]]


def validate_client_options(
    value: Mapping[str, Any] | None, *, max_bytes: int = MAX_CLIENT_OPTIONS_BYTES
) -> dict[str, Any]:
    """Normalise opaque UI options: a small JSON object without identity fields."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValidationError("client_options must be an object")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError("client_options must be JSON-serialisable") from exc
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValidationError(f"client_options exceeds {max_bytes} bytes")
    if find_identity_args(value):
        raise ValidationError("client_options must not contain identity fields")
    return json.loads(encoded)


class HitlDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    CANCEL = "cancel"


class TurnOutcome(StrEnum):
    COMPLETED = "completed"
    SILENT_COMPLETE = "silent_complete"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    FAILED = "failed"
    WAITING_HITL = "waiting_hitl"
    MAX_ITERATIONS = "max_iterations"


@dataclass(frozen=True, slots=True)
class TurnResult:
    turn_id: str
    session_id: str
    outcome: TurnOutcome
    final_text: str = ""
    iterations: int = 0
    error: str | None = None
    recovered_turn_id: str | None = None
    follow_ups: tuple[TurnResult, ...] = ()
    #: exception class name when ``outcome is FAILED`` (e.g. ``"AuthenticationError"``),
    #: so callers can react to the failure kind without parsing ``error``
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class OrchestratorConfig:
    max_iterations: int = 25
    attachment_wait_seconds: float = 30.0
    max_chained_turns: int = 5
    max_length_continuations: int = 2
    soft_landing: bool = True
    detect_runaway_streams: bool = True
    loop_guardrail_threshold: int = 3
    #: allow-list for ``TurnPlan.model_override`` (``None`` = any model the engine accepts)
    allowed_models: frozenset[str] | None = None
    max_client_options_bytes: int = MAX_CLIENT_OPTIONS_BYTES


@dataclass(frozen=True, slots=True)
class _PendingApproval:
    call_ids: tuple[str, ...]
    node_id: str
    decision: HitlDecision
    feedback: str


@dataclass(slots=True)
class _TurnState:
    auth: AuthContext
    session_id: str
    turn_id: str
    user_query: str
    prefix: FrozenPrefix
    leaf_id: str | None
    iteration: int = 0
    calls: list[ToolCallRecord] = field(default_factory=list)
    results: list[ToolResultRecord] = field(default_factory=list)
    consumed: list[str] = field(default_factory=list)
    phase: CheckpointPhase = CheckpointPhase.TURN_STARTED
    watcher: _ControlWatcher | None = None
    attachment_branch_ids: set[str] = field(default_factory=set)
    overflow_recovered: bool = False
    hitl_cancel: bool = False
    guard: LoopGuardrailController = field(default_factory=LoopGuardrailController)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0
    plan: TurnPlan = EMPTY_TURN_PLAN
    max_iterations: int = 25
    approval: _PendingApproval | None = None
    run_mode: RunMode = RunMode.INTERACTIVE
    trigger_source: str = "ui"
    timer_id: str | None = None
    #: call ids a previous driver of this turn already dispatched (restored from the
    #: checkpoint); the dispatcher never re-executes ``NON_IDEMPOTENT_WRITE`` ones
    prior_dispatched_call_ids: frozenset[str] = frozenset()
    #: call ids THIS driver is dispatching (journaled while phase is AWAITING_TOOLS)
    dispatching: tuple[str, ...] = ()

    def account(self, usage: LLMUsage | None) -> None:
        if usage is None:
            return
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.cached_prompt_tokens += usage.cached_prompt_tokens

    def usage_totals(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
        }


class _ControlWatcher:
    """Pumps control signals for one session into a local queue."""

    def __init__(self, signals: AsyncIterator[ControlSignal], turn_id: str) -> None:
        self._signals = signals
        self._turn_id = turn_id
        self._queue: asyncio.Queue[ControlSignal] = asyncio.Queue()
        self._task = asyncio.ensure_future(self._pump())

    async def _pump(self) -> None:
        try:
            async for sig in self._signals:
                if sig.signal_type not in (ControlSignalType.CANCEL, ControlSignalType.FORCE_STEER):
                    continue
                if sig.turn_id is not None and sig.turn_id != self._turn_id:
                    continue
                self._queue.put_nowait(sig)
        except asyncio.CancelledError:
            raise
        except Exception:  # bus outage: steering degrades to iteration-boundary injection
            logger.exception("control signal subscription failed")

    async def next(self) -> ControlSignal:
        return await self._queue.get()

    def push_back(self, sig: ControlSignal) -> None:
        self._queue.put_nowait(sig)

    async def close(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        aclose = getattr(self._signals, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()


class TurnOrchestrator:
    def __init__(
        self,
        *,
        sessions: SessionStorePort,
        queue: PendingQueueManager,
        assembler: ContextAssembler,
        dispatcher: ToolDispatcher,
        llm: LLMEnginePort,
        bus: RealtimeBusPort,
        hooks: HookBus,
        memory: MemoryPort | None = None,
        artifacts: ArtifactStorePort | None = None,
        ingestion: DocumentIngestionPort | None = None,
        skills_provider: SkillsProvider | None = None,
        config: OrchestratorConfig | None = None,
        prompt_fragments: PromptFragmentProvider | None = None,
    ) -> None:
        self._sessions = sessions
        self._queue = queue
        self._assembler = assembler
        self._dispatcher = dispatcher
        self._llm = llm
        self._bus = bus
        self._hooks = hooks
        self._memory = memory
        self._artifacts = artifacts
        self._ingestion = ingestion
        self._skills_provider = skills_provider
        self._prompt_fragments = prompt_fragments
        self._cfg = config or OrchestratorConfig()
        self._classifier = ErrorClassifier()
        self._background: set[asyncio.Task[Any]] = set()

    # ================================================================== public API
    async def run_turn(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        attachment_ids: Sequence[str] = (),
        parent_node_id: str | None = None,
        turn_id: str | None = None,
        recover_interrupted: bool = False,
        client_options: Mapping[str, Any] | None = None,
        fork_from_root: bool = False,
        run_mode: RunMode = RunMode.INTERACTIVE,
        trigger_source: str = "ui",
        timer_id: str | None = None,
    ) -> TurnResult:
        """Run one turn (plus any ``after_turn`` follow-ups) to completion.

        ``parent_node_id=None`` appends to the session's active leaf; ``fork_from_root``
        instead starts a brand-new root node (``parent_id=None``) on a fresh branch —
        used to edit the very first user message while the original tree stays intact.

        ``client_options`` are opaque UI options handed to PRE_RUN hooks (a consumer
        ``TurnPlanner`` turns them into a :class:`TurnPlan`); the core never reads them.
        """
        options = validate_client_options(
            client_options, max_bytes=self._cfg.max_client_options_bytes
        )
        mode = run_mode if isinstance(run_mode, RunMode) else RunMode(run_mode)
        result = await self._run_single(
            auth,
            session_id,
            content,
            attachment_ids=attachment_ids,
            parent_node_id=parent_node_id,
            turn_id=turn_id or new_id(),
            recover_interrupted=recover_interrupted,
            client_options=options,
            fork_from_root=fork_from_root,
            run_mode=mode,
            trigger_source=trigger_source,
            timer_id=timer_id,
        )
        if result.outcome not in (TurnOutcome.COMPLETED, TurnOutcome.SILENT_COMPLETE):
            return result
        follow_ups: list[TurnResult] = []
        last = result
        for _ in range(self._cfg.max_chained_turns):
            items = await self._queue.take_after_turn(auth, session_id, last.turn_id)
            if not items:
                break
            for item in items:
                follow_id = new_id()
                try:
                    last = await self._run_single(
                        auth,
                        session_id,
                        item.content,
                        attachment_ids=item.attachment_ids,
                        parent_node_id=None,
                        turn_id=follow_id,
                        recover_interrupted=False,
                        client_options=options,
                        run_mode=mode,
                        trigger_source=trigger_source,
                        timer_id=timer_id,
                    )
                except HarnessError as exc:
                    # the parent turn already completed: never lose its result
                    logger.warning("after_turn follow-up %s failed: %s", follow_id, exc)
                    last = TurnResult(
                        follow_id,
                        session_id,
                        TurnOutcome.FAILED,
                        error=_public_message(exc),
                        error_type=type(exc).__name__,
                    )
                follow_ups.append(last)
                if last.outcome is not TurnOutcome.COMPLETED:
                    break
            if last.outcome is not TurnOutcome.COMPLETED:
                break
        if not follow_ups:
            return result
        return replace(result, follow_ups=tuple(follow_ups))

    async def resume_turn(self, auth: AuthContext, session_id: str) -> TurnResult | None:
        """Continue a turn interrupted by a crash (another pod or the user re-attaching)."""
        session = await self._sessions.get_session(auth, session_id)
        latest = await self._sessions.get_latest_checkpoint(auth, session_id)
        if latest is None or not latest.needs_recovery or latest.extra.get("awaiting_hitl"):
            return None
        if session.active_turn_id not in (None, latest.turn_id):
            # a different (live) turn owns the session: never start a second driver
            raise ConcurrencyConflictError(
                f"session is owned by another turn ({session.active_turn_id})"
            )
        await self._sessions.update_session_status(
            auth,
            session_id,
            TurnStatus.RUNNING,
            active_turn_id=latest.turn_id,
            expected_revision=session.revision,
        )
        try:
            settled = await self._settle_interrupted(auth, latest)
            st = await self._restore_state(auth, settled)
        except BaseException:
            await self._release(auth, session_id, owner=latest.turn_id)
            raise
        return await self._drive(st, recovered_turn_id=latest.turn_id)

    async def submit_hitl_response(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        answer: str = "",
        *,
        decision: HitlDecision | str | None = None,
    ) -> TurnResult:
        """Resume a turn waiting on the user.

        * ``approve`` (also the default when ``decision`` is ``None``): ``answer`` is the
          user's reply;
        * ``reject``: ``answer`` is optional feedback; the model receives a corrective
          error and the turn keeps running so it can change course;
        * ``cancel``: the turn ends as cancelled.

        An explicit ``decision`` is authoritative; only when it is ``None`` does a tool
        approval fall back to parsing ``answer`` (approve / cancel words).
        """
        try:
            choice = HitlDecision(decision) if decision is not None else HitlDecision.APPROVE
        except ValueError as exc:
            raise ValidationError(f"unknown HITL decision {decision!r}") from exc
        if not isinstance(answer, str) or len(answer) > MAX_HITL_ANSWER_CHARS:
            raise ValidationError("HITL answer must be a non-empty string")
        session = await self._sessions.get_session(auth, session_id)
        if session.status is not TurnStatus.WAITING_HITL or session.active_turn_id != turn_id:
            raise InvalidStateTransitionError("this turn is not waiting for user input")
        ckpt = await self._sessions.get_checkpoint(auth, turn_id)
        awaiting = ckpt.extra.get("awaiting_hitl")
        if ckpt.session_id != session_id or not awaiting:
            raise InvalidStateTransitionError("this turn is not waiting for user input")
        approval_ids = ckpt.extra.get("pending_approval")
        # an ask_user reply needs text; an explicit approve button on a tool approval doesn't
        explicit_approval = decision is not None and bool(approval_ids)
        if choice is HitlDecision.APPROVE and not answer.strip() and not explicit_approval:
            raise ValidationError("HITL answer must be a non-empty string")
        await self._sessions.update_session_status(
            auth,
            session_id,
            TurnStatus.RUNNING,
            active_turn_id=turn_id,
            expected_revision=session.revision,
        )
        if approval_ids:
            return await self._resume_approval(
                auth, session, ckpt, answer, choice, explicit=decision is not None
            )
        try:
            payload: dict[str, Any] = {
                "answer": answer,
                "tool_call_id": awaiting,
                "turn_id": turn_id,
            }
            if choice is HitlDecision.REJECT:
                feedback = answer.strip() or "(no feedback given)"
                payload.update(
                    answer=HITL_REJECTED_TEMPLATE.format(feedback=feedback),
                    feedback=answer,
                    decision=choice.value,
                    is_error=True,
                )
            elif choice is HitlDecision.CANCEL:
                payload.update(answer=HITL_CANCELLED_ANSWER, decision=choice.value)
            node = await self._append(
                auth, session_id, session.active_leaf_id, NodeType.HITL, payload
            )
            st = await self._restore_state(auth, ckpt)
            st.leaf_id = node.id
            st.hitl_cancel = choice is HitlDecision.CANCEL
        except BaseException:
            await self._release(
                auth, session_id, status=TurnStatus.WAITING_HITL, turn_id=turn_id, owner=turn_id
            )
            raise
        return await self._drive(st)

    async def _resume_approval(
        self,
        auth: AuthContext,
        session: Any,
        ckpt: TurnCheckpoint,
        answer: str,
        choice: HitlDecision,
        *,
        explicit: bool = False,
    ) -> TurnResult:
        """Resume a turn suspended by ``TurnPlan.require_hitl_tools`` (tool approval).

        An ``explicit`` decision (approve / reject / cancel button) is honoured as is.
        Otherwise fail-safe parsing: free text approves only if it is an explicit
        approval word; cancel words cancel; anything else rejects with the text as feedback.
        """
        if choice is HitlDecision.APPROVE and not explicit:
            word = answer.strip().lower()
            if word in CANCEL_WORDS:
                choice = HitlDecision.CANCEL
            elif word not in APPROVE_WORDS:
                choice = HitlDecision.REJECT
        session_id, turn_id = ckpt.session_id, ckpt.turn_id
        try:
            # no "answer" key: the approval node is never projected between the
            # assistant's tool calls and their results (tool pairing stays valid)
            node = await self._append(
                auth,
                session_id,
                session.active_leaf_id,
                NodeType.HITL,
                {
                    "tool_call_id": ckpt.extra.get("awaiting_hitl"),
                    "turn_id": turn_id,
                    "approval": True,
                    "decision": choice.value,
                    "feedback": answer,
                },
            )
            st = await self._restore_state(auth, ckpt)
            st.leaf_id = node.id
            st.iteration = ckpt.iteration  # the approved calls close the SAME iteration
            st.approval = _PendingApproval(
                tuple(str(i) for i in ckpt.extra.get("pending_approval") or ()),
                str(ckpt.extra.get("approval_node_id") or ""),
                choice,
                answer,
            )
        except BaseException:
            await self._release(
                auth, session_id, status=TurnStatus.WAITING_HITL, turn_id=turn_id, owner=turn_id
            )
            raise
        return await self._drive(st)

    async def drain_background(self) -> None:
        """Await background work (memory consolidation) — for shutdown and tests."""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    # ================================================================== turn setup
    async def _run_single(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        attachment_ids: Sequence[str],
        parent_node_id: str | None,
        turn_id: str,
        recover_interrupted: bool,
        client_options: Mapping[str, Any] | None = None,
        fork_from_root: bool = False,
        run_mode: RunMode = RunMode.INTERACTIVE,
        trigger_source: str = "ui",
        timer_id: str | None = None,
    ) -> TurnResult:
        if not isinstance(content, str) or not content.strip():
            raise ValidationError("turn content must be non-empty")
        if fork_from_root and parent_node_id is not None:
            raise ValidationError("fork_from_root and parent_node_id are mutually exclusive")
        session = await self._sessions.get_session(auth, session_id)
        if session.status is not TurnStatus.IDLE and not recover_interrupted:
            raise ConcurrencyConflictError(f"session already has an active turn ({session.status})")
        await self._sessions.update_session_status(
            auth,
            session_id,
            TurnStatus.RUNNING,
            active_turn_id=turn_id,
            expected_revision=session.revision,
        )
        # explicit parent > new root (first-message edit) > append to the active leaf
        parent: str | None
        if parent_node_id is not None:
            parent = parent_node_id
        elif fork_from_root:
            parent = None
        else:
            parent = session.active_leaf_id
        try:
            if parent_node_id is not None:
                await self._sessions.get_node(auth, session_id, parent_node_id)

            # ---- Layer 1: PRE_RUN (guardrails, AAA, attachment checks)
            pre = await self._hooks.dispatch(
                HookPoint.PRE_RUN,
                auth,
                payload={
                    "text": content,
                    "attachment_ids": list(attachment_ids),
                    CLIENT_OPTIONS_KEY: dict(client_options or {}),
                    "run_mode": run_mode.value,
                    "trigger_source": trigger_source,
                    "timer_id": timer_id,
                },
                session_id=session_id,
                turn_id=turn_id,
            )
            if pre.short_circuited:
                return await self._blocked(
                    auth,
                    session_id,
                    turn_id,
                    parent,
                    content,
                    pre.reason,
                    pre.short_circuit_by,
                    context_summary=pre.context_summary,
                    redacted_input=pre.redacted_input,
                    trigger=_trigger_audit(run_mode, trigger_source, timer_id, compact=True),
                )
            text = pre.payload.get("text", content)
            if not isinstance(text, str) or not text.strip():
                raise ValidationError("a PRE_RUN hook produced empty input")
            try:
                raw_plan = TurnPlan.coerce(pre.payload.get(TURN_PLAN_KEY))
            except ValidationError as exc:  # fail closed: never run with a half-read plan
                raise ValidationError(
                    f"a PRE_RUN hook produced an invalid turn_plan: {exc}"
                ) from exc
            plan, auth = self._clamp(raw_plan, auth)

            notes, attachment_branches, image_refs = await self._await_attachments(
                auth, session_id, turn_id, attachment_ids
            )

            # ---- crash recovery: close out an interrupted earlier turn
            recovered: str | None = None
            latest = await self._sessions.get_latest_checkpoint(auth, session_id)
            if latest is not None and latest.needs_recovery and latest.turn_id != turn_id:
                await self._close_interrupted(auth, latest)
                recovered = latest.turn_id
                parent = (
                    (await self._sessions.get_session(auth, session_id)).active_leaf_id
                    if parent_node_id is None and not fork_from_root
                    else parent
                )

            prefix = await self._prepare_prefix(auth, session_id, parent, plan, run_mode=run_mode)
            payload: dict[str, Any] = {
                "text": text + "".join(f"\n\n[{n}]" for n in notes),
                "attachment_ids": list(attachment_ids),
                "turn_id": turn_id,
            }
            if image_refs:
                payload[IMAGE_REFS_KEY] = image_refs  # byte-free refs, never base64
            if not prefix.memory_from_tree:
                payload[FROZEN_CONTEXT_KEY] = prefix.frozen_context()
            if prefix.capability_snapshot is not None:
                payload[CAPABILITY_SNAPSHOT_KEY] = prefix.capability_snapshot.to_dict()
            if prefix.runtime_update:
                payload[RUNTIME_UPDATE_KEY] = prefix.runtime_update
            user_node = await self._append(auth, session_id, parent, NodeType.USER, payload)
            st = _TurnState(
                auth,
                session_id,
                turn_id,
                text,
                prefix,
                user_node.id,
                attachment_branch_ids=attachment_branches,
                plan=plan,
                max_iterations=plan.max_iterations or self._cfg.max_iterations,
                run_mode=run_mode,
                trigger_source=trigger_source,
                timer_id=timer_id,
            )
            await self._save(st, CheckpointPhase.TURN_STARTED)
        except BaseException as exc:
            await self._release(auth, session_id, owner=turn_id)
            if isinstance(exc, Exception):
                await self._on_error(auth, session_id, turn_id, "error", exc)
            raise
        return await self._drive(st, recovered_turn_id=recovered)

    async def _blocked(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        parent: str | None,
        content: str,
        reason: str,
        hook: str | None,
        *,
        context_summary: str | None = None,
        redacted_input: str | None = None,
        trigger: Mapping[str, Any] | None = None,
    ) -> TurnResult:
        try:
            node_payload: dict[str, Any] = {
                "reason": reason,
                "blocked_by": hook,
                "blocked_input": content,
                "turn_id": turn_id,
            }
            if context_summary is not None:
                node_payload["context_summary"] = context_summary
            if redacted_input is not None:
                node_payload["redacted_input"] = redacted_input
            await self._append(
                auth,
                session_id,
                parent,
                NodeType.GUARDRAIL_BLOCKED,
                node_payload,
            )
            await self._emit(
                auth,
                session_id,
                turn_id,
                StreamEventType.DONE,
                {"outcome": TurnOutcome.BLOCKED.value, "reason": reason, **(trigger or {})},
            )
        finally:
            await self._release(auth, session_id, owner=turn_id)
            await self._finally(auth, session_id, turn_id, TurnOutcome.BLOCKED)
        return TurnResult(turn_id, session_id, TurnOutcome.BLOCKED, final_text=reason)

    async def _await_attachments(
        self, auth: AuthContext, session_id: str, turn_id: str, ids: Sequence[str]
    ) -> tuple[list[str], set[str], list[dict[str, Any]]]:
        notes: list[str] = []
        branches: set[str] = set()
        image_refs: list[dict[str, Any]] = []
        if not ids or self._artifacts is None:
            return notes, branches, image_refs
        for aid in ids:
            ref = await self._artifacts.get_ref(auth, aid)
            if ref.session_id != session_id or ref.user_id != auth.user_id:
                raise NotFoundError(aid)
            if ref.ingest_status in (AttachmentStatus.UPLOADING, AttachmentStatus.PROCESSING):
                await self._emit(
                    auth,
                    session_id,
                    turn_id,
                    StreamEventType.TOOL_STATUS,
                    {
                        "status": "waiting_attachment",
                        "artifact_id": aid,
                        "virtual_path": ref.virtual_path,
                    },
                )
                if self._ingestion is not None:
                    await self._ingestion.wait_ready(
                        auth, aid, timeout_seconds=self._cfg.attachment_wait_seconds
                    )
                ref = await self._artifacts.get_ref(auth, aid)
            if ref.ingest_status is AttachmentStatus.READY:
                note, image = describe_attachment(
                    ref, await load_upload_meta(self._artifacts, auth, ref)
                )
                notes.append(note)
                if image is not None:
                    image_refs.append(image.to_ref())
                if ref.branch_id:
                    branches.add(ref.branch_id)
            elif ref.ingest_status is AttachmentStatus.FAILED:
                notes.append(f"Attachment {ref.virtual_path} could not be processed")
            else:
                notes.append(f"Attachment {ref.virtual_path} is still being processed")
        return notes, branches, image_refs

    async def _injected_attachments(
        self, auth: AuthContext, session_id: str, ids: Sequence[str]
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Notes + image refs for attachments of mid-turn injected input (no waiting)."""
        notes: list[str] = []
        image_refs: list[dict[str, Any]] = []
        if not ids or self._artifacts is None:
            return notes, image_refs
        for aid in ids:
            try:
                ref = await self._artifacts.get_ref(auth, aid)
            except NotFoundError:
                continue
            if ref.session_id != session_id or ref.user_id != auth.user_id:
                continue
            if ref.ingest_status is not AttachmentStatus.READY:
                notes.append(f"Attachment {ref.virtual_path} is still being processed")
                continue
            note, image = describe_attachment(
                ref, await load_upload_meta(self._artifacts, auth, ref)
            )
            notes.append(note)
            if image is not None:
                image_refs.append(image.to_ref())
        return notes, image_refs

    def _clamp(self, plan: TurnPlan | None, auth: AuthContext) -> tuple[TurnPlan, AuthContext]:
        if plan is None or plan.is_empty:
            return EMPTY_TURN_PLAN, auth
        return plan.clamp(
            auth,
            hard_max_iterations=self._cfg.max_iterations,
            allowed_models=self._cfg.allowed_models,
        )

    async def _prepare_prefix(
        self,
        auth: AuthContext,
        session_id: str,
        leaf: str | None,
        plan: TurnPlan = EMPTY_TURN_PLAN,
        *,
        run_mode: RunMode = RunMode.INTERACTIVE,
    ) -> FrozenPrefix:
        skills: Sequence[SkillDefinition] = ()
        if self._skills_provider is not None:
            skills = await self._skills_provider(auth)
        enabled = self._dispatcher.registry.enabled_tools(
            auth,
            disabled_tools=plan.disabled_tools,
            disabled_plugins=plan.disabled_plugins,
            run_mode=run_mode.value,
        )
        fragments: Sequence[tuple[str, str]] = ()
        if self._prompt_fragments is not None:
            fragments = self._prompt_fragments(
                auth,
                visible_tools=frozenset(t.name for t in enabled),
                disabled_plugins=plan.disabled_plugins,
            )
        hidden_tool_params = {
            t.name: frozenset(plan.params_for_tool(t.name))
            for t in enabled
            if plan.params_for_tool(t.name)
        }
        omitted_tool_params = {
            t.name: t.definition.omitted_params for t in enabled if t.definition.omitted_params
        }
        return await self._assembler.prepare_prefix(
            auth,
            session_id,
            skills=skills,
            tools=[t.definition for t in enabled],
            leaf_id=leaf,
            prompt_fragments=fragments,
            hidden_tool_params=hidden_tool_params,
            tool_params=plan.tool_params,
            a2a_metadata=plan.a2a_metadata,
            omitted_tool_params=omitted_tool_params,
        )

    async def _restore_state(self, auth: AuthContext, ckpt: TurnCheckpoint) -> _TurnState:
        session = await self._sessions.get_session(auth, ckpt.session_id)
        stored = ckpt.extra.get(TURN_PLAN_KEY)
        plan, auth = self._clamp(TurnPlan.coerce(stored) if stored else None, auth)
        run_mode, trigger_source, timer_id = _restore_trigger(ckpt.extra)
        prefix = await self._prepare_prefix(
            auth, ckpt.session_id, session.active_leaf_id, plan, run_mode=run_mode
        )
        return _TurnState(
            auth=auth,
            session_id=ckpt.session_id,
            turn_id=ckpt.turn_id,
            user_query=str(ckpt.extra.get("user_query", "")),
            prefix=prefix,
            leaf_id=session.active_leaf_id,
            # a TURN_STARTED checkpoint means iteration ``ckpt.iteration`` never ran yet
            iteration=(
                ckpt.iteration if ckpt.phase is CheckpointPhase.TURN_STARTED else ckpt.iteration + 1
            ),
            calls=list(ckpt.pending_tool_calls),
            results=list(ckpt.completed_tool_results),
            consumed=list(ckpt.consumed_queue_ids),
            phase=ckpt.phase,
            plan=plan,
            max_iterations=plan.max_iterations or self._cfg.max_iterations,
            run_mode=run_mode,
            trigger_source=trigger_source,
            timer_id=timer_id,
            attachment_branch_ids={
                str(b) for b in ckpt.extra.get(ATTACHMENT_BRANCHES_KEY) or () if b
            },
            prior_dispatched_call_ids=frozenset(
                str(i) for i in ckpt.extra.get(DISPATCHED_CALLS_KEY) or ()
            ),
        )

    # ================================================================== recovery
    async def _settle_interrupted(self, auth: AuthContext, ckpt: TurnCheckpoint) -> TurnCheckpoint:
        """Bring an interrupted checkpoint to a consistent, non-awaiting state.

        Results that reached the tree but not the checkpoint (crash between the two
        writes) are reconciled; unresolved calls get a synthetic interrupted result.
        Completed tools are never re-executed.
        """
        if ckpt.phase is not CheckpointPhase.AWAITING_TOOLS:
            return ckpt
        path = await self._sessions.get_active_path(auth, ckpt.session_id)
        call_ids = {c.tool_call_id for c in ckpt.pending_tool_calls}
        results = {r.tool_call_id: r for r in ckpt.completed_tool_results}
        for node in path:
            p = node.payload
            cid = p.get("tool_call_id")
            if node.node_type is NodeType.TOOL_RESULT and cid in call_ids and cid not in results:
                results[cid] = ToolResultRecord(
                    cid,
                    str(p.get("tool_name", "")),
                    str(p.get("content", "")),
                    bool(p.get("is_error", False)),
                )
        leaf = path[-1].id if path else None
        for plan_result in (
            TurnCheckpoint(
                ckpt.turn_id,
                ckpt.session_id,
                ckpt.phase,
                ckpt.iteration,
                pending_tool_calls=ckpt.pending_tool_calls,
                completed_tool_results=tuple(results.values()),
            )
            .plan_recovery()
            .synthetic_results
        ):
            node = await self._append(
                auth,
                ckpt.session_id,
                leaf,
                NodeType.TOOL_RESULT,
                {
                    "tool_call_id": plan_result.tool_call_id,
                    "tool_name": plan_result.tool_name,
                    "content": INTERRUPTED_TOOL_MESSAGE,
                    "is_error": True,
                    "metadata": {"synthetic": True},
                },
            )
            leaf = node.id
            results[plan_result.tool_call_id] = plan_result
        ordered = tuple(results[c.tool_call_id] for c in ckpt.pending_tool_calls)
        return await self._sessions.save_checkpoint(
            auth,
            TurnCheckpoint(
                ckpt.turn_id,
                ckpt.session_id,
                CheckpointPhase.TOOLS_COMPLETED,
                ckpt.iteration,
                pending_tool_calls=ckpt.pending_tool_calls,
                completed_tool_results=ordered,
                consumed_queue_ids=ckpt.consumed_queue_ids,
                extra={k: v for k, v in ckpt.extra.items() if k != "awaiting_hitl"},
            ),
        )

    async def _close_interrupted(self, auth: AuthContext, ckpt: TurnCheckpoint) -> None:
        settled = await self._settle_interrupted(auth, ckpt)
        await self._sessions.save_checkpoint(
            auth,
            TurnCheckpoint(
                settled.turn_id,
                settled.session_id,
                CheckpointPhase.FINAL_RESPONSE,
                settled.iteration,
                pending_tool_calls=settled.pending_tool_calls,
                completed_tool_results=settled.completed_tool_results,
                consumed_queue_ids=settled.consumed_queue_ids,
                extra={**settled.extra, "interrupted": True},
            ),
        )

    # ================================================================== the loop
    async def _drive(self, st: _TurnState, *, recovered_turn_id: str | None = None) -> TurnResult:
        auth, sid = st.auth, st.session_id
        st.watcher = _ControlWatcher(self._queue.control_signals(auth, sid), st.turn_id)
        outcome = TurnOutcome.FAILED
        release_status = TurnStatus.IDLE
        try:
            result = await self._loop(st)
            outcome = result.outcome
            if outcome is TurnOutcome.WAITING_HITL:
                release_status = TurnStatus.WAITING_HITL
            if outcome is TurnOutcome.CANCELLED:
                await self._on_error(auth, sid, st.turn_id, "cancel", None)
            return _with_recovered(result, recovered_turn_id)
        except Exception as exc:
            logger.exception("turn %s failed", st.turn_id)
            await self._on_error(auth, sid, st.turn_id, "error", exc)
            with contextlib.suppress(Exception):
                await self._close_after_failure(st, exc)
            error_payload: dict[str, Any] = {
                "error": type(exc).__name__,
                "message": _public_message(exc),
            }
            classified = self._classifier.classify(exc)
            if classified.reason is not FailoverReason.UNKNOWN:
                error_payload["failover_reason"] = classified.reason.value
            await self._emit(auth, sid, st.turn_id, StreamEventType.ERROR, error_payload)
            return TurnResult(
                st.turn_id,
                sid,
                TurnOutcome.FAILED,
                iterations=st.iteration + 1,
                error=_public_message(exc),
                recovered_turn_id=recovered_turn_id,
                error_type=type(exc).__name__,
            )
        finally:
            await st.watcher.close()
            await self._release(
                auth,
                sid,
                status=release_status,
                turn_id=st.turn_id if release_status is TurnStatus.WAITING_HITL else None,
                owner=st.turn_id,
            )
            await self._finally(auth, sid, st.turn_id, outcome)

    async def _loop(self, st: _TurnState) -> TurnResult:
        auth, sid = st.auth, st.session_id
        if st.hitl_cancel:
            return await self._cancelled(st)
        if st.approval is not None:
            early = await self._resolve_approval(st)
            if early is not None:
                return early
        while st.iteration < st.max_iterations:
            pre = await self._hooks.dispatch(
                HookPoint.PRE_TURN,
                auth,
                payload={"iteration": st.iteration},
                session_id=sid,
                turn_id=st.turn_id,
                skip_owners=st.plan.disabled_plugins,
            )
            if pre.short_circuited:
                text = pre.value if isinstance(pre.value, str) else pre.reason
                return await self._finalize(st, text, TurnOutcome.COMPLETED)

            await self._inject_pending(st)
            ctx = await self._assemble(st)

            status, value = await self._cancellable(st, self._generate(st, ctx))
            if status == "signal":
                if value.signal_type is ControlSignalType.CANCEL:
                    return await self._cancelled(st)
                st.iteration += 1
                continue
            response: LLMResponse
            response, ctx = value
            st.account(response.usage)
            calls = self._normalize_calls(st, response.tool_calls)
            truncated = (
                response.truncated_by_length or response.finish_reason is FinishReason.LENGTH
            )

            if calls:
                assistant = await self._append(
                    auth,
                    sid,
                    st.leaf_id,
                    NodeType.ASSISTANT,
                    {
                        "text": response.content,
                        "reasoning": response.reasoning,
                        "tool_calls": [_call_payload(c) for c in calls],
                        "finish_reason": response.finish_reason.value,
                        "truncated_by_length": truncated,
                        "usage": _usage_payload(response.usage),
                        "turn_id": st.turn_id,
                    },
                )
                st.leaf_id = assistant.id
                st.calls.extend(calls)
                await self._save(st, CheckpointPhase.AWAITING_TOOLS)
                rejected = self._screen_calls(
                    st,
                    calls,
                    truncated=truncated,
                    tools_forbidden=ctx.request.tool_choice == "none",
                )
                await self._reject(st, calls, rejected)
                runnable = [c for c in calls if c.tool_call_id not in rejected]
                gate = self._first_gated(st, runnable)
                deferred = runnable[gate:] if gate is not None else []
                runnable = runnable[:gate] if gate is not None else runnable
                results: list[DispatchResult] = []
                if runnable:
                    status, value = await self._cancellable(
                        st, self._run_tools(st, ctx, assistant, runnable)
                    )
                    if status == "signal":
                        await self._settle_current(st)
                        if value.signal_type is ControlSignalType.CANCEL:
                            return await self._cancelled(st)
                        st.iteration += 1
                        continue
                    results = value
                    by_id = {r.record.tool_call_id: r for r in results}
                    for c in runnable:
                        if (res := by_id.get(c.tool_call_id)) is not None:
                            st.guard.record(c, is_error=res.record.is_error)
                suspended = next((r for r in results if r.suspended), None)
                if suspended is not None:
                    if deferred:  # the turn pauses for ask_user: gated calls never ran
                        await self._reject(
                            st, deferred, dict.fromkeys(_ids(deferred), SKIPPED_FOR_HITL)
                        )
                    await self._save(
                        st,
                        CheckpointPhase.TOOLS_COMPLETED,
                        awaiting_hitl=suspended.record.tool_call_id,
                    )
                    return TurnResult(
                        st.turn_id, sid, TurnOutcome.WAITING_HITL, iterations=st.iteration + 1
                    )
                if deferred:
                    return await self._await_approval(st, assistant, deferred)
                await self._save(st, CheckpointPhase.TOOLS_COMPLETED)
                st.iteration += 1
                continue

            text = response.content
            if response.finish_reason is FinishReason.LENGTH:
                text += LENGTH_NOTICE
            if await self._queue.has_iteration_input(auth, sid):
                # the user queued more input: keep working in this same turn
                node = await self._append(
                    auth,
                    sid,
                    st.leaf_id,
                    NodeType.ASSISTANT,
                    {"text": text, "usage": _usage_payload(response.usage), "turn_id": st.turn_id},
                )
                st.leaf_id = node.id
                st.iteration += 1
                continue
            if st.run_mode is RunMode.BACKGROUND and not text.strip():
                return await self._finalize(
                    st, "", TurnOutcome.SILENT_COMPLETE, usage=response.usage
                )
            return await self._finalize(st, text, TurnOutcome.COMPLETED, usage=response.usage)

        return await self._soft_land(st)

    async def _soft_land(self, st: _TurnState) -> TurnResult:
        """Max-iterations wrap-up: one final call, tools kept in the schema (prefix KV
        cache stays valid) but ``tool_choice='none'``, instead of a hard stop."""
        fallback = MAX_ITERATIONS_TEXT.format(n=st.max_iterations)
        if not self._cfg.soft_landing:
            return await self._finalize(st, fallback, TurnOutcome.MAX_ITERATIONS)
        try:
            ctx = await self._assemble(st)
            request = replace(
                ctx.request,
                messages=(*ctx.request.messages, LLMMessage(MessageRole.USER, WRAP_UP_PROMPT)),
                tool_choice="none",
            )
            status, value = await self._cancellable(st, self._stream(st, request))
        except Exception:
            logger.warning("max-iterations wrap-up call failed; hard stop", exc_info=True)
            return await self._finalize(st, fallback, TurnOutcome.MAX_ITERATIONS)
        if status == "signal":
            if value.signal_type is ControlSignalType.CANCEL:
                return await self._cancelled(st)
            return await self._finalize(st, fallback, TurnOutcome.MAX_ITERATIONS)
        response: LLMResponse = value
        st.account(response.usage)
        text = response.content.strip()
        if not text:
            return await self._finalize(
                st, fallback, TurnOutcome.MAX_ITERATIONS, usage=response.usage
            )
        return await self._finalize(
            st, response.content, TurnOutcome.MAX_ITERATIONS, usage=response.usage
        )

    # ------------------------------------------------------------------ tool approval
    def _first_gated(self, st: _TurnState, calls: Sequence[ToolCallRecord]) -> int | None:
        """Index of the first call that needs human approval (``require_hitl_tools``)."""
        gated = st.plan.require_hitl_tools
        if not gated:
            return None
        return next((i for i, c in enumerate(calls) if c.tool_name in gated), None)

    async def _await_approval(
        self, st: _TurnState, assistant: SessionNode, deferred: Sequence[ToolCallRecord]
    ) -> TurnResult:
        """Suspend BEFORE running ``deferred`` (the first gated call and every call
        after it, so the model's call order is preserved) until the user decides."""
        names = sorted({c.tool_name for c in deferred})
        prompt = {
            "kind": "tool_approval",
            "question": APPROVAL_QUESTION.format(tools=", ".join(names)),
            "options": list(APPROVAL_OPTIONS),
            "allow_free_text": True,
            "tool_call_id": deferred[0].tool_call_id,
            "tool_calls": [_call_payload(c) for c in deferred],
        }
        for c in deferred:
            await self._emit(
                st.auth,
                st.session_id,
                st.turn_id,
                StreamEventType.TOOL_STATUS,
                {
                    "tool_call_id": c.tool_call_id,
                    "tool_name": c.tool_name,
                    "status": "awaiting_approval",
                },
            )
        await self._save(
            st,
            CheckpointPhase.AWAITING_TOOLS,
            awaiting_hitl=deferred[0].tool_call_id,
            pending_approval=[c.tool_call_id for c in deferred],
            approval_node_id=assistant.id,
        )
        await self._emit(st.auth, st.session_id, st.turn_id, StreamEventType.HITL_PROMPT, prompt)
        return TurnResult(
            st.turn_id, st.session_id, TurnOutcome.WAITING_HITL, iterations=st.iteration + 1
        )

    async def _resolve_approval(self, st: _TurnState) -> TurnResult | None:
        """Run, reject or cancel the calls a ``require_hitl_tools`` gate held back.

        Returns a terminal ``TurnResult`` or ``None`` to continue the loop.
        """
        pending, st.approval = st.approval, None
        assert pending is not None
        done = {r.tool_call_id for r in st.results}
        wanted = set(pending.call_ids)
        calls = [c for c in st.calls if c.tool_call_id in wanted and c.tool_call_id not in done]
        if pending.decision is HitlDecision.CANCEL:
            await self._settle_current(st)
            return await self._cancelled(st)
        if pending.decision is HitlDecision.REJECT or not calls:
            feedback = pending.feedback.strip() or "(no feedback given)"
            message = HITL_REJECTED_TEMPLATE.format(feedback=feedback)
            await self._reject(st, calls, dict.fromkeys(_ids(calls), message))
            await self._save(st, CheckpointPhase.TOOLS_COMPLETED)
            st.iteration += 1
            return None
        assistant = await self._sessions.get_node(st.auth, st.session_id, pending.node_id)
        # never compact here: the approved calls are still dangling, and a compaction
        # boundary would orphan the real results appended after it
        ctx = await self._assemble(st, compact=False)
        # two-phase journal (spec §21.3): durably record that the approval is consumed
        # and these calls are being dispatched BEFORE any side effect runs
        st.dispatching = tuple(_ids(calls))
        await self._save(st, CheckpointPhase.AWAITING_TOOLS)
        try:
            status, value = await self._cancellable(st, self._run_tools(st, ctx, assistant, calls))
        finally:
            st.dispatching = ()
        if status == "signal":
            await self._settle_current(st)
            if value.signal_type is ControlSignalType.CANCEL:
                return await self._cancelled(st)
            st.iteration += 1
            return None
        results: list[DispatchResult] = value
        by_id = {r.record.tool_call_id: r for r in results}
        for c in calls:
            if (res := by_id.get(c.tool_call_id)) is not None:
                st.guard.record(c, is_error=res.record.is_error)
        suspended = next((r for r in results if r.suspended), None)
        if suspended is not None:
            await self._save(
                st, CheckpointPhase.TOOLS_COMPLETED, awaiting_hitl=suspended.record.tool_call_id
            )
            return TurnResult(
                st.turn_id, st.session_id, TurnOutcome.WAITING_HITL, iterations=st.iteration + 1
            )
        await self._save(st, CheckpointPhase.TOOLS_COMPLETED)
        st.iteration += 1
        return None

    # ------------------------------------------------------------------ loop steps
    async def _inject_pending(self, st: _TurnState) -> None:
        items = await self._queue.take_for_iteration(st.auth, st.session_id, st.turn_id)
        if not items:
            return
        for item in items:
            notes, image_refs = await self._injected_attachments(
                st.auth, st.session_id, item.attachment_ids
            )
            injected: dict[str, Any] = {
                "text": item.content + "".join(f"\n\n[{n}]" for n in notes),
                "pending_input_id": item.id,
                "injected": True,
                "injection_mode": item.injection_mode.value,
                "attachment_ids": list(item.attachment_ids),
                "turn_id": st.turn_id,
            }
            if image_refs:
                injected[IMAGE_REFS_KEY] = image_refs
            node = await self._append(st.auth, st.session_id, st.leaf_id, NodeType.USER, injected)
            st.leaf_id = node.id
            st.consumed.append(item.id)
        await self._save(st, st.phase)

    async def _assemble(self, st: _TurnState, *, compact: bool = True) -> AssembledContext:
        ctx = await self._assembler.assemble(
            st.auth,
            st.session_id,
            st.prefix,
            leaf_id=st.leaf_id,
            directives=st.plan.turn_directives,
        )
        if compact and ctx.needs_compaction:
            node = await self._assembler.compact(st.auth, st.session_id, ctx)
            if node is not None:
                st.leaf_id = node.id
                # compaction is the one sanctioned point to refresh the frozen prefix
                st.prefix = await self._prepare_prefix(
                    st.auth, st.session_id, node.id, st.plan, run_mode=st.run_mode
                )
                ctx = await self._assembler.assemble(
                    st.auth,
                    st.session_id,
                    st.prefix,
                    leaf_id=st.leaf_id,
                    directives=st.plan.turn_directives,
                )
        return self._apply_plan(st, ctx)

    def _apply_plan(self, st: _TurnState, ctx: AssembledContext) -> AssembledContext:
        """Per-request knobs; tools / system prompt are untouched (KV-cache friendly)."""
        plan = st.plan
        if plan.is_empty:
            return ctx
        request = ctx.request
        changes: dict[str, Any] = {}
        if plan.model_override:
            changes["model"] = plan.model_override
        if plan.reasoning_effort:
            changes["reasoning_effort"] = plan.reasoning_effort
        has_tools = request.allow_tool_calls and bool(request.tools)
        if (
            plan.first_iter_tool_choice
            and st.iteration == 0
            and request.tool_choice is None
            # forcing a tool call with zero visible tools is unsatisfiable (PydanticAI UserError)
            and (has_tools or plan.first_iter_tool_choice in ("auto", "none"))
        ):
            changes["tool_choice"] = plan.first_iter_tool_choice
        if not changes:
            return ctx
        return replace(ctx, request=replace(request, **changes))

    async def _generate(
        self, st: _TurnState, ctx: AssembledContext
    ) -> tuple[LLMResponse, AssembledContext]:
        """One model step with reactive overflow recovery and length continuation."""
        try:
            response = await self._stream(st, ctx.request)
        except Exception as exc:
            classified = self._classifier.classify(exc)
            if (
                st.overflow_recovered
                or not classified.should_compress
                or classified.reason is FailoverReason.MEMORY_CEILING
            ):
                raise
            st.overflow_recovered = True  # at most one compact-and-retry per turn
            refreshed = await self._force_compact(st, ctx)
            if refreshed is None:
                raise
            ctx = refreshed
            await self._emit(
                st.auth,
                st.session_id,
                st.turn_id,
                StreamEventType.TOOL_STATUS,
                {"status": "context_compacted", "reason": classified.reason.value},
            )
            response = await self._stream(st, ctx.request)
        response = await self._continue_truncated(st, ctx.request, response)
        return response, ctx

    async def _force_compact(
        self, st: _TurnState, ctx: AssembledContext
    ) -> AssembledContext | None:
        node = await self._assembler.compact(st.auth, st.session_id, ctx)
        if node is None:
            return None
        st.leaf_id = node.id
        st.prefix = await self._prepare_prefix(
            st.auth, st.session_id, node.id, st.plan, run_mode=st.run_mode
        )
        return self._apply_plan(
            st,
            await self._assembler.assemble(
                st.auth,
                st.session_id,
                st.prefix,
                leaf_id=st.leaf_id,
                directives=st.plan.turn_directives,
            ),
        )

    async def _continue_truncated(
        self, st: _TurnState, request: LLMRequest, response: LLMResponse
    ) -> LLMResponse:
        """Continue a *text* answer cut off by ``max_tokens`` (never one with tool calls)."""
        if response.tool_calls or response.finish_reason is not FinishReason.LENGTH:
            return response
        text, reasoning = response.content, response.reasoning
        usage = response.usage
        finish = response.finish_reason
        calls: tuple[ToolCallRecord, ...] = ()
        for _ in range(self._cfg.max_length_continuations):
            if not text.strip():
                # reasoning consumed the whole budget: retry the step thinking less
                follow = replace(request, reasoning_effort="low")
            else:
                follow = replace(
                    request,
                    messages=(
                        *request.messages,
                        LLMMessage(MessageRole.ASSISTANT, text),
                        LLMMessage(MessageRole.USER, CONTINUE_PROMPT),
                    ),
                    tool_choice="none",
                )
            try:
                nxt = await self._stream(st, follow)
            except Exception:
                logger.warning("length continuation failed; keeping partial text", exc_info=True)
                break
            reasoning += nxt.reasoning
            # Billing counts every call, but the persisted usage is the Anchored Hybrid
            # anchor: its prompt_tokens must be the *last* call's context size, not a sum.
            # Bill the superseded call's prompt now; completions accumulate into the text.
            st.account(LLMUsage(usage.prompt_tokens, 0, usage.cached_prompt_tokens))
            usage = LLMUsage(
                nxt.usage.prompt_tokens,
                usage.completion_tokens + nxt.usage.completion_tokens,
                nxt.usage.cached_prompt_tokens,
            )
            if not text.strip():
                text = nxt.content
                calls = nxt.tool_calls if nxt.finish_reason is not FinishReason.LENGTH else ()
            else:
                text += nxt.content
            finish = nxt.finish_reason
            if finish is not FinishReason.LENGTH:
                break
        if calls:
            finish = FinishReason.TOOL_CALLS
        elif finish is FinishReason.TOOL_CALLS:
            finish = FinishReason.STOP
        return LLMResponse(
            text,
            finish,
            calls,
            reasoning,
            usage,
            truncated_by_length=finish is FinishReason.LENGTH,
        )

    async def _stream(self, st: _TurnState, request: LLMRequest | AssembledContext) -> LLMResponse:
        if isinstance(request, AssembledContext):
            request = request.request
        text: list[str] = []
        reasoning: list[str] = []
        calls: list[ToolCallRecord] = []
        finish: FinishReason | None = None
        usage: LLMUsage | None = None
        watch = RunawayStreamWatch() if self._cfg.detect_runaway_streams else None
        interrupted = False
        stream = self._llm.stream(st.auth, request)
        try:
            async for delta in stream:
                if delta.reasoning:
                    reasoning.append(delta.reasoning)
                    await self._emit(
                        st.auth,
                        st.session_id,
                        st.turn_id,
                        StreamEventType.THINKING,
                        {"delta": delta.reasoning},
                    )
                if delta.text:
                    text.append(delta.text)
                    await self._emit(
                        st.auth,
                        st.session_id,
                        st.turn_id,
                        StreamEventType.TEXT_DELTA,
                        {"delta": delta.text},
                    )
                    if watch is not None and watch.feed(delta.text):
                        interrupted = True
                        break
                if delta.tool_call is not None:
                    calls.append(delta.tool_call)
                if delta.usage is not None:
                    usage = delta.usage
                if delta.finish_reason is not None:
                    finish = delta.finish_reason
        finally:
            if interrupted:
                aclose = getattr(stream, "aclose", None)
                if aclose is not None:
                    with contextlib.suppress(Exception):
                        await aclose()
        if interrupted and watch is not None:
            full = "".join(text)
            keep = full[: watch.keep_chars] if watch.keep_chars is not None else full
            await self._emit(
                st.auth,
                st.session_id,
                st.turn_id,
                StreamEventType.TEXT_DELTA,
                {"delta": REPETITION_LOOP_INTERRUPTED, "repetition_loop": True},
            )
            logger.warning("runaway repetition loop interrupted in turn %s", st.turn_id)
            return LLMResponse(
                keep + REPETITION_LOOP_INTERRUPTED,
                FinishReason.STOP,
                (),
                "".join(reasoning),
                usage or LLMUsage(),
            )
        if finish is None:
            finish = FinishReason.TOOL_CALLS if calls else FinishReason.STOP
        return LLMResponse(
            "".join(text),
            finish,
            tuple(calls),
            "".join(reasoning),
            usage or LLMUsage(),
            truncated_by_length=finish is FinishReason.LENGTH,
        )

    def _normalize_calls(
        self, st: _TurnState, calls: Sequence[ToolCallRecord]
    ) -> list[ToolCallRecord]:
        seen = {c.tool_call_id for c in st.calls}
        out: list[ToolCallRecord] = []
        for c in calls:
            if not isinstance(c.tool_name, str) or not c.tool_name.strip():
                logger.warning("dropping degenerate tool call with empty name in %s", st.turn_id)
                continue
            cid = c.tool_call_id
            if not cid or cid in seen:
                cid = f"call_{new_id()}"
            seen.add(cid)
            args = c.arguments if _json_ok(c.arguments) else {"_unserializable": True}
            out.append(ToolCallRecord(cid, c.tool_name.strip(), args))
        return out

    def _screen_calls(
        self,
        st: _TurnState,
        calls: Sequence[ToolCallRecord],
        *,
        truncated: bool,
        tools_forbidden: bool = False,
    ) -> dict[str, str]:
        """``{tool_call_id: corrective error}`` for calls that must not be executed."""
        if truncated:
            return {c.tool_call_id: TRUNCATED_TOOL_CALL_MESSAGE for c in calls}
        if tools_forbidden:  # the step ran with tool_choice="none" but the model called anyway
            return {c.tool_call_id: TOOLS_FORBIDDEN_MESSAGE for c in calls}
        rejected: dict[str, str] = {}
        for c in calls:
            if is_malformed_arguments(c.arguments):
                error = str(c.arguments.get(MALFORMED_ERROR_KEY, "invalid JSON"))
                rejected[c.tool_call_id] = MALFORMED_TOOL_CALL_MESSAGE.format(error=error)
        valid = [c for c in calls if c.tool_call_id not in rejected]
        st.guard.threshold = self._cfg.loop_guardrail_threshold
        rejected.update(st.guard.evaluate(valid))
        st.guard.record_batch(valid)
        return rejected

    async def _reject(
        self, st: _TurnState, calls: Sequence[ToolCallRecord], rejected: Mapping[str, str]
    ) -> None:
        for call in calls:
            message = rejected.get(call.tool_call_id)
            if message is None:
                continue
            node = await self._append(
                st.auth,
                st.session_id,
                st.leaf_id,
                NodeType.TOOL_RESULT,
                {
                    "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name,
                    "content": message,
                    "is_error": True,
                    "metadata": {"synthetic": True, "rejected": True},
                },
            )
            st.leaf_id = node.id
            st.results.append(
                ToolResultRecord(call.tool_call_id, call.tool_name, message, True, True)
            )
            await self._save(st, CheckpointPhase.AWAITING_TOOLS)
            await self._emit(
                st.auth,
                st.session_id,
                st.turn_id,
                StreamEventType.TOOL_STATUS,
                {
                    "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name,
                    "status": "rejected",
                },
            )

    async def _run_tools(
        self,
        st: _TurnState,
        ctx: AssembledContext,
        assistant: SessionNode,
        calls: list[ToolCallRecord],
    ) -> list[DispatchResult]:
        branch = assistant.branch_id or ""
        inv = ToolInvocationContext(
            auth=st.auth,
            session_id=st.session_id,
            turn_id=st.turn_id,
            branch_id=branch,
            node_id=assistant.id,
            visible_node_ids=ctx.visible_node_ids | {assistant.id},
            visible_branch_ids=ctx.visible_branch_ids | {branch} | st.attachment_branch_ids,
            a2a_metadata=st.plan.a2a_metadata,
            disabled_tools=st.plan.disabled_tools,
            disabled_plugins=st.plan.disabled_plugins,
            # same gate as the prefix's tool schemas: ``allowed_run_modes`` is enforced at
            # dispatch too, so a hallucinated / replayed call cannot cross run modes
            run_mode=st.run_mode.value,
            prior_dispatched_call_ids=st.prior_dispatched_call_ids,
        )
        dedup = ReadDedupIndex.from_projection(ctx.projected, ctx.pruned_call_ids)
        lock = asyncio.Lock()
        for c in calls:
            await self._emit(
                st.auth,
                st.session_id,
                st.turn_id,
                StreamEventType.TOOL_STATUS,
                {"tool_call_id": c.tool_call_id, "tool_name": c.tool_name, "status": "started"},
            )

        async def on_result(call: ToolCallRecord, res: DispatchResult) -> None:
            async with lock:
                node = await self._append(
                    st.auth, st.session_id, st.leaf_id, NodeType.TOOL_RESULT, res.node_payload()
                )
                st.leaf_id = node.id
                st.results.append(res.record)
                await self._save(st, CheckpointPhase.AWAITING_TOOLS)
                await self._emit(
                    st.auth,
                    st.session_id,
                    st.turn_id,
                    StreamEventType.TOOL_STATUS,
                    {
                        "tool_call_id": call.tool_call_id,
                        "tool_name": call.tool_name,
                        "status": "error" if res.record.is_error else "completed",
                    },
                )

        return await self._dispatcher.dispatch_batch(
            inv, calls, dedup, on_result=on_result, tool_params=st.plan.tool_params
        )

    async def _settle_current(self, st: _TurnState) -> None:
        """After an interrupt mid-batch: synthetic results for calls still in flight."""
        done = {r.tool_call_id for r in st.results}
        for call in st.calls:
            if call.tool_call_id in done:
                continue
            node = await self._append(
                st.auth,
                st.session_id,
                st.leaf_id,
                NodeType.TOOL_RESULT,
                {
                    "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name,
                    "content": INTERRUPTED_TOOL_MESSAGE,
                    "is_error": True,
                    "metadata": {"synthetic": True},
                },
            )
            st.leaf_id = node.id
            st.results.append(
                ToolResultRecord(
                    call.tool_call_id, call.tool_name, INTERRUPTED_TOOL_MESSAGE, True, True
                )
            )
        await self._save(st, CheckpointPhase.TOOLS_COMPLETED)

    async def _cancellable(self, st: _TurnState, coro: Awaitable[Any]) -> tuple[str, Any]:
        """Run ``coro`` but abort it on a relevant CANCEL / FORCE_STEER signal."""
        work = asyncio.ensure_future(coro)
        watcher = st.watcher
        if watcher is None:
            return "ok", await work
        sig_task: asyncio.Future[ControlSignal] | None = None
        try:
            while True:
                sig_task = asyncio.ensure_future(watcher.next())
                done, _ = await asyncio.wait({work, sig_task}, return_when=asyncio.FIRST_COMPLETED)
                if work in done:
                    if sig_task in done:
                        watcher.push_back(sig_task.result())
                    else:
                        sig_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await sig_task
                    return "ok", work.result()
                sig: ControlSignal = sig_task.result()
                if (
                    sig.signal_type is ControlSignalType.FORCE_STEER
                    and not await self._steer_pending(st, sig)
                ):
                    continue  # stale steer (already injected at a boundary): keep working
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await work
                break
        except BaseException:
            # the outer task was cancelled (or failed) mid-wait: never orphan the work
            # (it would keep appending nodes / running tool side effects) or the watcher
            pending = [t for t in (work, sig_task) if t is not None]
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise
        await self._emit(
            st.auth,
            st.session_id,
            st.turn_id,
            StreamEventType.TOOL_STATUS,
            {"status": "interrupted", "signal": sig.signal_type.value},
        )
        return "signal", sig

    async def _steer_pending(self, st: _TurnState, sig: ControlSignal) -> bool:
        if sig.pending_input_id is None:
            return True
        try:
            queued = await self._queue.list_queued(st.auth, st.session_id)
        except NotFoundError:
            return False
        return any(
            p.id == sig.pending_input_id and p.status is PendingStatus.QUEUED for p in queued
        )

    # ------------------------------------------------------------------ endings
    async def _finalize(
        self,
        st: _TurnState,
        text: str,
        outcome: TurnOutcome,
        *,
        usage: LLMUsage | None = None,
    ) -> TurnResult:
        post = await self._hooks.dispatch(
            HookPoint.POST_TURN,
            st.auth,
            payload={
                "final_response": text,
                "user_query": st.user_query,
                "citations": [],
                **_trigger_audit(st.run_mode, st.trigger_source, st.timer_id),
            },
            session_id=st.session_id,
            turn_id=st.turn_id,
            skip_owners=st.plan.disabled_plugins,
        )
        if post.short_circuited and isinstance(post.value, str):
            text = post.value
        else:
            new = post.payload.get("final_response", text)
            text = new if isinstance(new, str) else text
        citations = post.payload.get("citations") or []
        citations = list(citations) if isinstance(citations, list | tuple) else []
        node = await self._append(
            st.auth,
            st.session_id,
            st.leaf_id,
            NodeType.ASSISTANT,
            {
                "text": text,
                "citations": citations,
                "final": True,
                "turn_id": st.turn_id,
                "outcome": outcome.value,
                **({"usage": _usage_payload(usage)} if usage is not None else {}),
            },
        )
        st.leaf_id = node.id
        await self._save(st, CheckpointPhase.FINAL_RESPONSE)
        if citations:
            await self._emit(
                st.auth,
                st.session_id,
                st.turn_id,
                StreamEventType.CITATION,
                {"citations": citations},
            )
        await self._emit(
            st.auth,
            st.session_id,
            st.turn_id,
            StreamEventType.DONE,
            {
                "outcome": outcome.value,
                "node_id": node.id,
                "usage": st.usage_totals(),
                **_plan_audit(st.plan),
                **_trigger_audit(st.run_mode, st.trigger_source, st.timer_id),
            },
        )
        self._consolidate(st)
        return TurnResult(st.turn_id, st.session_id, outcome, text, iterations=st.iteration + 1)

    async def _cancelled(self, st: _TurnState) -> TurnResult:
        node = await self._append(
            st.auth,
            st.session_id,
            st.leaf_id,
            NodeType.ASSISTANT,
            {"text": CANCELLED_TEXT, "cancelled": True, "turn_id": st.turn_id},
        )
        st.leaf_id = node.id
        await self._save(st, CheckpointPhase.FINAL_RESPONSE, cancelled=True)
        await self._emit(
            st.auth,
            st.session_id,
            st.turn_id,
            StreamEventType.DONE,
            {
                "outcome": TurnOutcome.CANCELLED.value,
                **_plan_audit(st.plan),
                **_trigger_audit(st.run_mode, st.trigger_source, st.timer_id, compact=True),
            },
        )
        return TurnResult(
            st.turn_id,
            st.session_id,
            TurnOutcome.CANCELLED,
            CANCELLED_TEXT,
            iterations=st.iteration + 1,
        )

    async def _close_after_failure(self, st: _TurnState, exc: Exception) -> None:
        latest = await self._sessions.get_checkpoint(st.auth, st.turn_id)
        if latest.is_terminal:
            return
        if latest.phase is CheckpointPhase.AWAITING_TOOLS:
            await self._settle_current(st)
        await self._save(st, CheckpointPhase.FINAL_RESPONSE, failed=type(exc).__name__)

    # ------------------------------------------------------------------ plumbing
    async def _append(
        self,
        auth: AuthContext,
        session_id: str,
        parent: str | None,
        kind: NodeType,
        payload: dict[str, Any],
    ) -> SessionNode:
        return await self._sessions.append_node(
            auth,
            SessionNode(session_id=session_id, parent_id=parent, node_type=kind, payload=payload),
        )

    async def _save(self, st: _TurnState, phase: CheckpointPhase, **extra: Any) -> None:
        await self._sessions.save_checkpoint(
            st.auth,
            TurnCheckpoint(
                turn_id=st.turn_id,
                session_id=st.session_id,
                phase=phase,
                iteration=st.iteration,
                pending_tool_calls=tuple(st.calls),
                completed_tool_results=tuple(st.results),
                consumed_queue_ids=tuple(st.consumed),
                extra={
                    "user_query": st.user_query,
                    **({} if st.plan.is_empty else {TURN_PLAN_KEY: st.plan.to_dict()}),
                    **_trigger_audit(st.run_mode, st.trigger_source, st.timer_id, compact=True),
                    **(
                        {ATTACHMENT_BRANCHES_KEY: sorted(st.attachment_branch_ids)}
                        if st.attachment_branch_ids
                        else {}
                    ),
                    **(
                        {DISPATCHED_CALLS_KEY: list(st.dispatching)}
                        if st.dispatching and phase is CheckpointPhase.AWAITING_TOOLS
                        else {}
                    ),
                    **extra,
                },
            ),
        )
        st.phase = phase

    async def _emit(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        kind: StreamEventType,
        payload: dict[str, Any],
    ) -> None:
        try:
            await self._bus.append_stream_event(
                auth,
                StreamEvent(
                    event_type=kind, session_id=session_id, turn_id=turn_id, payload=payload
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # the stream buffer is best-effort; the tree is the source of truth
            logger.exception("failed to publish %s event", kind)

    async def _release(
        self,
        auth: AuthContext,
        session_id: str,
        *,
        status: TurnStatus = TurnStatus.IDLE,
        turn_id: str | None = None,
        owner: str,
    ) -> None:
        """Hand the session back — only while ``owner`` still holds it.

        A driver that lost ownership (another turn / a resume took the session over)
        must never clobber the new owner's state, so the write is conditional on
        ``active_turn_id`` and guarded by the observed revision (optimistic lock).
        """
        with contextlib.suppress(Exception):
            session = await self._sessions.get_session(auth, session_id)
            if session.active_turn_id not in (None, owner):
                logger.warning(
                    "turn %s lost ownership of session %s to %s; not releasing",
                    owner,
                    session_id,
                    session.active_turn_id,
                )
                return
            await self._sessions.update_session_status(
                auth,
                session_id,
                status,
                active_turn_id=turn_id,
                expected_revision=session.revision,
            )

    async def _on_error(
        self, auth: AuthContext, session_id: str, turn_id: str, kind: str, exc: BaseException | None
    ) -> None:
        payload: dict[str, Any] = {"kind": kind}
        if exc is not None:
            payload.update({"error_type": type(exc).__name__, "message": _public_message(exc)})
        try:
            await self._hooks.dispatch(
                HookPoint.ON_ERROR, auth, payload=payload, session_id=session_id, turn_id=turn_id
            )
        except HookExecutionError:
            logger.exception("ON_ERROR hook failed")

    async def _finally(
        self, auth: AuthContext, session_id: str, turn_id: str, outcome: TurnOutcome
    ) -> None:
        try:
            await self._hooks.dispatch(
                HookPoint.ON_ERROR,
                auth,
                payload={"kind": "finally", "outcome": outcome.value},
                session_id=session_id,
                turn_id=turn_id,
            )
        except HookExecutionError:
            logger.exception("ON_ERROR(finally) hook failed")

    def _consolidate(self, st: _TurnState) -> None:
        if self._memory is None:
            return
        task = asyncio.ensure_future(
            self._memory.consolidate_async(st.auth, st.session_id, st.turn_id)
        )
        self._background.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.error("memory consolidation failed: %r", t.exception())

        task.add_done_callback(done)


# --------------------------------------------------------------------------- helpers


def _call_payload(c: ToolCallRecord) -> dict[str, Any]:
    return {
        "tool_call_id": c.tool_call_id,
        "tool_name": c.tool_name,
        "arguments": dict(c.arguments),
    }


def _ids(calls: Sequence[ToolCallRecord]) -> list[str]:
    return [c.tool_call_id for c in calls]


def _plan_audit(plan: TurnPlan) -> dict[str, Any]:
    return {} if plan.is_empty else {TURN_PLAN_KEY: plan.to_audit_dict()}


_DEFAULT_TRIGGER_SOURCE = "ui"


def _trigger_audit(
    run_mode: RunMode,
    trigger_source: str,
    timer_id: str | None,
    *,
    compact: bool = False,
) -> dict[str, Any]:
    """Generic run-trigger metadata for hooks / DONE events / checkpoints.

    Lets telemetry hooks and the BFF tell an interactive UI turn from a background
    (timer / cron / webhook ...) run without knowing anything about the trigger.
    ``compact=True`` returns ``{}`` for an ordinary interactive UI turn so pre-existing
    payloads stay byte-identical.
    """
    if (
        compact
        and run_mode is RunMode.INTERACTIVE
        and trigger_source == _DEFAULT_TRIGGER_SOURCE
        and timer_id is None
    ):
        return {}
    out: dict[str, Any] = {"run_mode": run_mode.value, "trigger_source": trigger_source}
    if timer_id is not None:
        out["timer_id"] = timer_id
    return out


def _restore_trigger(extra: Mapping[str, Any]) -> tuple[RunMode, str, str | None]:
    """Inverse of ``_trigger_audit`` for checkpoints (unknown values → interactive/ui)."""
    try:
        mode = RunMode(extra.get("run_mode", RunMode.INTERACTIVE.value))
    except ValueError:
        mode = RunMode.INTERACTIVE
    source = extra.get("trigger_source")
    timer = extra.get("timer_id")
    return (
        mode,
        source if isinstance(source, str) and source else _DEFAULT_TRIGGER_SOURCE,
        timer if isinstance(timer, str) and timer else None,
    )


def _usage_payload(usage: LLMUsage) -> dict[str, int]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "cached_prompt_tokens": usage.cached_prompt_tokens,
    }


_CLASSIFIED_PUBLIC = {
    FailoverReason.CONTEXT_OVERFLOW: "the conversation exceeds the model's context window",
    FailoverReason.MEMORY_CEILING: "the model server ran out of memory for this request",
    FailoverReason.QUOTA_EXHAUSTED: "the LLM provider quota or budget is exhausted",
}


def _json_ok(value: Any) -> bool:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


def _public_message(exc: BaseException) -> str:
    # never leak internals (SQL, stack details, credentials) to the client stream
    if isinstance(
        exc,
        ValidationError | NotFoundError | ConcurrencyConflictError | InvalidStateTransitionError,
    ):
        return redact_secrets(str(exc) or type(exc).__name__)
    reason = ErrorClassifier().classify(exc).reason
    if reason in _CLASSIFIED_PUBLIC:
        return _CLASSIFIED_PUBLIC[reason]
    return redact_secrets(f"internal error ({type(exc).__name__})")


def _with_recovered(result: TurnResult, recovered: str | None) -> TurnResult:
    if recovered is None:
        return result
    return replace(result, recovered_turn_id=recovered)
