"""Inbound (driving) ports: what HTTP / A2A / cron adapters may ask the core to do."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.pending_queue import InjectionMode, PendingInput
from agent_harness.domain.session import Session, SessionBranch


@dataclass(frozen=True, slots=True)
class RunTurnCommand:
    """Note: no user_id field — identity comes only from ``AuthContext``."""

    session_id: str
    content: str
    parent_node_id: str | None = None  # set to edit/regenerate from an earlier node
    #: start a new root node on a fresh branch (edit of the session's first message);
    #: mutually exclusive with ``parent_node_id``
    fork_from_root: bool = False
    attachment_ids: tuple[str, ...] = ()
    #: opaque UI options for the consumer's TurnPlanner (spec §18); never identity
    client_options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TurnAccepted:
    session_id: str
    turn_id: str


@runtime_checkable
class RunTurnUseCase(Protocol):
    async def start_turn(self, auth: AuthContext, command: RunTurnCommand) -> TurnAccepted: ...

    async def cancel_turn(self, auth: AuthContext, session_id: str) -> None: ...

    async def resume_turn(self, auth: AuthContext, session_id: str) -> TurnAccepted | None:
        """Recover an interrupted turn from its latest checkpoint, if any."""
        ...

    async def submit_hitl_response(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        choice: str,
        decision: str | None = None,
    ) -> None:
        """``decision`` ("approve" | "reject" | "cancel") is authoritative when given."""
        ...


@runtime_checkable
class BranchUseCase(Protocol):
    async def list_branches(self, auth: AuthContext, session_id: str) -> list[SessionBranch]: ...

    async def switch_branch(
        self, auth: AuthContext, session_id: str, leaf_node_id: str
    ) -> Session: ...


@runtime_checkable
class QueueUseCase(Protocol):
    async def enqueue(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        injection_mode: InjectionMode = InjectionMode.NEXT_ITER,
        attachment_ids: Sequence[str] = (),
    ) -> PendingInput: ...

    async def edit(
        self,
        auth: AuthContext,
        session_id: str,
        pending_id: str,
        *,
        content: str | None = None,
        injection_mode: InjectionMode | None = None,
    ) -> PendingInput: ...

    async def cancel(self, auth: AuthContext, session_id: str, pending_id: str) -> PendingInput: ...

    async def force_steer(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput: ...
