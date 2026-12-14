"""Persistence ports. Every method takes the verified ``AuthContext`` first and
implementations MUST scope every read/write to ``auth.user_id``. Resources owned
by another tenant are reported as ``NotFoundError`` subclasses.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from agent_harness.domain.artifact import ArtifactRef, AttachmentStatus, PresignedTicket
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.pending_queue import InjectionMode, PendingInput, PendingStatus
from agent_harness.domain.session import (
    Session,
    SessionBranch,
    SessionNode,
    TurnCheckpoint,
    TurnStatus,
)
from agent_harness.domain.skill import SkillDefinition


@runtime_checkable
class SessionStorePort(Protocol):
    """Append-only session tree + 4-phase checkpoints + cross-session queries."""

    # -- sessions
    async def create_session(
        self, auth: AuthContext, *, title: str = "New Chat", session_id: str | None = None
    ) -> Session: ...

    async def get_session(self, auth: AuthContext, session_id: str) -> Session: ...

    async def update_session_status(
        self,
        auth: AuthContext,
        session_id: str,
        status: TurnStatus,
        *,
        active_turn_id: str | None = None,
        expected_revision: int | None = None,
    ) -> Session: ...

    async def list_sessions(
        self, auth: AuthContext, *, limit: int = 50, offset: int = 0
    ) -> list[Session]: ...

    async def search_sessions(
        self, auth: AuthContext, query: str, *, limit: int = 20
    ) -> list[Session]: ...

    async def read_session(
        self, auth: AuthContext, session_id: str, *, max_nodes: int | None = None
    ) -> list[SessionNode]: ...

    # -- tree
    async def append_node(self, auth: AuthContext, node: SessionNode) -> SessionNode: ...

    async def get_node(self, auth: AuthContext, session_id: str, node_id: str) -> SessionNode: ...

    async def get_active_path(
        self, auth: AuthContext, session_id: str, leaf_id: str | None = None
    ) -> list[SessionNode]: ...

    async def move_leaf(
        self, auth: AuthContext, session_id: str, target_node_id: str
    ) -> Session: ...

    async def list_branches(self, auth: AuthContext, session_id: str) -> list[SessionBranch]: ...

    # -- checkpoints
    async def save_checkpoint(self, auth: AuthContext, ckpt: TurnCheckpoint) -> TurnCheckpoint: ...

    async def get_checkpoint(self, auth: AuthContext, turn_id: str) -> TurnCheckpoint: ...

    async def get_latest_checkpoint(
        self, auth: AuthContext, session_id: str
    ) -> TurnCheckpoint | None: ...


@runtime_checkable
class PendingQueuePort(Protocol):
    """Pending input queue persisted in ``pending_inputs`` (spec §5.3)."""

    async def enqueue(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        injection_mode: InjectionMode = InjectionMode.NEXT_ITER,
        attachment_ids: Sequence[str] = (),
    ) -> PendingInput: ...

    async def get_pending(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput: ...

    async def list_pending(
        self, auth: AuthContext, session_id: str, *, status: PendingStatus | None = None
    ) -> list[PendingInput]: ...

    async def update_pending(
        self,
        auth: AuthContext,
        session_id: str,
        pending_id: str,
        *,
        content: str | None = None,
        injection_mode: InjectionMode | None = None,
    ) -> PendingInput: ...

    async def cancel_pending(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput: ...

    async def consume_pending(
        self,
        auth: AuthContext,
        session_id: str,
        *,
        turn_id: str,
        modes: Sequence[InjectionMode] | None = None,
    ) -> list[PendingInput]:
        """Atomically flip ``queued`` items (FIFO) to ``consumed`` and return them."""
        ...


@runtime_checkable
class ArtifactStorePort(Protocol):
    """MinIO primary with transparent PG ``artifact_blobs`` fallback (spec §8.1)."""

    async def put_bytes(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        virtual_path: str,
        data: bytes,
        content_type: str,
        *,
        node_id: str | None = None,
    ) -> ArtifactRef: ...

    async def get_bytes(self, auth: AuthContext, artifact_id: str) -> bytes: ...

    async def get_ref(self, auth: AuthContext, artifact_id: str) -> ArtifactRef: ...

    async def list_visible(
        self, auth: AuthContext, session_id: str, branch_ids: Sequence[str], *, prefix: str = "/"
    ) -> list[ArtifactRef]:
        """Artifacts on the ancestor chain of the active branch only (spec §5.1)."""
        ...

    async def set_ingest_status(
        self, auth: AuthContext, artifact_id: str, status: AttachmentStatus
    ) -> ArtifactRef: ...

    async def issue_scoped_upload_ticket(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        filename: str,
        ttl_seconds: int = 300,
    ) -> PresignedTicket: ...

    async def issue_scoped_read_url(
        self, auth: AuthContext, artifact_id: str, ttl_seconds: int = 120
    ) -> PresignedTicket: ...


@runtime_checkable
class SkillRegistryPort(Protocol):
    async def list_effective_skills(self, auth: AuthContext) -> list[SkillDefinition]:
        """AAA-filtered, layer-resolved skills (bodies may be omitted)."""
        ...

    async def load_skill(self, auth: AuthContext, name: str) -> SkillDefinition: ...

    async def save_user_skill(
        self, auth: AuthContext, skill: SkillDefinition
    ) -> SkillDefinition: ...
