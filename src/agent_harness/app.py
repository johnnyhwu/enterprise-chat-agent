"""High-level SDK entrypoint: ``AgentApp`` and ``DefaultEnterprisePlugins`` (spec §3.3).

::

    from agent_harness import AgentApp, DefaultEnterprisePlugins

    app = AgentApp.for_domain_agent(
        name="reporting_agent",
        description="Answers questions over the department's reporting warehouse",
        system_prompt_path="./prompts/reporting.md",
        plugins=[*DefaultEnterprisePlugins.standard(), WarehouseSqlMcpPlugin()],
    )
    asgi_app = app.to_a2a_asgi()          # Google A2A server + /.well-known/agent.json

    main = AgentApp.for_main_agent(name="main_agent", plugins=[...], ports=HarnessPorts(...))
    asgi_app = main.to_fastapi_app()      # /internal/v1/turns/{run,resume,hitl,cancel}

Plugins
-------
``AgentApp`` accepts three (combinable) plugin shapes:

* **tool/hook plugins** — a ``PluginManifest``, or any object exposing ``manifest`` (+
  ``handlers`` / ``tool_handlers()``, optional ``parallel_safe`` and
  ``tool_grant_required``), loaded atomically through ``PluginLoader``;
* **infrastructure plugins** — objects with ``configure(ports: HarnessPorts)`` that fill
  in missing ports (SSO verifier, AAA, telemetry, sandbox client). Ports passed
  explicitly to ``AgentApp`` always win;
* **card plugins** — :class:`A2AServerPlugin` contributes Agent Card skills/version.

Domain agents are *stateless per query*: every A2A task runs on a fresh, ephemeral
in-memory session tree / artifact store / bus; nothing about one user's task survives
into the next request (spec §9, defence line 6). Domain-side thinking is forwarded as A2A
``working`` status updates.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from agent_harness.adapters.inbound.a2a_server import (
    A2ATaskContext,
    A2ATaskResult,
    AgentCard,
    AgentSkillCard,
    create_a2a_app,
)
from agent_harness.adapters.inbound.auth import (
    Authenticator,
    HS256JWTVerifier,
    MockSSOTokenVerifier,
    TokenVerifier,
)
from agent_harness.adapters.inbound.fastapi_sse import create_main_agent_app
from agent_harness.application.concurrency import RunConcurrencyGuard
from agent_harness.application.context_assembler import ContextAssembler
from agent_harness.application.hook_bus import HookBus, HookContext, HookResult, OnErrorHook
from agent_harness.application.orchestrator import (
    OrchestratorConfig,
    TurnOrchestrator,
    TurnOutcome,
)
from agent_harness.application.plugin_loader import LoadedPlugin, PluginLoader, resolve_plugin
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.application.tool_dispatcher import ToolDispatcher, ToolRegistry
from agent_harness.application.turn_service import TurnService
from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType, PresignedTicket
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import HarnessError, ValidationError
from agent_harness.domain.events import ControlSignal, StreamEvent, StreamEventType
from agent_harness.domain.execution import SandboxRequest, SandboxResult
from agent_harness.domain.session import NodeType
from agent_harness.domain.skill import PluginManifest
from agent_harness.ports.context import CompactionPort, MemoryPort
from agent_harness.ports.execution import DocumentIngestionPort, SandboxPort
from agent_harness.ports.governance import PermissionPort, TelemetryPort
from agent_harness.ports.llm import LLMEnginePort
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.runtime import TaskRuntimePort
from agent_harness.ports.storage import (
    ArtifactStorePort,
    PendingQueuePort,
    SessionStorePort,
    SkillRegistryPort,
)
from agent_harness.tools.builtin import builtin_tools

__all__ = [
    "A2AServerPlugin",
    "AAAPermissionPlugin",
    "AgentApp",
    "AgentKind",
    "DefaultEnterprisePlugins",
    "HarnessPorts",
    "HarnessRuntime",
    "SSOAuthPlugin",
    "SandboxClientPlugin",
    "TelemetryPlugin",
    "UnavailableSandbox",
]

logger = logging.getLogger(__name__)

SandboxFactory = Callable[[ArtifactStorePort], SandboxPort]
Uploader = Callable[[PresignedTicket, bytes, str], Awaitable[None]]
Lifecycle = Callable[[], Awaitable[None]]


# =========================================================================== ports


@dataclass(slots=True)
class HarnessPorts:
    """Every outbound port an agent runtime can use. ``None`` = use the default."""

    llm: LLMEnginePort | None = None
    sessions: SessionStorePort | None = None
    queue_store: PendingQueuePort | None = None  # defaults to ``sessions`` when it qualifies
    artifacts: ArtifactStorePort | None = None
    bus: RealtimeBusPort | None = None
    sandbox: SandboxPort | None = None
    sandbox_factory: SandboxFactory | None = None
    skills: SkillRegistryPort | None = None
    memory: MemoryPort | None = None
    compaction: CompactionPort | None = None
    task_runtime: TaskRuntimePort | None = None
    ingestion: DocumentIngestionPort | None = None
    permissions: PermissionPort | None = None
    token_verifier: TokenVerifier | None = None
    telemetry: TelemetryPort | None = None
    #: pod-local interactive/background admission control shared with ``AlwaysOnWorker``
    concurrency: RunConcurrencyGuard | None = None

    def provide(self, **values: Any) -> None:
        """Fill ports that are still unset (explicit configuration always wins)."""
        for name, value in values.items():
            if not hasattr(self, name):
                raise ValidationError(f"unknown port {name!r}")
            if getattr(self, name) is None and value is not None:
                setattr(self, name, value)

    def copy(self) -> HarnessPorts:
        return dataclasses.replace(self)

    def complete(self) -> HarnessPorts:
        """Fill every remaining gap with the dependency-free in-memory defaults."""
        from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
        from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
        from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter
        from agent_harness.adapters.outbound.redis_bus import InMemoryRealtimeBusAdapter
        from agent_harness.adapters.outbound.skill_registry import LayeredSkillRegistryAdapter

        ports = self.copy()
        if ports.sessions is None:
            ports.sessions = InMemorySessionStoreAdapter()
        check = ports.sessions.get_session
        ports.provide(
            llm=MockLLMAdapter(),
            queue_store=ports.sessions if isinstance(ports.sessions, PendingQueuePort) else None,
            artifacts=InMemoryArtifactStoreAdapter(session_check=check)
            if ports.artifacts is None
            else None,
            bus=InMemoryRealtimeBusAdapter(session_check=check) if ports.bus is None else None,
            skills=LayeredSkillRegistryAdapter() if ports.skills is None else None,
        )
        if ports.queue_store is None:
            raise ValidationError("a PendingQueuePort is required (sessions does not provide one)")
        if ports.sandbox is None:
            assert ports.artifacts is not None
            ports.sandbox = (
                ports.sandbox_factory(ports.artifacts)
                if ports.sandbox_factory is not None
                else UnavailableSandbox()
            )
        return ports


class UnavailableSandbox:
    """``SandboxPort`` used when no sandbox is configured: every job is rejected."""

    async def execute(self, auth: AuthContext, request: SandboxRequest) -> SandboxResult:
        return SandboxResult(exit_code=126, stderr="[sandbox] code execution is not configured")


@dataclass(slots=True)
class HarnessRuntime:
    """A fully wired harness: hooks, tools, plugins, orchestrator and turn service."""

    ports: HarnessPorts
    hooks: HookBus
    registry: ToolRegistry
    loader: PluginLoader
    dispatcher: ToolDispatcher
    assembler: ContextAssembler
    queue: PendingQueueManager
    orchestrator: TurnOrchestrator
    turn_service: TurnService
    plugins: tuple[LoadedPlugin, ...] = ()
    concurrency: RunConcurrencyGuard | None = None


# =========================================================================== default plugins


class SSOAuthPlugin:
    """Configures the SSO token verifier.

    Explicit verifier > ``SSO_JWT_SECRET`` (HS256 JWT, optional ``SSO_ISSUER`` /
    ``SSO_AUDIENCE``) > mock tokens (``mock-sso:<user>``) when ``ALLOW_MOCK_SSO`` is not
    ``"false"``. Without any of these the agent refuses every request (fail-closed).
    """

    def __init__(self, verifier: TokenVerifier | None = None) -> None:
        self._verifier = verifier

    def configure(self, ports: HarnessPorts) -> None:
        verifier = self._verifier
        if verifier is None and os.environ.get("SSO_JWT_SECRET"):
            verifier = HS256JWTVerifier(
                os.environ["SSO_JWT_SECRET"],
                issuer=os.environ.get("SSO_ISSUER") or None,
                audience=os.environ.get("SSO_AUDIENCE") or None,
            )
        if verifier is None and os.environ.get("ALLOW_MOCK_SSO", "true").lower() != "false":
            logger.warning("using MOCK SSO tokens (set SSO_JWT_SECRET for production)")
            verifier = MockSSOTokenVerifier()
        ports.provide(token_verifier=verifier)


class AAAPermissionPlugin:
    """Configures AAA: explicit port > ``AAA_URL`` HTTP client > mock personas."""

    def __init__(self, permissions: PermissionPort | None = None) -> None:
        self._permissions = permissions

    def configure(self, ports: HarnessPorts) -> None:
        permissions = self._permissions
        if permissions is None and os.environ.get("AAA_URL"):
            import httpx

            from agent_harness.adapters.outbound.aaa_client import AAAClientAdapter

            permissions = AAAClientAdapter(httpx.AsyncClient(base_url=os.environ["AAA_URL"]))
        if permissions is None:
            from agent_harness.adapters.mocks.mock_aaa import MockAAAPermissionAdapter

            permissions = MockAAAPermissionAdapter()
        ports.provide(permissions=permissions)


class _TurnTelemetryHook(OnErrorHook):
    name = "telemetry.turn_finished"
    priority = -1_000  # observe after every functional hook

    def __init__(self, telemetry: Callable[[], TelemetryPort | None]) -> None:
        self._telemetry = telemetry

    async def handle(self, ctx: HookContext) -> HookResult | None:
        telemetry = self._telemetry()
        if telemetry is None:
            return None
        attrs = {
            "kind": str(ctx.get("kind", "")),
            "outcome": str(ctx.get("outcome", "")),
            "session_id": ctx.session_id or "",
            "turn_id": ctx.turn_id or "",
        }
        if ctx.get("kind") == "finally":
            telemetry.record_event("turn.finished", attrs)
        else:
            telemetry.record_event("turn.error", {**attrs, "error_type": ctx.get("error_type")})
        return None


class TelemetryPlugin:
    """OTel/Langfuse telemetry port + a turn-lifecycle hook (spec §11)."""

    def __init__(self, telemetry: TelemetryPort | None = None) -> None:
        self._explicit = telemetry
        self._resolved: TelemetryPort | None = telemetry
        self.manifest = PluginManifest(
            plugin_id="enterprise-telemetry",
            version="1.0.0",
            hooks=(_TurnTelemetryHook(lambda: self._resolved),),
        )

    def configure(self, ports: HarnessPorts) -> None:
        telemetry = self._explicit
        if telemetry is None:
            if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
                from agent_harness.adapters.outbound.langfuse_otel import LangfuseOTelAdapter

                telemetry = LangfuseOTelAdapter()
            else:
                from agent_harness.adapters.mocks.mock_telemetry import MockTelemetryAdapter

                telemetry = MockTelemetryAdapter()
        ports.provide(telemetry=telemetry)
        self._resolved = ports.telemetry


class SandboxClientPlugin:
    """Sandbox client: explicit port/factory > ``SANDBOX_URL`` (HTTP pool) > in-process
    executor when the ``sandbox-executor`` package is installed > unavailable."""

    def __init__(
        self, sandbox: SandboxPort | None = None, *, factory: SandboxFactory | None = None
    ) -> None:
        self._sandbox = sandbox
        self._factory = factory

    def configure(self, ports: HarnessPorts) -> None:
        if self._sandbox is not None:
            ports.provide(sandbox=self._sandbox)
            return
        factory = self._factory or _env_sandbox_factory()
        ports.provide(sandbox_factory=factory)


def _env_sandbox_factory() -> SandboxFactory | None:
    url = os.environ.get("SANDBOX_URL")
    if url:

        def http_factory(artifacts: ArtifactStorePort) -> SandboxPort:
            import httpx

            from agent_harness.adapters.outbound.sandbox_http import HttpSandboxAdapter

            return HttpSandboxAdapter(
                httpx.AsyncClient(base_url=url),
                artifacts,
                shared_token=os.environ.get("SANDBOX_TOKEN") or None,
            )

        return http_factory
    try:
        import sandbox_executor.executor  # noqa: F401
    except ImportError:
        return None

    def local_factory(artifacts: ArtifactStorePort) -> SandboxPort:
        from agent_harness.adapters.outbound.sandbox_http import LocalSandboxAdapter

        return LocalSandboxAdapter(artifacts)

    return local_factory


@dataclass(frozen=True, slots=True)
class A2AServerPlugin:
    """Agent Card contributions for ``to_a2a_asgi()``."""

    skills: tuple[AgentSkillCard, ...] = ()
    version: str | None = None
    url: str | None = None
    enforce_agent_grant: bool = True


class DefaultEnterprisePlugins:
    @staticmethod
    def standard(
        *,
        token_verifier: TokenVerifier | None = None,
        permissions: PermissionPort | None = None,
        telemetry: TelemetryPort | None = None,
        sandbox: SandboxPort | None = None,
        sandbox_factory: SandboxFactory | None = None,
        a2a: A2AServerPlugin | None = None,
    ) -> list[Any]:
        """SSO verification, AAA, OTel telemetry, sandbox client and A2A server defaults."""
        return [
            SSOAuthPlugin(token_verifier),
            AAAPermissionPlugin(permissions),
            TelemetryPlugin(telemetry),
            SandboxClientPlugin(sandbox, factory=sandbox_factory),
            a2a or A2AServerPlugin(),
        ]


# =========================================================================== event forwarding


class _ForwardingBus:
    """``RealtimeBusPort`` decorator that also hands every appended event to a callback."""

    def __init__(self, inner: RealtimeBusPort, on_event: Callable[[StreamEvent], Awaitable[None]]):
        self._inner = inner
        self._on_event = on_event

    async def publish_control(self, auth: AuthContext, signal: ControlSignal) -> None:
        await self._inner.publish_control(auth, signal)

    def subscribe_control(self, auth: AuthContext, session_id: str) -> AsyncIterator[ControlSignal]:
        return self._inner.subscribe_control(auth, session_id)

    async def append_stream_event(self, auth: AuthContext, event: StreamEvent) -> str:
        event_id = await self._inner.append_stream_event(auth, event)
        await self._on_event(event)
        return event_id

    def replay_and_stream(
        self, auth: AuthContext, session_id: str, last_event_id: str | None
    ) -> AsyncIterator[StreamEvent]:
        return self._inner.replay_and_stream(auth, session_id, last_event_id)


class _ThinkingRelay:
    """Coalesce streamed model reasoning into readable A2A ``working`` updates."""

    FLUSH_CHARS = 240

    def __init__(self, emit: Callable[[str], Awaitable[None]], agent_name: str) -> None:
        self._emit = emit
        self._agent = agent_name
        self._buffer = ""

    async def on_event(self, event: StreamEvent) -> None:
        kind = event.event_type
        if kind is StreamEventType.THINKING:
            self._buffer += str(event.payload.get("delta", ""))
            if "\n" in self._buffer:  # emit complete lines, keep the partial tail
                lines, _, self._buffer = self._buffer.rpartition("\n")
                for line in lines.split("\n"):
                    await self._send(line)
            if len(self._buffer) >= self.FLUSH_CHARS:
                await self.flush()
            return
        await self.flush()
        if kind is StreamEventType.TOOL_STATUS and event.payload.get("status") == "started":
            await self._send(f"Calling tool {event.payload.get('tool_name')}…")

    async def flush(self) -> None:
        text, self._buffer = self._buffer, ""
        await self._send(text)

    async def _send(self, text: str) -> None:
        if text.strip():
            await self._emit(f"[{self._agent}] {text.strip()}")


async def _http_put_uploader(ticket: PresignedTicket, data: bytes, content_type: str) -> None:
    if not ticket.url.startswith(("https://", "http://")):
        raise ValidationError("upload ticket URL must be http(s)")
    import httpx

    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.put(
            ticket.url, content=data, headers={"Content-Type": content_type}
        )
    if response.status_code >= 400:
        raise HarnessError(f"upload rejected with HTTP {response.status_code}")


# =========================================================================== AgentApp


class AgentKind(StrEnum):
    MAIN = "main"
    DOMAIN = "domain"


class AgentApp:
    def __init__(
        self,
        *,
        kind: AgentKind,
        name: str,
        description: str,
        system_prompt: str,
        plugins: Sequence[Any] = (),
        ports: HarnessPorts | None = None,
        config: OrchestratorConfig | None = None,
        include_builtin_tools: bool = True,
        auto_create_sessions: bool = False,
        task_handler: Callable[[AuthContext, A2ATaskContext], Awaitable[A2ATaskResult]]
        | None = None,
        uploader: Uploader | None = None,
    ) -> None:
        if not name or not isinstance(name, str):
            raise ValidationError("agent name is required")
        self.kind = kind
        self.name = name
        self.description = description
        self.system_prompt = system_prompt
        self.plugins = tuple(plugins)
        self._explicit_ports = ports or HarnessPorts()
        self._config = config or OrchestratorConfig()
        self._include_builtins = include_builtin_tools
        self._auto_create = auto_create_sessions
        self._task_handler = task_handler
        self._uploader = uploader or _http_put_uploader
        self._ports: HarnessPorts | None = None
        self._runtime: HarnessRuntime | None = None
        self._startup: list[Lifecycle] = []
        self._shutdown: list[Lifecycle] = []
        for plugin in self.plugins:  # fail fast on malformed tool/hook plugins
            if _is_tool_plugin(plugin):
                resolve_plugin(plugin)

    # ------------------------------------------------------------------ constructors
    @classmethod
    def for_main_agent(
        cls,
        name: str = "main_agent",
        description: str = "Enterprise Main Agent",
        *,
        system_prompt: str | None = None,
        system_prompt_path: str | Path | None = None,
        plugins: Sequence[Any] = (),
        ports: HarnessPorts | None = None,
        config: OrchestratorConfig | None = None,
        include_builtin_tools: bool = True,
        auto_create_sessions: bool = False,
    ) -> AgentApp:
        return cls(
            kind=AgentKind.MAIN,
            name=name,
            description=description,
            system_prompt=_load_prompt(name, description, system_prompt, system_prompt_path),
            plugins=plugins,
            ports=ports,
            config=config,
            include_builtin_tools=include_builtin_tools,
            auto_create_sessions=auto_create_sessions,
        )

    @classmethod
    def for_domain_agent(
        cls,
        name: str,
        description: str,
        *,
        system_prompt: str | None = None,
        system_prompt_path: str | Path | None = None,
        plugins: Sequence[Any] = (),
        ports: HarnessPorts | None = None,
        config: OrchestratorConfig | None = None,
        include_builtin_tools: bool = False,
        task_handler: Callable[[AuthContext, A2ATaskContext], Awaitable[A2ATaskResult]]
        | None = None,
        uploader: Uploader | None = None,
    ) -> AgentApp:
        return cls(
            kind=AgentKind.DOMAIN,
            name=name,
            description=description,
            system_prompt=_load_prompt(name, description, system_prompt, system_prompt_path),
            plugins=plugins,
            ports=ports,
            config=config or OrchestratorConfig(max_iterations=10),
            include_builtin_tools=include_builtin_tools,
            task_handler=task_handler,
            uploader=uploader,
        )

    # ------------------------------------------------------------------ lifecycle
    def add_lifecycle(
        self, *, startup: Lifecycle | None = None, shutdown: Lifecycle | None = None
    ) -> None:
        if startup is not None:
            self._startup.append(startup)
        if shutdown is not None:
            self._shutdown.append(shutdown)

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app: Any) -> AsyncIterator[None]:
        try:
            for fn in self._startup:
                await fn()
            yield
        finally:
            if self._runtime is not None:
                try:
                    await self._runtime.turn_service.shutdown()
                except Exception:
                    logger.exception("turn_service shutdown failed")
            for fn in reversed(self._shutdown):
                try:
                    await fn()
                except Exception:
                    logger.exception("shutdown hook failed")

    # ------------------------------------------------------------------ wiring
    @property
    def ports(self) -> HarnessPorts:
        """Ports after infrastructure plugins and defaults are applied (resolved once)."""
        if self._ports is None:
            ports = self._explicit_ports.copy()
            for plugin in self.plugins:
                configure = getattr(plugin, "configure", None)
                if callable(configure):
                    configure(ports)
            self._ports = ports.complete()
        return self._ports

    @property
    def concurrency(self) -> RunConcurrencyGuard | None:
        """The admission guard handed to ``TurnService`` (share it with background workers)."""
        return self.ports.concurrency

    @property
    def runtime(self) -> HarnessRuntime:
        if self._runtime is None:
            self._runtime = self._build(self.ports)
        return self._runtime

    @property
    def authenticator(self) -> Authenticator:
        ports = self.ports
        if ports.token_verifier is None:
            raise ValidationError(
                "no SSO token verifier configured (add DefaultEnterprisePlugins.standard())"
            )
        return Authenticator(ports.token_verifier, ports.permissions)

    def _build(self, ports: HarnessPorts) -> HarnessRuntime:
        assert ports.sessions and ports.artifacts and ports.bus and ports.llm and ports.skills
        assert ports.queue_store is not None and ports.sandbox is not None
        hooks = HookBus()
        registry = ToolRegistry()
        loader = PluginLoader(registry, hooks)
        if self._include_builtins:
            registry.register_builtin(
                builtin_tools(
                    artifacts=ports.artifacts,
                    sandbox=ports.sandbox,
                    sessions=ports.sessions,
                    skills=ports.skills,
                    bus=ports.bus,
                )
            )
            if ports.memory is not None:
                _register_memory_tools(registry, ports.memory)
        loaded: list[LoadedPlugin] = []
        for plugin in self.plugins:
            if not _is_tool_plugin(plugin):
                continue
            manifest, handlers, parallel = resolve_plugin(plugin)
            loaded.append(
                loader.load(
                    manifest,
                    handlers,
                    parallel_safe=parallel,
                    tool_grants=tuple(getattr(plugin, "tool_grant_required", ()) or ()),
                )
            )
        dispatcher = ToolDispatcher(registry, hooks, ports.artifacts)
        assembler = ContextAssembler(
            ports.sessions,
            base_system_prompt=self.system_prompt,
            memory=ports.memory,
            compaction=ports.compaction,
            context_window=ports.llm.context_window,
        )
        queue = PendingQueueManager(ports.queue_store, ports.bus)
        orchestrator = TurnOrchestrator(
            sessions=ports.sessions,
            queue=queue,
            assembler=assembler,
            dispatcher=dispatcher,
            llm=ports.llm,
            bus=ports.bus,
            hooks=hooks,
            memory=ports.memory,
            artifacts=ports.artifacts,
            ingestion=ports.ingestion,
            skills_provider=ports.skills.list_effective_skills,
            config=self._config,
            prompt_fragments=loader.prompt_fragments,
        )
        service = TurnService(
            orchestrator,
            ports.sessions,
            queue,
            ports.bus,
            auto_create_sessions=self._auto_create,
            concurrency=ports.concurrency,
        )
        return HarnessRuntime(
            ports=ports,
            hooks=hooks,
            registry=registry,
            loader=loader,
            dispatcher=dispatcher,
            assembler=assembler,
            queue=queue,
            orchestrator=orchestrator,
            turn_service=service,
            plugins=tuple(loaded),
            concurrency=ports.concurrency,
        )

    def build_ephemeral_runtime(
        self, on_event: Callable[[StreamEvent], Awaitable[None]] | None = None
    ) -> HarnessRuntime:
        """A fresh runtime with private in-memory session/artifact/bus state (per A2A task)."""
        from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
        from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
        from agent_harness.adapters.outbound.redis_bus import InMemoryRealtimeBusAdapter

        base = self.ports
        sessions = InMemorySessionStoreAdapter()
        artifacts = InMemoryArtifactStoreAdapter(session_check=sessions.get_session)
        bus: RealtimeBusPort = InMemoryRealtimeBusAdapter(session_check=sessions.get_session)
        if on_event is not None:
            bus = _ForwardingBus(bus, on_event)
        sandbox = (
            base.sandbox_factory(artifacts)
            if base.sandbox_factory is not None
            else UnavailableSandbox()
        )
        ports = dataclasses.replace(
            base,
            sessions=sessions,
            queue_store=sessions,
            artifacts=artifacts,
            bus=bus,
            sandbox=sandbox,
            memory=None,  # per-query agents keep no cross-request memory
            ingestion=None,
        )
        return self._build(ports)

    # ------------------------------------------------------------------ A2A
    def agent_card(self) -> AgentCard:
        a2a = next((p for p in self.plugins if isinstance(p, A2AServerPlugin)), A2AServerPlugin())
        return AgentCard(
            name=self.name,
            description=self.description,
            version=a2a.version or "1.0.0",
            url=a2a.url or "",
            skills=a2a.skills
            or (AgentSkillCard(id=self.name, name=self.name, description=self.description),),
        )

    async def handle_a2a_task(self, auth: AuthContext, ctx: A2ATaskContext) -> A2ATaskResult:
        """Default domain behaviour: run one stateless harness turn for the A2A query."""
        if self._task_handler is not None:
            return await self._task_handler(auth, ctx)
        relay = _ThinkingRelay(ctx.emit_thinking, self.name)
        runtime = self.build_ephemeral_runtime(relay.on_event)
        sessions = runtime.ports.sessions
        assert sessions is not None
        session = await sessions.create_session(auth, title=f"a2a:{ctx.task_id}"[:200])
        result = await runtime.orchestrator.run_turn(auth, session.id, ctx.query)
        await relay.flush()
        await runtime.orchestrator.drain_background()
        if result.outcome not in (TurnOutcome.COMPLETED, TurnOutcome.MAX_ITERATIONS):
            raise HarnessError(f"{self.name} could not complete the task ({result.outcome})")
        path = await sessions.get_active_path(auth, session.id)
        evidences = _collect_evidences(path, ctx.task_id)
        artifact_ids = await self._upload_outputs(auth, runtime, session.id, path, ctx)
        return A2ATaskResult(text=result.final_text, evidences=evidences, artifact_ids=artifact_ids)

    async def _upload_outputs(
        self,
        auth: AuthContext,
        runtime: HarnessRuntime,
        session_id: str,
        path: Sequence[Any],
        ctx: A2ATaskContext,
    ) -> tuple[str, ...]:
        ticket = ctx.upload_ticket
        if ticket is None or ticket.artifact_id is None:
            return ()
        artifacts = runtime.ports.artifacts
        assert artifacts is not None
        branches = sorted({n.branch_id for n in path if n.branch_id})
        refs = await artifacts.list_visible(auth, session_id, branches, prefix="/")
        csvs = [r for r in refs if r.virtual_path.lower().endswith(".csv")]
        if not csvs:
            return ()
        newest = max(csvs, key=lambda r: (r.created_at is not None, r.created_at))
        data = await artifacts.get_bytes(auth, newest.artifact_id)
        try:
            await self._uploader(ticket, data, newest.content_type or "text/csv")
        except Exception:
            logger.exception("%s: uploading %s failed", self.name, newest.virtual_path)
            return ()
        return (ticket.artifact_id,)

    def to_a2a_asgi(self) -> Any:
        if self.kind is not AgentKind.DOMAIN:
            raise ValidationError("to_a2a_asgi() is only available for domain agents")
        a2a = next((p for p in self.plugins if isinstance(p, A2AServerPlugin)), A2AServerPlugin())
        return create_a2a_app(
            self.agent_card(),
            self.handle_a2a_task,
            self.authenticator,
            enforce_agent_grant=a2a.enforce_agent_grant,
            lifespan=self._lifespan,
        )

    # ------------------------------------------------------------------ HTTP
    def to_fastapi_app(self) -> Any:
        if self.kind is AgentKind.DOMAIN:
            return self.to_a2a_asgi()
        runtime = self.runtime
        return create_main_agent_app(
            runtime.turn_service,
            self.authenticator,
            bus=runtime.ports.bus,
            title=self.name,
            lifespan=self._lifespan,
        )


# =========================================================================== helpers


def _is_tool_plugin(plugin: Any) -> bool:
    return isinstance(plugin, PluginManifest) or isinstance(
        getattr(plugin, "manifest", None), PluginManifest
    )


def _load_prompt(name: str, description: str, prompt: str | None, path: str | Path | None) -> str:
    if prompt is not None and path is not None:
        raise ValidationError("pass system_prompt or system_prompt_path, not both")
    if path is not None:
        text = Path(path).read_text(encoding="utf-8")
        if not text.strip():
            raise ValidationError(f"system prompt file {path} is empty")
        return text
    if prompt is not None:
        return prompt
    return (
        f"You are {name}: {description}\n\n"
        "Answer accurately and concisely. Use the available tools when you need data; "
        "never invent figures, and say so when information is unavailable."
    )


def _register_memory_tools(registry: ToolRegistry, memory: MemoryPort) -> None:
    handle = getattr(memory, "handle_tool_call", None)

    async def update_memory(ctx: Any, args: Mapping[str, Any]) -> str:
        if callable(handle):
            return await handle(ctx.auth, args)
        return await memory.update_memory(ctx.auth, json.dumps(dict(args), ensure_ascii=False))

    for definition in memory.get_tools():
        if registry.get(definition.name) is None:
            registry.register(definition, update_memory, plugin_id="memory")


def _collect_evidences(path: Iterable[Any], task_id: str) -> tuple[EvidenceItem, ...]:
    """Evidence convention: tool results may carry ``metadata.evidences`` (list of dicts)."""
    out: list[EvidenceItem] = []
    for node in path:
        if node.node_type is not NodeType.TOOL_RESULT:
            continue
        for ev in (node.payload.get("metadata") or {}).get("evidences") or []:
            if isinstance(ev, Mapping) and ev.get("excerpt"):
                out.append(
                    EvidenceItem(
                        source_type=EvidenceSourceType.DOMAIN_AGENT,
                        source_title=str(ev.get("source_title") or ev.get("title") or ""),
                        source_locator=str(ev.get("source_locator") or ev.get("locator") or ""),
                        excerpt=str(ev["excerpt"])[:2_000],
                        turn_id=task_id,
                    )
                )
    return tuple(out[:50])
