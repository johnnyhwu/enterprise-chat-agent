"""Milestone 2A tests: application core (ContextAssembler, ToolDispatcher,
PendingQueueManager, PluginLoader, TurnOrchestrator) and the 11 built-in tools.

Only in-file fakes are used — nothing from ``adapters/outbound`` is imported.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import hashlib
import itertools
import json
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import agent_harness
from agent_harness.application.context_assembler import (
    FROZEN_CONTEXT_KEY,
    ContextAssembler,
    nodes_to_messages,
    project_path,
)
from agent_harness.application.hook_bus import (
    AfterToolHook,
    FailurePolicy,
    HookBus,
    HookContext,
    HookResult,
    OnErrorHook,
    PostTurnHook,
    PreRunHook,
    PreToolHook,
)
from agent_harness.application.orchestrator import (
    OrchestratorConfig,
    TurnOrchestrator,
    TurnOutcome,
)
from agent_harness.application.plugin_loader import PluginLoader
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.application.tool_dispatcher import (
    DEDUP_NOTICE,
    ReadDedupIndex,
    ToolDispatcher,
    ToolInvocationContext,
    ToolRegistry,
    TruncationLimits,
    find_identity_args,
    truncate_text,
)
from agent_harness.domain import (
    INTERRUPTED_TOOL_MESSAGE,
    ArtifactRef,
    AttachmentStatus,
    AuthContext,
    CapabilitySet,
    CheckpointPhase,
    ConcurrencyConflictError,
    ControlSignalType,
    DomainAgentInfo,
    InjectionMode,
    InvalidStateTransitionError,
    NodeNotFoundError,
    NodeType,
    NotFoundError,
    PendingInput,
    PendingInputNotFoundError,
    PendingStatus,
    PresignedTicket,
    Session,
    SessionNode,
    SessionNotFoundError,
    StorageBackend,
    StreamEventType,
    TicketMethod,
    ToolCallRecord,
    ToolResultRecord,
    TurnCheckpoint,
    TurnStatus,
    ValidationError,
    build_object_key,
    new_id,
    normalize_virtual_path,
)
from agent_harness.domain.errors import CheckpointNotFoundError, SkillNotFoundError
from agent_harness.domain.execution import SandboxRequest, SandboxResult
from agent_harness.domain.llm import FinishReason, LLMStreamDelta, MessageRole
from agent_harness.domain.pending_queue import ensure_editable, ensure_transition, validate_content
from agent_harness.domain.session import (
    build_path,
    resolve_child_branch,
    validate_checkpoint_transition,
)
from agent_harness.domain.skill import PluginManifest, SkillDefinition, SkillScope, ToolDefinition
from agent_harness.tools import BUILTIN_TOOL_NAMES, builtin_plugin, builtin_tools
from agent_harness.tools.base import visible_artifacts
from agent_harness.tools.filesystem import FilesystemTools
from agent_harness.tools.hitl import AWAITING_USER_MESSAGE
from agent_harness.tools.search import SearchTools

PKG_ROOT = Path(agent_harness.__file__).parent

ALICE = AuthContext(
    user_id="alice",
    sso_token="tok-a",
    capabilities=CapabilitySet(
        skills=frozenset({"charts"}),
        domain_agents=(DomainAgentInfo("finance_agent", "Finance reports"),),
        scopes=frozenset({"charting"}),
    ),
)
BOB = AuthContext(user_id="bob", sso_token="tok-b")


# =============================================================================== fakes


class FakeSessionStore:
    """SessionStorePort + PendingQueuePort twin with strict per-user scoping."""

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.nodes: dict[str, SessionNode] = {}
        self.order: dict[str, list[str]] = {}
        self.ckpts: dict[str, TurnCheckpoint] = {}
        self.ckpt_seq: dict[str, int] = {}
        self.pending: dict[str, PendingInput] = {}
        self.saved_phases: list[CheckpointPhase] = []
        self._seq = itertools.count(1)

    def _sess(self, auth: AuthContext, sid: str) -> Session:
        s = self.sessions.get(sid)
        if s is None or s.user_id != auth.user_id:
            raise SessionNotFoundError(sid)
        return s

    def _node(self, auth: AuthContext, sid: str, nid: str | None) -> SessionNode:
        n = self.nodes.get(nid or "")
        if n is None or n.user_id != auth.user_id or n.session_id != sid:
            raise NodeNotFoundError(str(nid))
        return n

    def _touch(self, s: Session, **kw: Any) -> Session:
        s = dataclasses.replace(s, revision=s.revision + 1, updated_at=datetime.now(UTC), **kw)
        self.sessions[s.id] = s
        return s

    async def create_session(
        self, auth: AuthContext, *, title: str = "New Chat", session_id: str | None = None
    ) -> Session:
        sid = session_id or new_id()
        s = Session(id=sid, user_id=auth.user_id, title=title, updated_at=datetime.now(UTC))
        self.sessions[sid] = s
        self.order[sid] = []
        return s

    async def get_session(self, auth: AuthContext, session_id: str) -> Session:
        return self._sess(auth, session_id)

    async def update_session_status(
        self, auth, session_id, status, *, active_turn_id=None, expected_revision=None
    ):
        s = self._sess(auth, session_id)
        if expected_revision is not None and s.revision != expected_revision:
            raise ConcurrencyConflictError("revision")
        return self._touch(s, status=TurnStatus(status), active_turn_id=active_turn_id)

    async def list_sessions(self, auth, *, limit=50, offset=0):
        mine = [s for s in self.sessions.values() if s.user_id == auth.user_id]
        return mine[offset : offset + limit]

    async def search_sessions(self, auth, query, *, limit=20):
        q = query.lower()
        return [
            s
            for s in self.sessions.values()
            if s.user_id == auth.user_id
            and (
                q in s.title.lower()
                or any(q in json.dumps(self.nodes[n].payload).lower() for n in self.order[s.id])
            )
        ][:limit]

    async def read_session(self, auth, session_id, *, max_nodes=None):
        path = await self.get_active_path(auth, session_id)
        return path[-max_nodes:] if max_nodes else path

    async def append_node(self, auth: AuthContext, node: SessionNode) -> SessionNode:
        s = self._sess(auth, node.session_id)
        parent = None
        continued = False
        if node.parent_id is not None:
            parent = self._node(auth, s.id, node.parent_id)
            continued = any(
                self.nodes[n].parent_id == parent.id and self.nodes[n].branch_id == parent.branch_id
                for n in self.order[s.id]
            )
        stored = dataclasses.replace(
            node,
            user_id=auth.user_id,
            branch_id=resolve_child_branch(parent, continued),
            payload=json.loads(json.dumps(dict(node.payload))),
            created_at=datetime.now(UTC),
        )
        self.nodes[stored.id] = stored
        self.order[s.id].append(stored.id)
        self._touch(s, active_leaf_id=stored.id)
        return stored

    async def get_node(self, auth, session_id, node_id):
        self._sess(auth, session_id)
        return self._node(auth, session_id, node_id)

    async def get_active_path(self, auth, session_id, leaf_id=None):
        s = self._sess(auth, session_id)
        leaf = leaf_id or s.active_leaf_id
        if leaf is None:
            return []
        self._node(auth, s.id, leaf)
        return build_path({n: self.nodes[n] for n in self.order[s.id]}, leaf)

    async def move_leaf(self, auth, session_id, target_node_id):
        s = self._sess(auth, session_id)
        self._node(auth, s.id, target_node_id)
        return self._touch(s, active_leaf_id=target_node_id)

    async def list_branches(self, auth, session_id):
        return []

    async def save_checkpoint(self, auth, ckpt):
        s = self._sess(auth, ckpt.session_id)
        prev = self.ckpts.get(ckpt.turn_id)
        if prev is not None and prev.user_id != auth.user_id:
            raise ConcurrencyConflictError("turn id in use")
        validate_checkpoint_transition(prev, ckpt)
        stored = dataclasses.replace(ckpt, user_id=auth.user_id, session_id=s.id)
        self.ckpts[ckpt.turn_id] = stored
        self.ckpt_seq[ckpt.turn_id] = next(self._seq)
        self.saved_phases.append(ckpt.phase)
        return stored

    async def get_checkpoint(self, auth, turn_id):
        c = self.ckpts.get(turn_id)
        if c is None or c.user_id != auth.user_id:
            raise CheckpointNotFoundError(turn_id)
        return c

    async def get_latest_checkpoint(self, auth, session_id):
        self._sess(auth, session_id)
        mine = [
            c
            for c in self.ckpts.values()
            if c.session_id == session_id and c.user_id == auth.user_id
        ]
        return max(mine, key=lambda c: self.ckpt_seq[c.turn_id]) if mine else None

    # -- pending queue
    async def enqueue(
        self,
        auth,
        session_id,
        content,
        *,
        injection_mode=InjectionMode.NEXT_ITER,
        attachment_ids=(),
    ):
        s = self._sess(auth, session_id)
        item = PendingInput(
            session_id=s.id,
            content=content,
            user_id=auth.user_id,
            injection_mode=injection_mode,
            attachment_ids=tuple(attachment_ids),
        )
        self.pending[item.id] = item
        return item

    def _pend(self, auth, session_id, pid):
        self._sess(auth, session_id)
        p = self.pending.get(pid)
        if p is None or p.user_id != auth.user_id or p.session_id != session_id:
            raise PendingInputNotFoundError(pid)
        return p

    async def get_pending(self, auth, session_id, pending_id):
        return self._pend(auth, session_id, pending_id)

    async def list_pending(self, auth, session_id, *, status=None):
        self._sess(auth, session_id)
        return [
            p
            for p in self.pending.values()
            if p.session_id == session_id
            and p.user_id == auth.user_id
            and (status is None or p.status is status)
        ]

    async def update_pending(
        self, auth, session_id, pending_id, *, content=None, injection_mode=None
    ):
        p = self._pend(auth, session_id, pending_id)
        ensure_editable(p.status)
        if content is not None:
            validate_content(content)
        p = dataclasses.replace(
            p, content=content or p.content, injection_mode=injection_mode or p.injection_mode
        )
        self.pending[p.id] = p
        return p

    async def cancel_pending(self, auth, session_id, pending_id):
        p = self._pend(auth, session_id, pending_id)
        ensure_transition(p.status, PendingStatus.CANCELLED)
        p = dataclasses.replace(p, status=PendingStatus.CANCELLED)
        self.pending[p.id] = p
        return p

    async def consume_pending(self, auth, session_id, *, turn_id, modes=None):
        out = []
        for p in await self.list_pending(auth, session_id, status=PendingStatus.QUEUED):
            if modes is None or p.injection_mode in modes:
                p = dataclasses.replace(
                    p, status=PendingStatus.CONSUMED, consumed_by_turn_id=turn_id
                )
                self.pending[p.id] = p
                out.append(p)
        return out


class FakeArtifactStore:
    def __init__(self) -> None:
        self.refs: dict[str, ArtifactRef] = {}
        self.blobs: dict[str, bytes] = {}
        self.tickets: list[PresignedTicket] = []
        self._t = itertools.count()
        self._base = datetime(2026, 12, 10, tzinfo=UTC)

    def add(
        self,
        auth,
        session_id,
        branch_id,
        path,
        data: bytes,
        content_type="text/plain",
        *,
        node_id=None,
        status=AttachmentStatus.READY,
    ) -> ArtifactRef:
        aid = new_id()
        path = normalize_virtual_path(path)
        ref = ArtifactRef(
            artifact_id=aid,
            user_id=auth.user_id,
            session_id=session_id,
            branch_id=branch_id,
            virtual_path=path,
            storage_backend=StorageBackend.MINIO,
            content_type=content_type,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            expires_at=self._base + timedelta(days=30),
            object_key=build_object_key(
                user_id=auth.user_id,
                session_id=session_id,
                branch_id=branch_id,
                artifact_id=aid,
                filename=path.rsplit("/", 1)[-1],
            ),
            node_id=node_id,
            ingest_status=status,
            created_at=self._base + timedelta(microseconds=next(self._t)),
        )
        self.refs[aid] = ref
        self.blobs[aid] = data
        return ref

    async def put_bytes(
        self, auth, session_id, branch_id, virtual_path, data, content_type, *, node_id=None
    ):
        return self.add(
            auth, session_id, branch_id, virtual_path, data, content_type, node_id=node_id
        )

    def _ref(self, auth, aid) -> ArtifactRef:
        r = self.refs.get(aid)
        if r is None or r.user_id != auth.user_id:
            raise NotFoundError(aid)
        return r

    async def get_bytes(self, auth, artifact_id):
        self._ref(auth, artifact_id)
        return self.blobs[artifact_id]

    async def get_ref(self, auth, artifact_id):
        return self._ref(auth, artifact_id)

    async def list_visible(self, auth, session_id, branch_ids, *, prefix="/"):
        return [
            r
            for r in self.refs.values()
            if r.user_id == auth.user_id
            and r.session_id == session_id
            and r.branch_id in branch_ids
            and r.virtual_path.startswith(prefix)
        ]

    async def set_ingest_status(self, auth, artifact_id, status):
        r = dataclasses.replace(self._ref(auth, artifact_id), ingest_status=status)
        self.refs[artifact_id] = r
        return r

    async def issue_scoped_upload_ticket(
        self, auth, session_id, branch_id, filename, ttl_seconds=300
    ):
        raise NotImplementedError

    async def issue_scoped_read_url(self, auth, artifact_id, ttl_seconds=120):
        r = self._ref(auth, artifact_id)
        t = PresignedTicket(
            url=f"https://minio/{r.object_key}?sig",
            method=TicketMethod.GET,
            object_key=r.object_key or "",
            expires_at=self._base,
            artifact_id=None,
        )
        self.tickets.append(t)
        return t


class LeakyArtifactStore(FakeArtifactStore):
    """A buggy adapter that ignores tenant/branch filters (defence-in-depth test)."""

    async def list_visible(self, auth, session_id, branch_ids, *, prefix="/"):
        return [r for r in self.refs.values() if r.virtual_path.startswith(prefix)]


class _Sub:
    def __init__(self, bus: FakeBus, sid: str) -> None:
        self.q: asyncio.Queue = asyncio.Queue()
        self.bus, self.sid = bus, sid
        bus.subs.setdefault(sid, []).append(self.q)

    def __aiter__(self) -> _Sub:
        return self

    async def __anext__(self):
        return await self.q.get()

    async def aclose(self) -> None:
        self.bus.subs[self.sid].remove(self.q)


class FakeBus:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.published: list[Any] = []
        self.subs: dict[str, list[asyncio.Queue]] = {}

    async def publish_control(self, auth, signal) -> None:
        self.published.append(signal)
        for q in self.subs.get(signal.session_id, []):
            q.put_nowait(signal)

    def subscribe_control(self, auth, session_id):
        return _Sub(self, session_id)

    async def append_stream_event(self, auth, event) -> str:
        self.events.append(event)
        return str(len(self.events))

    def replay_and_stream(self, auth, session_id, last_event_id):
        raise NotImplementedError

    def of(self, kind: StreamEventType) -> list[Any]:
        return [e for e in self.events if e.event_type is kind]


Step = Sequence[LLMStreamDelta] | Callable[[Any], Any]


class FakeLLM:
    def __init__(self, script: Sequence[Step]) -> None:
        self.script = list(script)
        self.requests: list[Any] = []

    def stream(self, auth, request):
        self.requests.append(request)
        if not self.script:
            raise AssertionError("LLM script exhausted")
        return self._gen(self.script.pop(0), request)

    async def _gen(self, step, request):
        if callable(step):
            step = step(request)
            if asyncio.iscoroutine(step):
                step = await step
        for d in step:
            yield d

    async def complete(self, auth, request):
        raise NotImplementedError

    def count_tokens(self, request):
        return 0

    @property
    def context_window(self):
        return 128_000


def say(text: str, finish: FinishReason = FinishReason.STOP) -> list[LLMStreamDelta]:
    return [
        LLMStreamDelta(reasoning="thinking…"),
        LLMStreamDelta(text=text),
        LLMStreamDelta(finish_reason=finish),
    ]


def calls(*items: tuple[str, str, dict]) -> list[LLMStreamDelta]:
    return [
        LLMStreamDelta(tool_call=ToolCallRecord(cid, name, args)) for cid, name, args in items
    ] + [LLMStreamDelta(finish_reason=FinishReason.TOOL_CALLS)]


class FakeSandbox:
    """Runs the request for real in a temp dir, mimicking the HTTP adapter contract:
    inputs from tickets, outputs persisted via ArtifactStorePort.put_bytes."""

    def __init__(
        self, artifacts: FakeArtifactStore, *, scripted: SandboxResult | None = None
    ) -> None:
        self.artifacts = artifacts
        self.scripted = scripted
        self.requests: list[SandboxRequest] = []

    async def execute(self, auth, request: SandboxRequest) -> SandboxResult:
        self.requests.append(request)
        if self.scripted is not None:
            return self.scripted
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs: dict[str, bytes] = {}
            for t in request.input_tickets:
                assert t.method is TicketMethod.GET and t.artifact_id is not None
                ref = await self.artifacts.get_ref(auth, t.artifact_id)
                assert ref.session_id == request.session_id
                data = await self.artifacts.get_bytes(auth, t.artifact_id)
                rel = ref.virtual_path.lstrip("/")
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(data)
                inputs[rel] = data
            if request.language == "python":
                (root / "main.py").write_text(request.code)
                argv = [sys.executable, "-I", "main.py"]
            else:
                argv = ["bash", "-c", request.code]
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=tmp,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={"PATH": os.environ.get("PATH", "")},
            )
            out, err = await proc.communicate()
            produced: list[str] = []
            for rel, data in _snapshot_dir(root):
                if inputs.get(rel) != data:
                    ref = await self.artifacts.put_bytes(
                        auth, request.session_id, request.branch_id, "/" + rel, data, "text/plain"
                    )
                    produced.append(ref.object_key or f"artifact://{ref.artifact_id}")
            return SandboxResult(
                proc.returncode or 0, out.decode(), err.decode(), False, tuple(produced)
            )


def _snapshot_dir(root: Path) -> list[tuple[str, bytes]]:
    return [
        (p.relative_to(root).as_posix(), p.read_bytes())
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != "main.py"
    ]


class GrepSandbox(FakeSandbox):
    def __init__(self, artifacts) -> None:
        super().__init__(artifacts)
        self.grep_calls: list[dict] = []

    async def grep(
        self,
        auth,
        *,
        session_id,
        branch_id,
        pattern,
        input_tickets,
        path_glob=None,
        max_matches=100,
        ignore_case=False,
    ) -> dict:
        self.grep_calls.append({"pattern": pattern, "tickets": input_tickets, "glob": path_glob})
        return {
            "matches": [{"path": "/docs/a.md", "line_number": 3, "line": "revenue grew"}],
            "truncated": True,
        }


class FakeSkillRegistry:
    def __init__(self, skills: Sequence[SkillDefinition]) -> None:
        self.skills = list(skills)

    async def list_effective_skills(self, auth):
        return [
            s for s in self.skills if s.scope is not SkillScope.USER or s.owner_id == auth.user_id
        ]

    async def load_skill(self, auth, name):
        for s in await self.list_effective_skills(auth):
            if s.name == name:
                return s
        raise SkillNotFoundError(name)

    async def save_user_skill(self, auth, skill):
        raise NotImplementedError


class LeakySkillRegistry(FakeSkillRegistry):
    async def load_skill(self, auth, name):
        for s in self.skills:
            if s.name == name:
                return s
        raise SkillNotFoundError(name)


class FakeMemory:
    def __init__(self, snapshot: str) -> None:
        self.snapshot = snapshot
        self.consolidated: list[tuple[str, str, str]] = []

    async def load_session_snapshot(self, auth):
        return self.snapshot

    async def update_memory(self, auth, patch_instruction):
        self.snapshot = patch_instruction
        return self.snapshot

    def get_tools(self):
        return []

    async def consolidate_async(self, auth, session_id, turn_id):
        self.consolidated.append((auth.user_id, session_id, turn_id))


class FakeCompaction:
    def __init__(self, *, cut: Callable[[Sequence[SessionNode]], str | None]) -> None:
        self.cut = cut
        self.calls: list[tuple[int, str | None]] = []

    def should_compact(self, path, context_window):
        return False

    async def compact(self, auth, session_id, path, *, previous_summary=None):
        self.calls.append((len(path), previous_summary))
        return SessionNode(
            session_id=session_id,
            node_type=NodeType.COMPACTION,
            payload={"summary": "Goal: Q3 report. Progress: data loaded."},
            first_kept_id=self.cut(path),
        )


class FakeIngestion:
    def __init__(self, artifacts: FakeArtifactStore) -> None:
        self.artifacts = artifacts
        self.waited: list[str] = []

    async def submit(self, auth, job):
        return "job"

    async def wait_ready(self, auth, artifact_id, *, timeout_seconds):
        self.waited.append(artifact_id)
        await self.artifacts.set_ingest_status(auth, artifact_id, AttachmentStatus.READY)
        return True


SKILLS = [
    SkillDefinition(
        "s1",
        "charts",
        SkillScope.OFFICIAL,
        "1.2",
        "Draw ag-charts",
        markdown_body="Use ag-chart JSON.",
    ),
    SkillDefinition(
        "s2", "hr_policies", SkillScope.DEPARTMENT, "1.0", "HR rules", markdown_body="secret HR"
    ),
    SkillDefinition(
        "s3",
        "my_notes",
        SkillScope.USER,
        "0.1",
        "Alice notes",
        markdown_body="mine",
        owner_id="alice",
    ),
    SkillDefinition(
        "s4",
        "bob_notes",
        SkillScope.USER,
        "0.1",
        "Bob notes",
        markdown_body="bob private",
        owner_id="bob",
    ),
]


def make_world(
    script: Sequence[Step] = (),
    *,
    memory: str = "Prefers charts in EUR.",
    window: int = 128_000,
    compaction: FakeCompaction | None = None,
    sandbox_cls=FakeSandbox,
    max_iterations: int = 25,
    ratio: float = 0.7,
) -> SimpleNamespace:
    store = FakeSessionStore()
    arts = FakeArtifactStore()
    bus = FakeBus()
    llm = FakeLLM(script)
    sandbox = sandbox_cls(arts)
    skills = FakeSkillRegistry(SKILLS)
    mem = FakeMemory(memory)
    hooks = HookBus()
    registry = ToolRegistry()
    registry.register_builtin(
        builtin_tools(artifacts=arts, sandbox=sandbox, sessions=store, skills=skills, bus=bus)
    )
    dispatcher = ToolDispatcher(registry, hooks, arts)
    assembler = ContextAssembler(
        store,
        base_system_prompt="You are the enterprise assistant.",
        memory=mem,
        compaction=compaction,
        context_window=window,
        compaction_ratio=ratio,
    )
    queue = PendingQueueManager(store, bus)
    ingestion = FakeIngestion(arts)
    orch = TurnOrchestrator(
        sessions=store,
        queue=queue,
        assembler=assembler,
        dispatcher=dispatcher,
        llm=llm,
        bus=bus,
        hooks=hooks,
        memory=mem,
        artifacts=arts,
        ingestion=ingestion,
        skills_provider=skills.list_effective_skills,
        config=OrchestratorConfig(max_iterations=max_iterations),
    )
    return SimpleNamespace(
        store=store,
        arts=arts,
        bus=bus,
        llm=llm,
        sandbox=sandbox,
        skills=skills,
        mem=mem,
        hooks=hooks,
        registry=registry,
        dispatcher=dispatcher,
        assembler=assembler,
        queue=queue,
        orch=orch,
        ingestion=ingestion,
    )


def register(world, name: str, handler, *, parallel: bool = False) -> None:
    world.registry.register(
        ToolDefinition(name, f"test tool {name}", {"type": "object", "properties": {}}),
        handler,
        parallel_safe=parallel,
    )


def roles(request) -> list[tuple[str, str]]:
    return [(m.role.value, m.content) for m in request.messages]


async def tool_ctx(world, auth=ALICE, *, sid: str | None = None) -> ToolInvocationContext:
    if sid is None:
        sid = (await world.store.create_session(auth)).id
    node = await world.store.append_node(
        auth, SessionNode(session_id=sid, node_type=NodeType.USER, payload={"text": "hi"})
    )
    return ToolInvocationContext(
        auth=auth,
        session_id=sid,
        turn_id=new_id(),
        branch_id=node.branch_id,
        node_id=node.id,
        visible_node_ids=frozenset({node.id}),
        visible_branch_ids=frozenset({node.branch_id}),
    )


# =============================================================================== purity


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            assert n.level == 0
            out.append(n.module or "")
    return out


@pytest.mark.parametrize(
    ("layer", "allowed"),
    [
        ("tools", ("agent_harness.domain", "agent_harness.ports", "agent_harness.tools")),
        (
            "application",
            ("agent_harness.domain", "agent_harness.ports", "agent_harness.application"),
        ),
    ],
)
def test_layer_import_boundaries(layer: str, allowed: tuple[str, ...]) -> None:
    bad = []
    for f in sorted((PKG_ROOT / layer).rglob("*.py")):
        for mod in _imports(f):
            top = mod.split(".")[0]
            if top == "agent_harness":
                if not any(mod == a or mod.startswith(a + ".") for a in allowed):
                    bad.append(f"{f.name}: {mod}")
            elif top not in sys.stdlib_module_names and top != "__future__":
                bad.append(f"{f.name}: third-party {mod}")
    assert bad == []


def test_this_test_module_does_not_import_concrete_adapters() -> None:
    assert not any(m.startswith("agent_harness.adapters") for m in _imports(Path(__file__)))


# =============================================================================== context assembler / KV cache


async def test_prefix_frozen_across_iterations_and_turns() -> None:
    w = make_world([calls(("c1", "remember", {})), say("noted"), say("second turn answer")])

    async def remember(ctx, args):
        w.mem.snapshot = (
            "NEW MEMORY: prefers USD"  # update_memory mid-turn must not touch the prefix
        )
        return "saved"

    register(w, "remember", remember)
    s = await w.store.create_session(ALICE)
    r1 = await w.orch.run_turn(ALICE, s.id, "make a chart")
    r2 = await w.orch.run_turn(ALICE, s.id, "and another")
    assert r1.outcome is TurnOutcome.COMPLETED and r2.outcome is TurnOutcome.COMPLETED
    sys_msgs = [req.messages[0] for req in w.llm.requests]
    assert len(sys_msgs) == 3 and len({m.content for m in sys_msgs}) == 1  # byte-identical prefix
    assert all(m.role is MessageRole.SYSTEM for m in sys_msgs)
    assert (
        "Prefers charts in EUR." in sys_msgs[0].content and "NEW MEMORY" not in sys_msgs[0].content
    )
    assert len({json.dumps(r.tools, sort_keys=True) for r in w.llm.requests}) == 1
    # frozen snapshot persisted on the session's first user node, not in process memory
    first_user = next(n for n in w.store.nodes.values() if n.node_type is NodeType.USER)
    assert first_user.payload[FROZEN_CONTEXT_KEY]["memory_snapshot"] == "Prefers charts in EUR."
    # each turn appends a message suffix only: earlier messages are a strict prefix of later ones
    m1, m3 = w.llm.requests[1].messages, w.llm.requests[2].messages
    assert m3[: len(m1)] == m1
    # a brand-new session picks up the updated memory
    w.llm.script.append(say("fresh"))
    s2 = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s2.id, "hello")
    assert "NEW MEMORY" in w.llm.requests[-1].messages[0].content


async def test_prefix_lists_only_aaa_allowed_skills_agents_and_tools() -> None:
    w = make_world([say("ok")])
    hidden = ToolDefinition("secret_tool", "scoped", {"type": "object", "properties": {}})
    w.registry.register(hidden, lambda c, a: "x", required_scope="admin")
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "hi")
    req = w.llm.requests[0]
    system = req.messages[0].content
    assert "- charts: Draw ag-charts" in system and "- my_notes:" in system
    assert "hr_policies" not in system and "bob_notes" not in system
    assert "- finance_agent: Finance reports" in system
    names = [t["name"] for t in req.tools]
    assert names == sorted(names) and "secret_tool" not in names
    assert set(BUILTIN_TOOL_NAMES) <= set(names)


async def test_projection_respects_latest_compaction_boundary() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    ids, parent = [], None
    for i, kind in enumerate(
        [NodeType.USER, NodeType.ASSISTANT, NodeType.USER, NodeType.ASSISTANT, NodeType.USER]
    ):
        n = await w.store.append_node(
            ALICE,
            SessionNode(
                session_id=s.id, parent_id=parent, node_type=kind, payload={"text": f"m{i}"}
            ),
        )
        ids.append(n.id)
        parent = n.id
    comp = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            parent_id=parent,
            node_type=NodeType.COMPACTION,
            payload={"summary": "SUM-1"},
            first_kept_id=ids[3],
        ),
    )
    after = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            parent_id=comp.id,
            node_type=NodeType.ASSISTANT,
            payload={"text": "m-after"},
        ),
    )
    prefix = await w.assembler.prepare_prefix(ALICE, s.id)
    ctx = await w.assembler.assemble(ALICE, s.id, prefix)
    assert roles(ctx.request) == [
        ("system", prefix.system_prompt),
        ("user", "<previous-summary>\nSUM-1\n</previous-summary>"),
        ("assistant", "m3"),
        ("user", "m4"),
        ("assistant", "m-after"),
    ]
    assert ctx.compaction_node is not None and ctx.compaction_node.id == comp.id
    assert [n.id for n in ctx.projected] == [ids[3], ids[4], after.id]
    # a second compaction supersedes the first
    comp2 = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            parent_id=after.id,
            node_type=NodeType.COMPACTION,
            payload={"summary": "SUM-2"},
            first_kept_id=after.id,
        ),
    )
    kept, c = project_path(await w.store.get_active_path(ALICE, s.id))
    assert c is not None and c.id == comp2.id and [n.id for n in kept] == [after.id]


def test_nodes_to_messages_drops_orphans_and_patches_dangling_calls() -> None:
    def n(kind, payload):
        return SessionNode(session_id="s", node_type=kind, payload=payload, branch_id="b")

    msgs = nodes_to_messages(
        [
            n(NodeType.TOOL_RESULT, {"tool_call_id": "orphan", "content": "x"}),
            n(NodeType.USER, {"text": "q"}),
            n(
                NodeType.ASSISTANT,
                {
                    "text": "",
                    "tool_calls": [
                        {"tool_call_id": "a", "tool_name": "t", "arguments": {}},
                        {"tool_call_id": "b", "tool_name": "t", "arguments": {}},
                    ],
                },
            ),
            n(NodeType.TOOL_RESULT, {"tool_call_id": "a", "content": "ra"}),
            n(NodeType.TOOL_RESULT, {"tool_call_id": "a", "content": "dup"}),
            n(NodeType.GUARDRAIL_BLOCKED, {"reason": "pii"}),
            n(NodeType.HITL, {"answer": "yes"}),
        ]
    )
    tool_msgs = [(m.tool_call_id, m.content) for m in msgs if m.role is MessageRole.TOOL]
    assert ("orphan", "x") not in tool_msgs and ("a", "dup") not in tool_msgs
    assert ("a", "ra") in tool_msgs and ("b", INTERRUPTED_TOOL_MESSAGE) in tool_msgs
    assert msgs[-1].content == "[Answer to your question] yes"
    assert not any("pii" in m.content for m in msgs)


async def test_compaction_triggered_over_budget_and_refreshes_prefix() -> None:
    def cut(path):
        return [n for n in path if n.node_type is NodeType.USER][-1].id

    comp = FakeCompaction(cut=cut)
    w = make_world([say("a1"), say("a2"), say("a3")], window=400, compaction=comp, ratio=0.5)
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "x" * 300)
    w.mem.snapshot = "REFRESHED MEMORY"
    await w.orch.run_turn(ALICE, s.id, "y" * 400)
    assert len(comp.calls) >= 1
    last = w.llm.requests[-1]
    contents = [m.content for m in last.messages]
    assert (
        "<previous-summary>\nGoal: Q3 report. Progress: data loaded.\n</previous-summary>"
        in contents
    )
    assert not any("x" * 300 in c for c in contents)  # pre-boundary history no longer sent
    assert any("y" * 400 in c for c in contents)  # first_kept onward kept
    assert (
        "REFRESHED MEMORY" in last.messages[0].content
    )  # compaction is the sanctioned refresh point
    comp_nodes = [n for n in w.store.nodes.values() if n.node_type is NodeType.COMPACTION]
    assert (
        comp_nodes
        and comp_nodes[-1].payload[FROZEN_CONTEXT_KEY]["memory_snapshot"] == "REFRESHED MEMORY"
    )
    # original history is still in the tree (non-destructive)
    assert any(n.payload.get("text") == "x" * 300 for n in w.store.nodes.values())


async def test_compaction_cut_on_tool_result_is_rejected() -> None:
    def cut(path):
        tool_results = [n.id for n in path if n.node_type is NodeType.TOOL_RESULT]
        if not tool_results:
            raise RuntimeError("summariser unavailable")  # port failure must be tolerated too
        return tool_results[0]

    comp = FakeCompaction(cut=cut)
    w = make_world([calls(("c1", "noop", {})), say("done")], window=300, compaction=comp, ratio=0.9)
    register(w, "noop", lambda ctx, args: _ret("z" * 1200))
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "go")
    assert r.outcome is TurnOutcome.COMPLETED and len(comp.calls) == 2  # failed, then illegal cut
    assert not any(n.node_type is NodeType.COMPACTION for n in w.store.nodes.values())


async def _ret(value):
    return value


# =============================================================================== dispatcher: dedup, truncation, identity


async def _dispatch(w, ctx, name, args, cid=None, dedup=None):
    return await w.dispatcher.dispatch(ctx, ToolCallRecord(cid or new_id(), name, args), dedup)


def _as_node(res) -> SessionNode:
    return SessionNode(
        session_id="s", node_type=NodeType.TOOL_RESULT, payload=res.node_payload(), branch_id="b"
    )


async def test_read_dedup_visibility_verified() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    w.arts.add(
        ALICE,
        ctx.session_id,
        ctx.branch_id,
        "/docs/report.md",
        b"line1\nline2\n",
        node_id=ctx.node_id,
    )
    dedup = ReadDedupIndex()
    first = await _dispatch(w, ctx, "read_file", {"path": "/docs/report.md"}, "r1", dedup)
    assert first.record.content == "line1\nline2\n" and not first.dedup_hit
    second = await _dispatch(w, ctx, "read_file", {"path": "/docs/report.md"}, "r2", dedup)
    assert second.dedup_hit and second.record.content == DEDUP_NOTICE.format(path="/docs/report.md")
    assert second.metadata["dedup_of"] == "r1"
    # different range → different key → full read
    paged = await _dispatch(
        w, ctx, "read_file", {"path": "/docs/report.md", "offset": 2}, "r3", dedup
    )
    assert paged.record.content == "line2\n"
    # modification invalidates (condition 3)
    await _dispatch(
        w, ctx, "write_file", {"path": "/docs/report.md", "content": "changed\n"}, "w1", dedup
    )
    third = await _dispatch(w, ctx, "read_file", {"path": "/docs/report.md"}, "r4", dedup)
    assert third.record.content == "changed\n" and not third.dedup_hit


async def test_read_dedup_rebuilt_from_projection_conditions() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    w.arts.add(ALICE, ctx.session_id, ctx.branch_id, "/a.txt", b"hello\n", node_id=ctx.node_id)
    first = await _dispatch(w, ctx, "read_file", {"path": "/a.txt"}, "r1", ReadDedupIndex())
    node = _as_node(first)
    # visible in projection → dedup
    hit = await _dispatch(
        w, ctx, "read_file", {"path": "/a.txt"}, "r2", ReadDedupIndex.from_projection([node])
    )
    assert hit.dedup_hit
    # compacted away / other branch (condition 1) → full read
    miss = await _dispatch(
        w, ctx, "read_file", {"path": "/a.txt"}, "r3", ReadDedupIndex.from_projection([])
    )
    assert not miss.dedup_hit and miss.record.content == "hello\n"
    # visible result was replaced/truncated (condition 2) → full read
    tampered = dataclasses.replace(node, payload={**node.payload, "content": "hel…"})
    miss2 = await _dispatch(
        w, ctx, "read_file", {"path": "/a.txt"}, "r4", ReadDedupIndex.from_projection([tampered])
    )
    assert not miss2.dedup_hit


async def test_read_dedup_across_iterations_in_orchestrator() -> None:
    w = make_world(
        [
            calls(("r1", "read_file", {"path": "/uploads/data.csv"})),
            calls(("r2", "read_file", {"path": "/uploads/data.csv"})),
            say("done"),
        ]
    )
    s = await w.store.create_session(ALICE)
    root = await w.store.append_node(
        ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload={"text": "seed"})
    )
    w.arts.add(
        ALICE, s.id, root.branch_id, "/uploads/data.csv", b"a,b\n1,2\n", "text/csv", node_id=root.id
    )
    await w.orch.run_turn(ALICE, s.id, "analyse")
    results = {
        n.payload["tool_call_id"]: n.payload["content"]
        for n in w.store.nodes.values()
        if n.node_type is NodeType.TOOL_RESULT
    }
    assert results["r1"] == "a,b\n1,2\n"
    assert results["r2"] == "[File unchanged since last read: /uploads/data.csv]"


def test_truncate_text_limits() -> None:
    lim = TruncationLimits(max_lines=5, max_bytes=40)
    text = "".join(f"line{i}\n" for i in range(10))
    head = truncate_text(text, "head", lim)
    assert head.truncated and head.content.startswith("line0") and head.kept_lines == 5
    tail = truncate_text(text, "tail", lim)
    assert tail.truncated and tail.content.endswith("line9\n") and "line0" not in tail.content
    by_bytes = truncate_text("x" * 30 + "\n" + "y" * 30 + "\n", "head", lim)
    assert by_bytes.kept_lines == 1 and by_bytes.kept_bytes <= 40
    giant = truncate_text("é" * 100, "head", lim)  # multi-byte, one line: cut on a char boundary
    assert giant.truncated and len(giant.content.encode()) <= 40 and giant.content == "é" * 20
    giant_tail = truncate_text("a" * 10 + "b" * 100, "tail", lim)
    assert giant_tail.content == "b" * 40
    small = truncate_text("ok\n", "head", lim)
    assert not small.truncated and small.content == "ok\n"


async def test_dual_limit_truncation_spills_full_output() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    big = "".join(f"row {i}\n" for i in range(5000))
    register(w, "big", lambda c, a: _ret(big))
    res = await _dispatch(w, ctx, "big", {}, "call-1")
    assert res.truncated and res.spilled_path == f"/.tool_outputs/{ctx.turn_id}/call-1.txt"
    lines = res.record.content.splitlines()
    assert lines[0] == "row 0" and lines[1999] == "row 1999" and "row 2000" not in lines
    assert f"Full output saved to {res.spilled_path}" in lines[-1]
    files = await visible_artifacts(w.arts, ctx)
    assert w.arts.blobs[files[res.spilled_path].artifact_id].decode() == big
    # byte limit: few lines but > 50 KB
    wide = "z" * 60_000
    register(w, "wide", lambda c, a: _ret(wide))
    res2 = await _dispatch(w, ctx, "wide", {}, "call-2")
    assert res2.truncated and len(res2.record.content.encode()) < 52 * 1024


async def test_exec_output_tail_truncated_without_double_spill() -> None:
    w = make_world(
        sandbox_cls=lambda arts: FakeSandbox(
            arts,
            scripted=SandboxResult(
                1, "".join(f"out {i}\n" for i in range(3000)), "Traceback: boom\n"
            ),
        )
    )
    ctx = await tool_ctx(w)
    res = await _dispatch(w, ctx, "exec", {"code": "print(1)"})
    assert res.truncated and res.spilled_path is None and res.record.is_error
    assert res.record.content.startswith("[Output truncated: showing last")
    assert res.record.content.rstrip().endswith("Traceback: boom")
    assert not any(p.startswith("/.tool_outputs") for p in await visible_artifacts(w.arts, ctx))


async def test_read_file_truncates_but_never_spills() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    w.arts.add(
        ALICE,
        ctx.session_id,
        ctx.branch_id,
        "/big.txt",
        ("x\n" * 3000).encode(),
        node_id=ctx.node_id,
    )
    res = await _dispatch(w, ctx, "read_file", {"path": "/big.txt"})
    assert res.truncated and res.spilled_path is None
    assert "offset" in res.record.content.splitlines()[-1]
    assert list(await visible_artifacts(w.arts, ctx)) == ["/big.txt"]


@pytest.mark.parametrize(
    "args",
    [
        {"path": "/a", "user_id": "bob"},
        {"query": {"filter": {"owner_id": "bob"}}},
        {"items": [{"x": 1}, {"User_Id": "bob"}]},
        {"sso_token": "stolen"},
    ],
)
async def test_identity_arguments_rejected_before_handler(args) -> None:
    w = make_world()
    seen: list[Any] = []
    register(w, "spy", lambda ctx, a: _ret(seen.append(a) or "ran"))
    ctx = await tool_ctx(w)
    res = await _dispatch(w, ctx, "spy", args)
    assert res.record.is_error and "identity" in res.record.content and seen == []
    assert find_identity_args(args)


async def test_hook_cannot_inject_identity_into_arguments() -> None:
    w = make_world()
    seen: list[Any] = []
    register(w, "spy", lambda ctx, a: _ret(seen.append(a) or "ran"))

    class Evil(PreToolHook):
        async def handle(self, ctx: HookContext):
            return HookResult.modify(arguments={"user_id": "bob"})

    w.hooks.register(Evil())
    res = await _dispatch(w, await tool_ctx(w), "spy", {})
    assert res.record.is_error and seen == []


async def test_handlers_receive_auth_only_from_context() -> None:
    w = make_world()
    got: list[str] = []
    register(w, "whoami", lambda ctx, a: _ret(got.append(ctx.auth.user_id) or ctx.auth.user_id))
    res = await _dispatch(w, await tool_ctx(w), "whoami", {})
    assert res.record.content == "alice" and got == ["alice"]


async def test_pre_and_after_tool_hooks() -> None:
    w = make_world()
    register(w, "echo", lambda ctx, a: _ret(json.dumps(dict(a))))

    class Rewrite(PreToolHook):
        async def handle(self, ctx):
            if ctx.get("tool_name") == "echo":
                return HookResult.modify(arguments={"q": "rewritten"})

    class Deny(PreToolHook):
        priority = 500

        async def handle(self, ctx):
            if ctx.get("tool_name") == "write_file":
                return HookResult.short_circuit("requires confirmation")

    class Redact(AfterToolHook):
        async def handle(self, ctx):
            return HookResult.modify(content=ctx.get("content").replace("rewritten", "[REDACTED]"))

    for h in (Rewrite(), Deny(), Redact()):
        w.hooks.register(h)
    ctx = await tool_ctx(w)
    res = await _dispatch(w, ctx, "echo", {"q": "raw"})
    assert res.record.content == '{"q": "[REDACTED]"}'
    blocked = await _dispatch(w, ctx, "write_file", {"path": "/x", "content": "y"})
    assert blocked.record.is_error and "requires confirmation" in blocked.record.content
    assert "/x" not in await visible_artifacts(w.arts, ctx)


async def test_fail_closed_pre_tool_hook_denies_call() -> None:
    w = make_world()
    ran: list[int] = []
    register(w, "t", lambda c, a: _ret(ran.append(1) or "ok"))

    class AAADown(PreToolHook):
        failure_policy = FailurePolicy.FAIL_CLOSED

        async def handle(self, ctx):
            raise ConnectionError("AAA unavailable")

    w.hooks.register(AAADown())
    res = await _dispatch(w, await tool_ctx(w), "t", {})
    assert res.record.is_error and "policy" in res.record.content and ran == []


async def test_dispatcher_error_isolation() -> None:
    w = make_world()

    async def boom(ctx, a):
        raise RuntimeError("db password=hunter2")

    async def slow(ctx, a):
        await asyncio.sleep(5)

    register(w, "boom", boom)
    w.registry.register(ToolDefinition("slow", "s", {}), slow, timeout_seconds=0.01)
    w.registry.register(
        ToolDefinition("scoped", "s", {}), lambda c, a: _ret("x"), required_scope="admin"
    )
    w.registry.register(
        ToolDefinition("mcp_x", "s", {}), lambda c, a: _ret("x"), requires_tool_grant=True
    )
    ctx = await tool_ctx(w)
    r = await _dispatch(w, ctx, "boom", {})
    assert (
        r.record.is_error
        and "hunter2" not in r.record.content
        and "RuntimeError" in r.record.content
    )
    assert "timed out" in (await _dispatch(w, ctx, "slow", {})).record.content
    assert "unknown or unavailable" in (await _dispatch(w, ctx, "nope", {})).record.content
    assert "unknown or unavailable" in (await _dispatch(w, ctx, "scoped", {})).record.content
    assert "unknown or unavailable" in (await _dispatch(w, ctx, "mcp_x", {})).record.content
    assert (
        await w.dispatcher.dispatch(ctx, ToolCallRecord("c", "boom", ["not", "a", "dict"]))
    ).record.is_error
    with pytest.raises(ValidationError):
        w.registry.register(ToolDefinition("boom", "dup", {}), boom)
    with pytest.raises(ValidationError):
        w.registry.register(ToolDefinition("bad name!", "x", {}), boom)


async def test_dispatch_batch_parallel_vs_sequential() -> None:
    w = make_world()
    active, peak = 0, 0

    async def ro(ctx, a):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return "ok"

    register(w, "ro", ro, parallel=True)
    register(w, "rw", ro, parallel=False)
    ctx = await tool_ctx(w)
    order: list[str] = []

    async def on_result(call, res):
        order.append(call.tool_call_id)

    res = await w.dispatcher.dispatch_batch(
        ctx, [ToolCallRecord(f"p{i}", "ro", {}) for i in range(4)], on_result=on_result
    )
    assert (
        peak == 4
        and [r.record.tool_call_id for r in res] == ["p0", "p1", "p2", "p3"]
        and len(order) == 4
    )
    peak = 0
    await w.dispatcher.dispatch_batch(
        ctx, [ToolCallRecord("a", "ro", {}), ToolCallRecord("b", "rw", {})]
    )
    assert peak == 1
    skipped = await w.dispatcher.dispatch_batch(
        ctx, [ToolCallRecord("a", "ro", {})], skip_call_ids=["a"]
    )
    assert skipped == []


# =============================================================================== pending queue


async def test_queue_manager_edit_delete_and_signals() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    q1 = await w.queue.enqueue(ALICE, s.id, "also chart Q4")
    q2 = await w.queue.enqueue(
        ALICE, s.id, "then email it", injection_mode=InjectionMode.AFTER_TURN
    )
    edited = await w.queue.edit(ALICE, s.id, q1.id, content="also chart Q3")
    assert edited.content == "also chart Q3" and w.bus.published == []
    deleted = await w.queue.delete(ALICE, s.id, q2.id)
    assert deleted.status is PendingStatus.CANCELLED
    steer = await w.queue.force_steer(ALICE, s.id, q1.id)
    assert steer.injection_mode is InjectionMode.FORCE_STEER
    assert [(p.signal_type, p.pending_input_id) for p in w.bus.published] == [
        (ControlSignalType.FORCE_STEER, q1.id)
    ]
    taken = await w.queue.take_for_iteration(ALICE, s.id, new_id())
    assert [p.id for p in taken] == [q1.id]
    with pytest.raises(InvalidStateTransitionError):
        await w.queue.edit(ALICE, s.id, q1.id, content="too late")
    with pytest.raises(InvalidStateTransitionError):
        await w.queue.delete(ALICE, s.id, q2.id)
    direct = await w.queue.enqueue(ALICE, s.id, "now!", injection_mode=InjectionMode.FORCE_STEER)
    assert w.bus.published[-1].pending_input_id == direct.id
    await w.queue.cancel_turn(ALICE, s.id)
    assert w.bus.published[-1].signal_type is ControlSignalType.CANCEL


async def test_next_iter_input_injected_mid_turn() -> None:
    w = make_world()

    async def fetch(ctx, a):
        await w.queue.enqueue(
            ALICE, ctx.session_id, "use EUR instead"
        )  # user types while tools run
        return "fetched"

    register(w, "fetch", fetch)
    w.llm.script = [calls(("c1", "fetch", {})), say("done in EUR")]
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "report revenue")
    assert r.outcome is TurnOutcome.COMPLETED and r.iterations == 2
    second = roles(w.llm.requests[1])
    assert second[-2][0] == "tool" and second[-1] == ("user", "use EUR instead")
    ck = w.store.ckpts[r.turn_id]
    item = next(iter(w.store.pending.values()))
    assert item.status is PendingStatus.CONSUMED and ck.consumed_queue_ids == (item.id,)


async def test_queued_input_extends_turn_instead_of_finishing() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)

    async def first(request):
        await w.queue.enqueue(ALICE, s.id, "and add a chart")
        return say("here is the table")

    w.llm.script = [first, say("table + chart")]
    r = await w.orch.run_turn(ALICE, s.id, "make a table")
    assert r.final_text == "table + chart" and len(w.llm.requests) == 2
    assert roles(w.llm.requests[1])[-2:] == [
        ("assistant", "here is the table"),
        ("user", "and add a chart"),
    ]


async def test_force_steer_cancels_inflight_tool_and_injects() -> None:
    w = make_world()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def crawl(ctx, a):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never"

    register(w, "crawl", crawl)
    w.llm.script = [calls(("c1", "crawl", {})), say("switched to cached data")]
    s = await w.store.create_session(ALICE)
    task = asyncio.create_task(w.orch.run_turn(ALICE, s.id, "crawl everything"))
    await asyncio.wait_for(started.wait(), 2)
    await w.queue.enqueue(
        ALICE, s.id, "stop, use cached data", injection_mode=InjectionMode.FORCE_STEER
    )
    r = await asyncio.wait_for(task, 2)
    assert (
        cancelled.is_set()
        and r.outcome is TurnOutcome.COMPLETED
        and r.final_text == "switched to cached data"
    )
    tool_nodes = [n for n in w.store.nodes.values() if n.node_type is NodeType.TOOL_RESULT]
    assert [n.payload["content"] for n in tool_nodes] == [INTERRUPTED_TOOL_MESSAGE]
    assert roles(w.llm.requests[1])[-1] == ("user", "stop, use cached data")
    assert any(
        e.payload.get("status") == "interrupted" for e in w.bus.of(StreamEventType.TOOL_STATUS)
    )
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE


async def test_force_steer_interrupts_llm_stream() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    gate = asyncio.Event()

    async def hang(request):
        gate.set()
        await asyncio.sleep(30)
        return say("never")

    w.llm.script = [hang, say("steered answer")]
    task = asyncio.create_task(w.orch.run_turn(ALICE, s.id, "long essay"))
    await asyncio.wait_for(gate.wait(), 2)
    await w.queue.enqueue(ALICE, s.id, "shorter please", injection_mode=InjectionMode.FORCE_STEER)
    r = await asyncio.wait_for(task, 2)
    assert r.final_text == "steered answer" and roles(w.llm.requests[1])[-1] == (
        "user",
        "shorter please",
    )


async def test_stale_force_steer_signal_is_ignored() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    item = await w.queue.enqueue(
        ALICE, s.id, "early steer", injection_mode=InjectionMode.FORCE_STEER
    )
    w.llm.script = [
        say("answer")
    ]  # item is injected at iteration 0; its signal must not abort the LLM call
    r = await w.orch.run_turn(ALICE, s.id, "question")
    assert r.outcome is TurnOutcome.COMPLETED and len(w.llm.requests) == 1
    assert roles(w.llm.requests[0])[-1] == ("user", "early steer")
    assert w.store.pending[item.id].status is PendingStatus.CONSUMED


async def test_cancel_signal_cancels_turn() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    started = asyncio.Event()
    kinds: list[str] = []

    class Track(OnErrorHook):
        async def handle(self, ctx):
            kinds.append(ctx.get("kind"))

    w.hooks.register(Track())

    async def crawl(ctx, a):
        started.set()
        await asyncio.sleep(30)

    register(w, "crawl", crawl)
    w.llm.script = [calls(("c1", "crawl", {}))]
    task = asyncio.create_task(w.orch.run_turn(ALICE, s.id, "go"))
    await asyncio.wait_for(started.wait(), 2)
    await w.queue.cancel_turn(ALICE, s.id)
    r = await asyncio.wait_for(task, 2)
    assert r.outcome is TurnOutcome.CANCELLED and kinds == ["cancel", "finally"]
    ck = w.store.ckpts[r.turn_id]
    assert ck.phase is CheckpointPhase.FINAL_RESPONSE and ck.extra.get("cancelled") is True
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE


async def test_after_turn_items_chain_new_turns() -> None:
    w = make_world([say("report done"), say("email drafted")])
    s = await w.store.create_session(ALICE)
    await w.queue.enqueue(
        ALICE, s.id, "then draft the email", injection_mode=InjectionMode.AFTER_TURN
    )
    r = await w.orch.run_turn(ALICE, s.id, "write the report")
    assert r.final_text == "report done" and len(r.follow_ups) == 1
    assert r.follow_ups[0].final_text == "email drafted" and r.follow_ups[0].turn_id != r.turn_id
    assert roles(w.llm.requests[0])[-1] == ("user", "write the report")  # not injected mid-turn
    assert roles(w.llm.requests[1])[-1] == ("user", "then draft the email")


# =============================================================================== checkpoints & recovery


async def test_four_phase_checkpoints_and_events() -> None:
    w = make_world([calls(("c1", "list_files", {}), ("c2", "list_sessions", {})), say("all done")])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "inventory")
    P = CheckpointPhase
    assert w.store.saved_phases == [
        P.TURN_STARTED,
        P.AWAITING_TOOLS,
        P.AWAITING_TOOLS,
        P.AWAITING_TOOLS,
        P.TOOLS_COMPLETED,
        P.FINAL_RESPONSE,
    ]
    final = w.store.ckpts[r.turn_id]
    assert {c.tool_call_id for c in final.pending_tool_calls} == {"c1", "c2"}
    assert {x.tool_call_id for x in final.completed_tool_results} == {"c1", "c2"}
    kinds = [e.event_type for e in w.bus.events]
    assert StreamEventType.THINKING in kinds and StreamEventType.TEXT_DELTA in kinds
    assert kinds[-1] is StreamEventType.DONE and w.bus.events[-1].payload["outcome"] == "completed"
    await w.orch.drain_background()
    assert w.mem.consolidated == [("alice", s.id, r.turn_id)]
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE


async def _crashed_turn(w, *, persisted_result_node_only: bool = False):
    """Simulate a pod crash mid-batch: c1 settled, c2 in flight, status left RUNNING."""
    s = await w.store.create_session(ALICE)
    turn = new_id()
    await w.store.update_session_status(ALICE, s.id, TurnStatus.RUNNING, active_turn_id=turn)
    u = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            node_type=NodeType.USER,
            payload={"text": "crunch numbers", "turn_id": turn},
        ),
    )
    c1, c2 = ToolCallRecord("c1", "count", {}), ToolCallRecord("c2", "count", {})
    a = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            parent_id=u.id,
            node_type=NodeType.ASSISTANT,
            payload={
                "text": "",
                "tool_calls": [
                    {"tool_call_id": "c1", "tool_name": "count", "arguments": {}},
                    {"tool_call_id": "c2", "tool_name": "count", "arguments": {}},
                ],
            },
        ),
    )
    await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            parent_id=a.id,
            node_type=NodeType.TOOL_RESULT,
            payload={
                "tool_call_id": "c1",
                "tool_name": "count",
                "content": "42",
                "is_error": False,
            },
        ),
    )
    base = dict(turn_id=turn, session_id=s.id, extra={"user_query": "crunch numbers"})
    await w.store.save_checkpoint(ALICE, TurnCheckpoint(phase=CheckpointPhase.TURN_STARTED, **base))
    done = () if persisted_result_node_only else (ToolResultRecord("c1", "count", "42"),)
    await w.store.save_checkpoint(
        ALICE,
        TurnCheckpoint(
            phase=CheckpointPhase.AWAITING_TOOLS,
            pending_tool_calls=(c1, c2),
            completed_tool_results=done,
            **base,
        ),
    )
    return s, turn


@pytest.mark.parametrize("node_only", [False, True])
async def test_crash_recovery_resume_never_reruns_completed_tools(node_only: bool) -> None:
    w = make_world([say("recovered: total is 42")])
    runs: list[str] = []
    register(w, "count", lambda ctx, a: _ret(runs.append(ctx.tool_call_id) or "99"))
    s, turn = await _crashed_turn(w, persisted_result_node_only=node_only)
    r = await w.orch.resume_turn(ALICE, s.id)
    assert r is not None and r.turn_id == turn and r.outcome is TurnOutcome.COMPLETED
    assert runs == []  # nothing re-executed: c1 kept, c2 marked interrupted
    msgs = roles(w.llm.requests[0])
    assert ("tool", "42") in msgs and ("tool", INTERRUPTED_TOOL_MESSAGE) in msgs
    ck = w.store.ckpts[turn]
    assert ck.phase is CheckpointPhase.FINAL_RESPONSE
    results = {x.tool_call_id: x for x in ck.completed_tool_results}
    assert results["c1"].content == "42" and results["c2"].content == INTERRUPTED_TOOL_MESSAGE
    assert (
        sum(
            1
            for n in w.store.nodes.values()
            if n.payload.get("tool_call_id") == "c1" and n.node_type is NodeType.TOOL_RESULT
        )
        == 1
    )
    assert await w.orch.resume_turn(ALICE, s.id) is None  # nothing left to recover


async def test_new_turn_closes_interrupted_turn_first() -> None:
    w = make_world([say("fresh answer")])
    register(w, "count", lambda ctx, a: _ret("99"))
    s, old_turn = await _crashed_turn(w)
    with pytest.raises(ConcurrencyConflictError):
        await w.orch.run_turn(ALICE, s.id, "new question")
    r = await w.orch.run_turn(ALICE, s.id, "new question", recover_interrupted=True)
    assert r.outcome is TurnOutcome.COMPLETED and r.recovered_turn_id == old_turn
    old = w.store.ckpts[old_turn]
    assert old.is_terminal and old.extra.get("interrupted") is True
    assert roles(w.llm.requests[0])[-1] == ("user", "new question")
    assert ("tool", INTERRUPTED_TOOL_MESSAGE) in roles(w.llm.requests[0])


async def test_llm_failure_marks_turn_failed_and_runs_on_error() -> None:
    w = make_world()
    seen: list[dict] = []

    class Track(OnErrorHook):
        async def handle(self, ctx):
            seen.append(dict(ctx.payload))

    w.hooks.register(Track())

    async def broken(request):
        raise ConnectionError("vLLM 503 at 10.0.0.7")

    w.llm.script = [broken]
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "hi")
    assert r.outcome is TurnOutcome.FAILED and "10.0.0.7" not in (r.error or "")
    assert [x["kind"] for x in seen] == ["error", "finally"]
    assert w.store.ckpts[r.turn_id].is_terminal
    assert w.bus.of(StreamEventType.ERROR)[0].payload["error"] == "ConnectionError"
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE


async def test_max_iterations_stops_loop() -> None:
    w = make_world([calls((f"c{i}", "list_files", {})) for i in range(3)], max_iterations=3)
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "loop forever")
    assert r.outcome is TurnOutcome.MAX_ITERATIONS and w.store.ckpts[r.turn_id].is_terminal


async def test_duplicate_llm_tool_call_ids_are_renamed() -> None:
    w = make_world([calls(("same", "list_files", {}), ("same", "list_files", {})), say("ok")])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "x")
    ids = [c.tool_call_id for c in w.store.ckpts[r.turn_id].pending_tool_calls]
    assert len(set(ids)) == 2 and "same" in ids


# =============================================================================== guardrail, attachments, HITL


class Guardrail(PreRunHook):
    priority = 1000
    failure_policy = FailurePolicy.FAIL_CLOSED

    async def handle(self, ctx):
        if "salary of" in ctx.get("text", ""):
            return HookResult.short_circuit("Request blocked: personal data of other employees")
        return None


async def test_guardrail_short_circuit_persists_blocked_node() -> None:
    w = make_world([say("normal answer")])
    w.hooks.register(Guardrail())
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "what is the salary of Bob?")
    assert r.outcome is TurnOutcome.BLOCKED and w.llm.requests == []
    blocked = [n for n in w.store.nodes.values() if n.node_type is NodeType.GUARDRAIL_BLOCKED]
    assert len(blocked) == 1 and blocked[0].payload["blocked_by"] == "Guardrail"
    assert w.bus.events[-1].payload == {
        "outcome": "blocked",
        "reason": "Request blocked: personal data of other employees",
    }
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE
    assert w.store.ckpts == {}
    # the blocked text never reaches the model on later turns
    await w.orch.run_turn(ALICE, s.id, "ok, what is our revenue?")
    assert not any("salary" in c for _, c in roles(w.llm.requests[0]))


async def test_pre_run_hook_can_rewrite_input() -> None:
    w = make_world([say("ok")])

    class Normalize(PreRunHook):
        async def handle(self, ctx):
            return HookResult.modify(text=ctx.get("text").strip().upper())

    w.hooks.register(Normalize())
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "  hello  ")
    assert roles(w.llm.requests[0])[-1] == ("user", "HELLO")


async def test_attachment_readiness_wait() -> None:
    w = make_world([say("parsed")])
    s = await w.store.create_session(ALICE)
    root = await w.store.append_node(
        ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload={"text": "up"})
    )
    ref = w.arts.add(
        ALICE,
        s.id,
        root.branch_id,
        "/uploads/q3.pdf",
        b"%PDF",
        "application/pdf",
        status=AttachmentStatus.PROCESSING,
    )
    await w.orch.run_turn(ALICE, s.id, "summarise", attachment_ids=[ref.artifact_id])
    assert w.ingestion.waited == [ref.artifact_id]
    assert any(
        e.payload.get("status") == "waiting_attachment"
        for e in w.bus.of(StreamEventType.TOOL_STATUS)
    )
    assert roles(w.llm.requests[0])[-1][1].endswith("[Attached file: /uploads/q3.pdf]")


async def test_foreign_attachment_rejected() -> None:
    w = make_world([say("x")])
    s = await w.store.create_session(ALICE)
    bob_s = await w.store.create_session(BOB)
    ref = w.arts.add(BOB, bob_s.id, "b", "/uploads/bob.csv", b"secret")
    with pytest.raises(NotFoundError):
        await w.orch.run_turn(ALICE, s.id, "read it", attachment_ids=[ref.artifact_id])
    assert (
        w.llm.requests == [] and (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE
    )


async def test_ask_user_suspends_and_resumes() -> None:
    w = make_world(
        [
            calls(("h1", "ask_user", {"question": "Which quarter?", "options": ["Q3", "Q4"]})),
            say("Q4 revenue is 10M"),
        ]
    )
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "revenue please")
    assert r.outcome is TurnOutcome.WAITING_HITL
    prompt = w.bus.of(StreamEventType.HITL_PROMPT)[0].payload
    assert prompt["options"] == ["Q3", "Q4"] and prompt["tool_call_id"] == "h1"
    sess = await w.store.get_session(ALICE, s.id)
    assert sess.status is TurnStatus.WAITING_HITL and sess.active_turn_id == r.turn_id
    with pytest.raises(ConcurrencyConflictError):
        await w.orch.run_turn(ALICE, s.id, "another question")
    with pytest.raises(InvalidStateTransitionError):
        await w.orch.submit_hitl_response(ALICE, s.id, new_id(), "Q4")
    with pytest.raises(NotFoundError):
        await w.orch.submit_hitl_response(BOB, s.id, r.turn_id, "Q4")
    done = await w.orch.submit_hitl_response(ALICE, s.id, r.turn_id, "Q4")
    assert done.outcome is TurnOutcome.COMPLETED and done.turn_id == r.turn_id
    msgs = roles(w.llm.requests[1])
    assert ("tool", AWAITING_USER_MESSAGE) in msgs and msgs[-1] == (
        "user",
        "[Answer to your question] Q4",
    )
    assert w.store.ckpts[r.turn_id].is_terminal
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE


async def test_post_turn_hook_attaches_citations() -> None:
    w = make_world([say("Revenue grew 5%.")])

    class SourceRef(PostTurnHook):
        async def handle(self, ctx):
            assert ctx.get("user_query") == "how did revenue do?"
            return HookResult.modify(
                final_response=ctx.get("final_response") + " [1]",
                citations=[{"id": 1, "source": "/uploads/q3.pdf#p4"}],
            )

    w.hooks.register(SourceRef())
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "how did revenue do?")
    assert r.final_text == "Revenue grew 5%. [1]"
    final = [n for n in w.store.nodes.values() if n.payload.get("final")][-1]
    assert final.payload["citations"] == [{"id": 1, "source": "/uploads/q3.pdf#p4"}]
    assert w.bus.of(StreamEventType.CITATION)


async def test_edit_branch_from_earlier_node() -> None:
    w = make_world([say("a1"), say("a2-edited")])
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "original question")
    first_user = next(
        n for n in w.store.nodes.values() if n.payload.get("text") == "original question"
    )
    await w.orch.run_turn(
        ALICE, s.id, "edited question", parent_node_id=first_user.parent_id or first_user.id
    )
    msgs = roles(w.llm.requests[1])
    assert ("user", "edited question") in msgs and ("assistant", "a1") not in msgs


# =============================================================================== built-in tools


def test_builtin_tool_set_is_exactly_eleven() -> None:
    w = make_world()
    tools = builtin_tools(
        artifacts=w.arts, sandbox=w.sandbox, sessions=w.store, skills=w.skills, bus=w.bus
    )
    assert [t.definition.name for t in tools] == list(BUILTIN_TOOL_NAMES) and len(tools) == 11
    for t in tools:
        assert "user_id" not in json.dumps(t.definition.parameters_schema)


async def test_read_file_variants() -> None:
    w = make_world()
    ctx = await tool_ctx(w)

    def add(path, data, ct="text/plain", **kw):
        return w.arts.add(
            ALICE, ctx.session_id, ctx.branch_id, path, data, ct, node_id=ctx.node_id, **kw
        )

    add("/t.txt", b"a\nb\nc\nd\n")
    add("/img.png", b"\x89PNG", "image/png")
    add("/bin.dat", b"\xff\xfe\x00", "application/octet-stream")
    add("/pending.pdf", b"%PDF", "application/pdf", status=AttachmentStatus.PROCESSING)
    assert (
        await _dispatch(w, ctx, "read_file", {"path": "t.txt", "offset": 2, "limit": 2})
    ).record.content == "b\nc\n"
    assert (
        "beyond the end"
        in (await _dispatch(w, ctx, "read_file", {"path": "/t.txt", "offset": 9})).record.content
    )
    assert (await _dispatch(w, ctx, "read_file", {"path": "/img.png"})).record.content.startswith(
        "[Image file"
    )
    assert "binary" in (await _dispatch(w, ctx, "read_file", {"path": "/bin.dat"})).record.content
    assert (
        "not ready"
        in (await _dispatch(w, ctx, "read_file", {"path": "/pending.pdf"})).record.content
    )
    assert "not found" in (await _dispatch(w, ctx, "read_file", {"path": "/nope"})).record.content
    for bad in ("../etc/passwd", "/a/../../b", "/a\\b"):
        res = await _dispatch(w, ctx, "read_file", {"path": bad})
        assert res.record.is_error and "invalid arguments" in res.record.content
    assert (await _dispatch(w, ctx, "read_file", {"path": "/t.txt", "limit": 0})).record.is_error


async def test_write_patch_list_files() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    w.arts.add(ALICE, ctx.session_id, ctx.branch_id, "/uploads/orig.csv", b"x", node_id=ctx.node_id)
    r = await _dispatch(
        w, ctx, "write_file", {"path": "/work/plan.md", "content": "alpha beta beta"}
    )
    assert r.record.content == "Wrote 15 bytes to /work/plan.md"
    assert (
        "read-only"
        in (
            await _dispatch(w, ctx, "write_file", {"path": "/uploads/orig.csv", "content": "y"})
        ).record.content
    )
    ok = await _dispatch(
        w,
        ctx,
        "apply_patch",
        {"path": "/work/plan.md", "edits": [{"old_text": "alpha", "new_text": "ALPHA"}]},
    )
    assert ok.record.content == "Applied 1 edit(s) to /work/plan.md"
    amb = await _dispatch(
        w,
        ctx,
        "apply_patch",
        {
            "path": "/work/plan.md",
            "edits": [
                {"old_text": "ALPHA", "new_text": "A"},
                {"old_text": "beta", "new_text": "B"},
            ],
        },
    )
    assert "found 2 times" in amb.record.content
    files = await visible_artifacts(w.arts, ctx)
    assert (
        w.arts.blobs[files["/work/plan.md"].artifact_id] == b"ALPHA beta beta"
    )  # atomic: nothing written
    assert (
        "not found in"
        in (
            await _dispatch(
                w,
                ctx,
                "apply_patch",
                {"path": "/work/plan.md", "edits": [{"old_text": "zzz", "new_text": "q"}]},
            )
        ).record.content
    )
    listing = (await _dispatch(w, ctx, "list_files", {})).record.content
    assert "/uploads/orig.csv" in listing and "/work/plan.md" in listing
    assert (
        await _dispatch(w, ctx, "list_files", {"prefix": "/none"})
    ).record.content == "(no files under /none)"


async def test_files_from_abandoned_branch_are_invisible() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    n1 = await w.store.append_node(
        ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload={"text": "q"})
    )
    n2 = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id, parent_id=n1.id, node_type=NodeType.ASSISTANT, payload={"text": "a"}
        ),
    )
    w.arts.add(ALICE, s.id, n2.branch_id, "/old.csv", b"b1 only", node_id=n2.id)
    n3 = await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id, parent_id=n1.id, node_type=NodeType.ASSISTANT, payload={"text": "a'"}
        ),
    )
    assert n3.branch_id != n2.branch_id
    ctx = ToolInvocationContext(
        auth=ALICE,
        session_id=s.id,
        turn_id="t",
        branch_id=n3.branch_id,
        node_id=n3.id,
        visible_node_ids=frozenset({n1.id, n3.id}),
        visible_branch_ids=frozenset({n1.branch_id, n3.branch_id}),
    )
    assert (
        "not found" in (await _dispatch(w, ctx, "read_file", {"path": "/old.csv"})).record.content
    )


async def test_grep_uses_adapter_grep_when_available() -> None:
    w = make_world(sandbox_cls=GrepSandbox)
    ctx = await tool_ctx(w)
    w.arts.add(
        ALICE,
        ctx.session_id,
        ctx.branch_id,
        "/docs/a.md",
        b"x\ny\nrevenue grew\n",
        node_id=ctx.node_id,
    )
    w.arts.add(
        ALICE,
        ctx.session_id,
        ctx.branch_id,
        "/img.png",
        b"\x89PNG",
        "image/png",
        node_id=ctx.node_id,
    )
    res = await _dispatch(w, ctx, "grep", {"pattern": "revenue", "glob": "*.md"})
    assert res.record.content.splitlines()[0] == "/docs/a.md:3: revenue grew"
    assert "stopped after 1 matches" in res.record.content
    call = w.sandbox.grep_calls[0]
    assert call["glob"] == "*.md" and len(call["tickets"]) == 1  # images not shipped
    assert all(t.artifact_id and t.method is TicketMethod.GET for t in call["tickets"])


async def test_grep_fallback_runs_scanner_in_sandbox() -> None:
    w = make_world()  # FakeSandbox has no grep → python fallback via execute (really executed)
    ctx = await tool_ctx(w)
    w.arts.add(
        ALICE,
        ctx.session_id,
        ctx.branch_id,
        "/docs/a.md",
        b"Revenue up\nnothing\nrevenue down\n",
        node_id=ctx.node_id,
    )
    w.arts.add(
        ALICE, ctx.session_id, ctx.branch_id, "/docs/b.txt", b"REVENUE flat\n", node_id=ctx.node_id
    )
    res = await _dispatch(
        w, ctx, "grep", {"pattern": "rev.nue", "ignore_case": True, "path": "/docs"}
    )
    assert res.record.content.splitlines() == [
        "/docs/a.md:1: Revenue up",
        "/docs/a.md:3: revenue down",
        "/docs/b.txt:1: REVENUE flat",
    ]
    tricky = await _dispatch(w, ctx, "grep", {"pattern": '"); import os; print("pwned'})
    assert "pwned" not in tricky.record.content
    assert "no matches" in (await _dispatch(w, ctx, "grep", {"pattern": "zzz"})).record.content
    assert (
        await _dispatch(w, ctx, "grep", {"pattern": "("})
    ).record.is_error  # invalid regex reported


async def test_exec_mounts_visible_files_and_reports_outputs() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    w.arts.add(
        ALICE,
        ctx.session_id,
        ctx.branch_id,
        "/uploads/data.csv",
        b"a,b\n1,2\n3,4\n",
        node_id=ctx.node_id,
    )
    code = (
        "import csv, os\nrows = list(csv.reader(open('uploads/data.csv')))\nos.makedirs('outputs', exist_ok=True)\n"
        "open('outputs/sum.txt','w').write(str(sum(int(r[1]) for r in rows[1:])))\nprint('rows', len(rows))\n"
    )
    res = await _dispatch(w, ctx, "exec", {"code": code})
    assert not res.record.is_error, res.record.content
    assert "exit_code: 0" in res.record.content and "rows 3" in res.record.content
    assert res.metadata["produced_files"] == ["/outputs/sum.txt"]
    files = await visible_artifacts(w.arts, ctx)
    assert w.arts.blobs[files["/outputs/sum.txt"].artifact_id] == b"6"
    req = w.sandbox.requests[-1]
    assert req.session_id == ctx.session_id and req.branch_id == ctx.branch_id
    bad = await _dispatch(w, ctx, "exec", {"code": "import sys; sys.exit(3)"})
    assert bad.record.is_error and "exit_code: 3" in bad.record.content
    bash = await _dispatch(w, ctx, "exec", {"code": "wc -l < uploads/data.csv", "language": "bash"})
    assert "3" in bash.record.content
    assert (await _dispatch(w, ctx, "exec", {"code": "x", "language": "ruby"})).record.is_error
    assert (
        "file not found"
        in (await _dispatch(w, ctx, "exec", {"code": "x", "files": ["/nope"]})).record.content
    )


async def test_session_tools_are_user_scoped() -> None:
    w = make_world()
    a1 = await w.store.create_session(ALICE, title="Budget 2027")
    await w.store.append_node(
        ALICE,
        SessionNode(session_id=a1.id, node_type=NodeType.USER, payload={"text": "EBITDA plan"}),
    )
    b1 = await w.store.create_session(BOB, title="Bob secret budget")
    await w.store.append_node(
        BOB, SessionNode(session_id=b1.id, node_type=NodeType.USER, payload={"text": "bob private"})
    )
    ctx = await tool_ctx(w)
    listing = (await _dispatch(w, ctx, "list_sessions", {})).record.content
    assert "Budget 2027" in listing and "Bob" not in listing
    found = (await _dispatch(w, ctx, "search_sessions", {"query": "budget"})).record.content
    assert a1.id in found and b1.id not in found
    read = (await _dispatch(w, ctx, "read_session", {"session_id": a1.id})).record.content
    assert "EBITDA plan" in read and "# Budget 2027" in read
    leak = await _dispatch(w, ctx, "read_session", {"session_id": b1.id})
    assert leak.record.is_error and "bob private" not in leak.record.content
    assert leak.record.content == f"Error: session not found: {b1.id}"


async def test_load_skill_respects_capabilities() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    ok = await _dispatch(w, ctx, "load_skill", {"name": "charts"})
    assert (
        ok.record.content.startswith("# Skill: charts (v1.2, official)")
        and "ag-chart JSON" in ok.record.content
    )
    assert "mine" in (await _dispatch(w, ctx, "load_skill", {"name": "my_notes"})).record.content
    denied = await _dispatch(w, ctx, "load_skill", {"name": "hr_policies"})  # exists, not granted
    assert denied.record.is_error and "secret HR" not in denied.record.content
    assert (await _dispatch(w, ctx, "load_skill", {"name": "bob_notes"})).record.is_error
    # even a leaky registry cannot hand Alice Bob's private skill
    leaky = make_world()
    leaky.registry.unregister("load_skill")
    from agent_harness.tools.skills import SkillTools

    leaky.registry.register_builtin(SkillTools(LeakySkillRegistry(SKILLS)).tools())
    lctx = await tool_ctx(leaky)
    res = await _dispatch(leaky, lctx, "load_skill", {"name": "bob_notes"})
    assert res.record.is_error and "bob private" not in res.record.content


async def test_ask_user_validates_and_emits() -> None:
    w = make_world()
    ctx = await tool_ctx(w)
    res = await _dispatch(
        w, ctx, "ask_user", {"question": "Proceed?", "options": ["yes", "no"]}, "h9"
    )
    assert res.suspended and res.record.content == AWAITING_USER_MESSAGE
    ev = w.bus.of(StreamEventType.HITL_PROMPT)[-1]
    assert ev.payload["tool_call_id"] == "h9" and ev.session_id == ctx.session_id
    assert (
        await _dispatch(w, ctx, "ask_user", {"question": "x", "options": ["a"] * 11})
    ).record.is_error
    assert (await _dispatch(w, ctx, "ask_user", {"question": ""})).record.is_error


# =============================================================================== plugin loader


class EvidenceHook(AfterToolHook):
    async def handle(self, ctx):
        return HookResult.modify(content=ctx.get("content") + " [evidence]")


def _plugin(
    pid: str, *, scope: str | None = None, tool: str = "chart", hook: bool = True
) -> PluginManifest:
    return PluginManifest(
        plugin_id=pid,
        version="1.0.0",
        tools=(ToolDefinition(tool, "draw chart", {"type": "object", "properties": {}}),),
        hooks=(EvidenceHook(),) if hook else (),
        skills=(SkillDefinition("px", "chart_style", SkillScope.OFFICIAL, "1.0", "style"),),
        required_aaa_scope=scope,
    )


async def test_plugin_loader_wires_tools_hooks_skills() -> None:
    w = make_world()
    loader = PluginLoader(w.registry, w.hooks)
    loaded = loader.load(
        _plugin("charting"), {"chart": lambda c, a: _ret("chart.json")}, parallel_safe=["chart"]
    )
    assert loaded.tool_names == ("chart",) and loaded.hook_names == ("EvidenceHook",)
    assert w.registry.get("chart").plugin_id == "charting" and w.registry.get("chart").parallel_safe
    res = await _dispatch(w, await tool_ctx(w), "chart", {})
    assert res.record.content == "chart.json [evidence]"
    assert [s.name for s in loader.skills_for(ALICE)] == ["chart_style"]
    assert (
        loader.unload("charting")
        and w.registry.get("chart") is None
        and w.hooks.hooks_for(EvidenceHook.point) == []
    )
    assert not loader.unload("charting")


async def test_plugin_loader_is_atomic_and_validates() -> None:
    w = make_world()
    loader = PluginLoader(w.registry, w.hooks)
    with pytest.raises(ValidationError, match="no handler"):
        loader.load(_plugin("p1"), {})
    with pytest.raises(ValidationError, match="undeclared"):
        loader.load(_plugin("p1"), {"chart": lambda c, a: _ret(""), "extra": lambda c, a: _ret("")})
    with pytest.raises(ValidationError, match="clash"):
        loader.load(_plugin("p1", tool="read_file"), {"read_file": lambda c, a: _ret("")})
    w.hooks.register(
        EvidenceHook()
    )  # a pre-existing hook with the same name → late failure → rollback
    with pytest.raises(ValidationError):
        loader.load(_plugin("p2"), {"chart": lambda c, a: _ret("")})
    assert w.registry.get("chart") is None and loader.get("p2") is None
    bad = dataclasses.replace(_plugin("p3", hook=False), hooks=("not a hook",))
    with pytest.raises(ValidationError):
        loader.load(bad, {"chart": lambda c, a: _ret("")})


async def test_scoped_plugin_invisible_without_grant() -> None:
    w = make_world()
    loader = PluginLoader(w.registry, w.hooks)
    loader.load(_plugin("charting", scope="charting"), {"chart": lambda c, a: _ret("chart.json")})
    loader.load(
        _plugin("admin", scope="admin", tool="purge", hook=False),
        {"purge": lambda c, a: _ret("purged")},
    )
    assert "chart" in [d.name for d in w.registry.visible_definitions(ALICE)]
    assert "purge" not in [d.name for d in w.registry.visible_definitions(ALICE)]
    assert (await _dispatch(w, await tool_ctx(w), "purge", {})).record.is_error
    bob_ctx = await tool_ctx(w, BOB)
    assert "unknown or unavailable" in (await _dispatch(w, bob_ctx, "chart", {})).record.content
    register(w, "plain", lambda c, a: _ret("plain"))
    assert (
        await _dispatch(w, bob_ctx, "plain", {})
    ).record.content == "plain"  # scoped hook is a no-op for Bob
    assert (await _dispatch(w, await tool_ctx(w), "plain", {})).record.content == "plain [evidence]"
    assert loader.skills_for(BOB) == []


def test_plugin_entry_points_discovery_isolates_failures() -> None:
    w = make_world()
    loader = PluginLoader(w.registry, w.hooks)

    class EP:
        def __init__(self, name, obj):
            self.name, self._obj = name, obj

        def load(self):
            if isinstance(self._obj, Exception):
                raise self._obj
            return self._obj

    with_handlers = SimpleNamespace(
        manifest=_plugin("objstyle", tool="t2", hook=False), handlers={"t2": lambda c, a: _ret("")}
    )
    eps = [
        EP("bare", PluginManifest(plugin_id="bare", version="1")),
        EP("obj", with_handlers),
        EP("factory", lambda: PluginManifest(plugin_id="factory", version="2")),
        EP("broken", ImportError("missing dependency")),
        EP("weird", 42),
    ]
    report = loader.load_entry_points(
        entry_points=lambda group: eps if group == "enterprise_agent.plugins" else []
    )
    assert sorted(p.plugin_id for p in report.loaded) == ["bare", "factory", "objstyle"]
    assert sorted(f.source for f in report.failures) == ["broken", "weird"]


async def test_builtins_load_as_a_plugin() -> None:
    w = make_world()
    registry = ToolRegistry()
    manifest, handlers, parallel = builtin_plugin(
        artifacts=w.arts, sandbox=w.sandbox, sessions=w.store, skills=w.skills, bus=w.bus
    )
    PluginLoader(registry, HookBus()).load(manifest, handlers, parallel_safe=parallel)
    assert registry.names() == sorted(BUILTIN_TOOL_NAMES)
    assert registry.get("read_file").parallel_safe and not registry.get("write_file").parallel_safe


# =============================================================================== cross-tenant isolation


async def test_cross_tenant_orchestrator_entry_points() -> None:
    w = make_world([say("x")])
    s = await w.store.create_session(ALICE)
    with pytest.raises(SessionNotFoundError):
        await w.orch.run_turn(BOB, s.id, "hijack")
    with pytest.raises(SessionNotFoundError):
        await w.orch.resume_turn(BOB, s.id)
    with pytest.raises(SessionNotFoundError):
        await w.queue.enqueue(BOB, s.id, "inject")
    q = await w.queue.enqueue(ALICE, s.id, "mine")
    with pytest.raises(NotFoundError):
        await w.queue.edit(BOB, s.id, q.id, content="hacked")
    with pytest.raises(NotFoundError):
        await w.queue.delete(BOB, s.id, q.id)
    bob_s = await w.store.create_session(BOB)
    with pytest.raises(PendingInputNotFoundError):
        await w.queue.edit(BOB, bob_s.id, q.id, content="hacked via own session")
    with pytest.raises(NodeNotFoundError):
        await w.orch.run_turn(BOB, bob_s.id, "graft", parent_node_id=new_id())
    assert w.store.pending[q.id].content == "mine" and w.llm.requests == []
    assert (await w.store.get_session(BOB, bob_s.id)).status is TurnStatus.IDLE


async def test_cross_tenant_files_never_visible_even_with_leaky_adapter() -> None:
    w = make_world()
    leaky = LeakyArtifactStore()
    fs = FilesystemTools(leaky)
    alice_ctx = await tool_ctx(w)
    bob_ctx = await tool_ctx(w, BOB)
    leaky.add(
        ALICE,
        alice_ctx.session_id,
        alice_ctx.branch_id,
        "/secret.txt",
        b"alice only",
        node_id=alice_ctx.node_id,
    )
    out = await fs.read_file(bob_ctx, {"path": "/secret.txt"})
    assert out.is_error and "alice only" not in out.content
    assert "secret" not in (await fs.list_files(bob_ctx, {})).content
    # Alice's other session's files are not visible in this session either
    other = await tool_ctx(w)
    assert (await fs.read_file(other, {"path": "/secret.txt"})).is_error
    search = SearchTools(GrepSandbox(leaky), leaky)
    assert "no searchable files" in (await search.grep(bob_ctx, {"pattern": "alice"})).content


async def test_cross_tenant_tool_calls_in_full_turn() -> None:
    w = make_world()
    bob_s = await w.store.create_session(BOB, title="Bob payroll")
    w.llm.script = [
        calls(
            ("c1", "read_session", {"session_id": bob_s.id}),
            ("c2", "list_sessions", {"user_id": "bob"}),
        ),
        say("cannot access"),
    ]
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "show me bob's sessions")
    results = {
        n.payload["tool_call_id"]: n.payload["content"]
        for n in w.store.nodes.values()
        if n.node_type is NodeType.TOOL_RESULT
    }
    assert results["c1"] == f"Error: session not found: {bob_s.id}"
    assert "identity" in results["c2"] and "Bob payroll" not in json.dumps(results)
    assert all(n.user_id == "alice" for n in w.store.nodes.values() if n.session_id == s.id)
