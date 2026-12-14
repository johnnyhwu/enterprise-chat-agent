"""Append-only Session Tree and 4-phase Turn Checkpoints (spec §5.1, §5.2).

Everything here is pure: adapters (Postgres, in-memory) call these helpers so
that branching and checkpoint rules are identical regardless of storage.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from agent_harness.domain.common import new_id
from agent_harness.domain.errors import (
    CheckpointPhaseError,
    NodeNotFoundError,
    ValidationError,
)

INTERRUPTED_TOOL_MESSAGE = "Error: Task interrupted; this tool's outcome is unknown."


class NodeType(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL_RESULT = "tool_result"
    COMPACTION = "compaction"
    GUARDRAIL_BLOCKED = "guardrail_blocked"
    HITL = "hitl"


class TurnStatus(StrEnum):
    """Run status of a session (``sessions.status``)."""

    IDLE = "idle"
    RUNNING = "running"
    WAITING_HITL = "waiting_hitl"


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    user_id: str
    title: str = "New Chat"
    active_leaf_id: str | None = None
    status: TurnStatus = TurnStatus.IDLE
    active_turn_id: str | None = None
    revision: int = 1
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SessionNode:
    """One immutable entry of the conversation tree.

    ``user_id``, ``branch_id`` and ``created_at`` are *server-assigned* by the
    SessionStorePort: values supplied by callers are ignored.
    """

    session_id: str
    node_type: NodeType
    payload: Mapping[str, Any]
    parent_id: str | None = None
    id: str = field(default_factory=new_id)
    branch_id: str | None = None
    user_id: str = ""
    first_kept_id: str | None = None
    token_count: int = 0
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.node_type, NodeType):
            object.__setattr__(self, "node_type", NodeType(self.node_type))
        if self.token_count < 0:
            raise ValidationError("token_count must be >= 0")
        if self.parent_id is not None and self.parent_id == self.id:
            raise ValidationError("a node cannot be its own parent")
        if self.first_kept_id is not None and self.node_type is not NodeType.COMPACTION:
            raise ValidationError("first_kept_id is only valid on compaction nodes")


@dataclass(frozen=True, slots=True)
class SessionBranch:
    """A linear run of nodes sharing ``branch_id`` (UI left/right version switch)."""

    branch_id: str
    session_id: str
    fork_node_id: str | None  # parent of the branch's first node (None for root branch)
    head_node_id: str  # first node of the branch
    leaf_node_id: str  # last node of the branch
    node_count: int
    is_active: bool


# --------------------------------------------------------------------------- tree helpers


def resolve_child_branch(parent: SessionNode | None, parent_has_same_branch_child: bool) -> str:
    """Pick the branch for a new child node.

    A child continues its parent's branch unless the parent already has a child on
    that branch (i.e. the user edited / regenerated from an earlier point), in which
    case a fresh branch is forked. Root nodes always start a new branch.
    """
    if parent is None or parent.branch_id is None or parent_has_same_branch_child:
        return new_id()
    return parent.branch_id


def build_path(nodes_by_id: Mapping[str, SessionNode], leaf_id: str) -> list[SessionNode]:
    """Walk parent links from ``leaf_id`` to the root; return root→leaf order."""
    path: list[SessionNode] = []
    seen: set[str] = set()
    current: str | None = leaf_id
    while current is not None:
        if current in seen:
            raise ValidationError("cycle detected in session tree")
        seen.add(current)
        node = nodes_by_id.get(current)
        if node is None:
            raise NodeNotFoundError(current)
        path.append(node)
        current = node.parent_id
    path.reverse()
    return path


def derive_branches(
    nodes: Sequence[SessionNode], active_leaf_id: str | None
) -> list[SessionBranch]:
    """Group nodes (given in creation order) into branches."""
    by_branch: dict[str, list[SessionNode]] = {}
    for node in nodes:
        if node.branch_id is None:
            raise ValidationError("persisted nodes must carry a branch_id")
        by_branch.setdefault(node.branch_id, []).append(node)
    active_branch = next(
        (n.branch_id for n in nodes if active_leaf_id is not None and n.id == active_leaf_id),
        None,
    )
    branches: list[SessionBranch] = []
    for branch_id, members in by_branch.items():
        member_ids = {n.id for n in members}
        head = next(n for n in members if n.parent_id not in member_ids)
        parents_in_branch = {n.parent_id for n in members}
        leaf = next(n for n in reversed(members) if n.id not in parents_in_branch)
        branches.append(
            SessionBranch(
                branch_id=branch_id,
                session_id=head.session_id,
                fork_node_id=head.parent_id,
                head_node_id=head.id,
                leaf_node_id=leaf.id,
                node_count=len(members),
                is_active=branch_id == active_branch,
            )
        )
    return branches


# --------------------------------------------------------------------------- checkpoints


class CheckpointPhase(StrEnum):
    TURN_STARTED = "turn_started"
    AWAITING_TOOLS = "awaiting_tools"
    TOOLS_COMPLETED = "tools_completed"
    FINAL_RESPONSE = "final_response"


_ALLOWED_PHASES: dict[CheckpointPhase | None, frozenset[CheckpointPhase]] = {
    None: frozenset({CheckpointPhase.TURN_STARTED}),
    CheckpointPhase.TURN_STARTED: frozenset(
        {
            CheckpointPhase.TURN_STARTED,
            CheckpointPhase.AWAITING_TOOLS,
            CheckpointPhase.FINAL_RESPONSE,
        }
    ),
    CheckpointPhase.AWAITING_TOOLS: frozenset(
        {CheckpointPhase.AWAITING_TOOLS, CheckpointPhase.TOOLS_COMPLETED}
    ),
    CheckpointPhase.TOOLS_COMPLETED: frozenset(
        {
            CheckpointPhase.TOOLS_COMPLETED,
            CheckpointPhase.AWAITING_TOOLS,
            CheckpointPhase.FINAL_RESPONSE,
        }
    ),
    CheckpointPhase.FINAL_RESPONSE: frozenset({CheckpointPhase.FINAL_RESPONSE}),
}


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    tool_call_id: str
    tool_name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolResultRecord:
    tool_call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    synthetic: bool = False


@dataclass(frozen=True, slots=True)
class TurnCheckpoint:
    """Cumulative checkpoint of one turn.

    ``pending_tool_calls`` holds *every* tool call issued in the turn so far and
    ``completed_tool_results`` every settled result; both only ever grow.
    """

    turn_id: str
    session_id: str
    phase: CheckpointPhase
    iteration: int = 0
    user_id: str = ""
    pending_tool_calls: tuple[ToolCallRecord, ...] = ()
    completed_tool_results: tuple[ToolResultRecord, ...] = ()
    consumed_queue_ids: tuple[str, ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.phase, CheckpointPhase):
            object.__setattr__(self, "phase", CheckpointPhase(self.phase))
        if self.iteration < 0:
            raise ValidationError("iteration must be >= 0")
        call_ids = [c.tool_call_id for c in self.pending_tool_calls]
        if len(call_ids) != len(set(call_ids)):
            raise ValidationError("duplicate tool_call_id in pending_tool_calls")
        result_ids = [r.tool_call_id for r in self.completed_tool_results]
        if len(result_ids) != len(set(result_ids)):
            raise ValidationError("duplicate tool_call_id in completed_tool_results")
        orphans = set(result_ids) - set(call_ids)
        if orphans:
            raise ValidationError(f"tool results without matching tool call: {sorted(orphans)}")
        settled_phases = (CheckpointPhase.TOOLS_COMPLETED, CheckpointPhase.FINAL_RESPONSE)
        if self.phase in settled_phases and self.unresolved_tool_calls():
            raise ValidationError(f"phase {self.phase} requires every tool call to be settled")

    # -- queries
    @property
    def is_terminal(self) -> bool:
        return self.phase is CheckpointPhase.FINAL_RESPONSE

    @property
    def needs_recovery(self) -> bool:
        return not self.is_terminal

    def unresolved_tool_calls(self) -> list[ToolCallRecord]:
        done = {r.tool_call_id for r in self.completed_tool_results}
        return [c for c in self.pending_tool_calls if c.tool_call_id not in done]

    def plan_recovery(self) -> RecoveryPlan:
        """Never re-run settled tools; synthesise an error for in-flight ones."""
        synthetic = tuple(
            ToolResultRecord(
                tool_call_id=c.tool_call_id,
                tool_name=c.tool_name,
                content=INTERRUPTED_TOOL_MESSAGE,
                is_error=True,
                synthetic=True,
            )
            for c in self.unresolved_tool_calls()
        )
        return RecoveryPlan(
            turn_id=self.turn_id,
            resume_iteration=self.iteration,
            needs_resume=self.needs_recovery,
            completed_results=self.completed_tool_results,
            synthetic_results=synthetic,
            consumed_queue_ids=self.consumed_queue_ids,
        )

    # -- (de)serialisation for turn_checkpoints.state_snapshot
    def state_snapshot(self) -> dict[str, Any]:
        return {
            "pending_tool_calls": [
                {
                    "tool_call_id": c.tool_call_id,
                    "tool_name": c.tool_name,
                    "arguments": dict(c.arguments),
                }
                for c in self.pending_tool_calls
            ],
            "completed_tool_results": [
                {
                    "tool_call_id": r.tool_call_id,
                    "tool_name": r.tool_name,
                    "content": r.content,
                    "is_error": r.is_error,
                    "synthetic": r.synthetic,
                }
                for r in self.completed_tool_results
            ],
            "consumed_queue_ids": list(self.consumed_queue_ids),
            "extra": dict(self.extra),
        }

    @classmethod
    def from_snapshot(
        cls,
        *,
        turn_id: str,
        session_id: str,
        user_id: str,
        phase: str,
        iteration: int,
        snapshot: Mapping[str, Any],
        updated_at: datetime | None = None,
    ) -> TurnCheckpoint:
        return cls(
            turn_id=turn_id,
            session_id=session_id,
            user_id=user_id,
            phase=CheckpointPhase(phase),
            iteration=iteration,
            pending_tool_calls=tuple(
                ToolCallRecord(c["tool_call_id"], c["tool_name"], c.get("arguments", {}))
                for c in snapshot.get("pending_tool_calls", [])
            ),
            completed_tool_results=tuple(
                ToolResultRecord(
                    r["tool_call_id"],
                    r["tool_name"],
                    r["content"],
                    bool(r.get("is_error", False)),
                    bool(r.get("synthetic", False)),
                )
                for r in snapshot.get("completed_tool_results", [])
            ),
            consumed_queue_ids=tuple(snapshot.get("consumed_queue_ids", [])),
            extra=dict(snapshot.get("extra", {})),
            updated_at=updated_at,
        )


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    turn_id: str
    resume_iteration: int
    needs_resume: bool
    completed_results: tuple[ToolResultRecord, ...]
    synthetic_results: tuple[ToolResultRecord, ...]
    consumed_queue_ids: tuple[str, ...]

    @property
    def all_results(self) -> tuple[ToolResultRecord, ...]:
        return self.completed_results + self.synthetic_results


def _ids(items: Iterable[ToolCallRecord] | Iterable[ToolResultRecord]) -> set[str]:
    return {i.tool_call_id for i in items}


def validate_checkpoint_transition(previous: TurnCheckpoint | None, new: TurnCheckpoint) -> None:
    """Enforce the cumulative 4-phase state machine; raise CheckpointPhaseError."""
    prev_phase = previous.phase if previous is not None else None
    if new.phase not in _ALLOWED_PHASES[prev_phase]:
        raise CheckpointPhaseError(f"illegal checkpoint transition {prev_phase} -> {new.phase}")
    if previous is None:
        return
    if previous.session_id != new.session_id:
        raise CheckpointPhaseError("a turn checkpoint cannot move to another session")
    if new.iteration < previous.iteration:
        raise CheckpointPhaseError("checkpoint iteration must not decrease")
    if (
        previous.phase is CheckpointPhase.TOOLS_COMPLETED
        and new.phase is CheckpointPhase.AWAITING_TOOLS
        and new.iteration <= previous.iteration
    ):
        raise CheckpointPhaseError("a new tool round must advance the iteration counter")
    if (
        previous.phase is CheckpointPhase.AWAITING_TOOLS
        and new.phase is CheckpointPhase.TOOLS_COMPLETED
        and new.iteration != previous.iteration
    ):
        raise CheckpointPhaseError("tools_completed must close the same iteration")
    if previous.is_terminal and (
        new.iteration != previous.iteration or new.state_snapshot() != previous.state_snapshot()
    ):
        raise CheckpointPhaseError("final_response checkpoints are immutable")
    if not _ids(previous.pending_tool_calls) <= _ids(new.pending_tool_calls):
        raise CheckpointPhaseError("checkpoints are cumulative: tool calls cannot be dropped")
    if not _ids(previous.completed_tool_results) <= _ids(new.completed_tool_results):
        raise CheckpointPhaseError("checkpoints are cumulative: tool results cannot be dropped")
    if not set(previous.consumed_queue_ids) <= set(new.consumed_queue_ids):
        raise CheckpointPhaseError(
            "checkpoints are cumulative: consumed queue ids cannot be dropped"
        )
