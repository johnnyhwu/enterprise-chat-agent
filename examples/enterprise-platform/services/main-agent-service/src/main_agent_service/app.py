"""Main Agent Service composition root (spec §2.1 #2, §7.1).

``create_main_agent_runtime()`` wires the shared SDK (``AgentApp.for_main_agent``) with
the Main Plugins:

* ``GuardrailPlugin``        — fail-closed input guardrail (PreRun, priority 100)
* ``TurnPlannerPlugin``      — ``client_options`` -> ``TurnPlan`` (PreRun, priority 80)
* ``A2ARouterPlugin``        — ``call_agent`` → Domain Agents over Google A2A
* ``TKMSPlugin``             — ``search_tkms`` → enterprise knowledge base
* ``SourceReferencePlugin``  — EvidencePool + paragraph citations
* ``MultimodalVisionPlugin`` — ``inspect_image`` / ``render_document_page`` (``[multimodal]``)
* ``DefaultEnterprisePlugins.standard()`` — SSO, AAA, telemetry, sandbox client

``create_app()`` returns the FastAPI app (``uvicorn main_agent_service.app:create_app
--factory``). Modes (environment):

* ``LLM_MODE=mock`` (default) uses the deterministic ``DemoScenarioRouter``;
  ``LLM_MODE=litellm`` talks to a LiteLLM proxy / vLLM (OpenAI-compatible).
  ``LLM_SUPPORTS_VISION`` (default ``true``) — ``false`` sends images as text placeholders.
  Both modes hydrate image references from the ArtifactStore at wire time.
* ``A2A_MODE=mock`` (default) simulates the three Domain Agents in-process;
  ``A2A_MODE=http`` calls the URLs in ``config/agent_config.yaml``.
* ``SANDBOX_MODE=local|http|none``.

Session/artifact/bus storage defaults to the in-memory adapters (single replica demo);
production deployments inject the PostgreSQL / MinIO / Redis adapters through the
``sessions`` / ``artifacts`` / ``bus`` parameters.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent_harness import AgentApp, DefaultEnterprisePlugins, HarnessPorts, HarnessRuntime
from agent_harness.adapters.inbound.auth import TokenVerifier
from agent_harness.adapters.mocks.mock_aaa import (
    CHART_SKILLS,
    MockAAAPermissionAdapter,
    demo_personas,
)
from agent_harness.adapters.mocks.mock_domain_a2a import MockDomainA2AClientAdapter
from agent_harness.adapters.mocks.mock_mcp import MockSourceReferenceAdapter, MockTKMSAdapter
from agent_harness.adapters.outbound.compaction_std import NonDestructiveCompactionAdapter
from agent_harness.adapters.outbound.dbos_runtime import DBOSRuntimeAdapter
from agent_harness.adapters.outbound.fast_upload_ingestion import FastUploadIngestionAdapter
from agent_harness.adapters.outbound.media_processing import PillowMediaProcessor
from agent_harness.adapters.outbound.memory_snapshot import FullSnapshotMemoryAdapter
from agent_harness.adapters.outbound.memory_structured import (
    PgStructuredMemoryBackend,
    StructuredMemoryAdapter,
)
from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
from agent_harness.adapters.outbound.phase2_stores import (
    InMemoryEventInboxAdapter,
    InMemoryOutboxAdapter,
    InMemoryTimerStoreAdapter,
    PgEventInboxAdapter,
    PgOutboxAdapter,
    PgTimerStoreAdapter,
)
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter
from agent_harness.adapters.outbound.redis_bus import InMemoryRealtimeBusAdapter
from agent_harness.adapters.outbound.skill_registry import (
    InMemorySkillSource,
    LayeredSkillRegistryAdapter,
)
from agent_harness.adapters.outbound.token_cipher import AesGcmTokenCipher
from agent_harness.app import SandboxFactory, UnavailableSandbox
from agent_harness.application.always_on_worker import AlwaysOnWorker
from agent_harness.application.concurrency import ConcurrencyPolicy, RunConcurrencyGuard
from agent_harness.application.orchestrator import OrchestratorConfig
from agent_harness.application.turn_service import TurnService
from agent_harness.domain.errors import ValidationError
from agent_harness.ports.context import MemoryPort
from agent_harness.ports.execution import A2AClientPort
from agent_harness.ports.governance import GuardrailPort, PermissionPort, TelemetryPort
from agent_harness.ports.llm import LLMEnginePort
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.runtime import (
    EventInboxPort,
    OutboxPort,
    TaskRuntimePort,
    TimerStorePort,
    TokenCipherPort,
)
from agent_harness.ports.storage import ArtifactStorePort, SessionStorePort
from agent_harness.tools.always_on import NotifyUserPlugin, TimerPlugin
from agent_harness.tools.vision import MultimodalVisionPlugin
from main_agent_service.config import AgentDirectory, ServiceSettings, load_skills
from main_agent_service.demo_llm import DemoScenarioRouter
from main_agent_service.phase2_routes import build_phase2_router
from main_agent_service.plugins import (
    A2ARouterPlugin,
    EvidencePool,
    GuardrailPlugin,
    SourceReferencePlugin,
    TKMSPlugin,
    TurnPlannerPlugin,
)
from main_agent_service.ports import SourceReferencePort, TKMSPort

__all__ = [
    "CHART_SKILLS",
    "MainAgentService",
    "build_concurrency_guard",
    "build_llm",
    "create_app",
    "create_main_agent_runtime",
    "demo_personas",
]

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class MainAgentService:
    settings: ServiceSettings
    agent: AgentApp
    directory: AgentDirectory
    evidence_pool: EvidencePool
    a2a_client: A2AClientPort
    tkms: TKMSPort
    source_ref: SourceReferencePort
    guardrail: GuardrailPort
    inbox: EventInboxPort
    timers: TimerStorePort
    outbox: OutboxPort
    task_runtime: TaskRuntimePort
    always_on_worker: AlwaysOnWorker

    @property
    def runtime(self) -> HarnessRuntime:
        return self.agent.runtime

    @property
    def ports(self) -> HarnessPorts:
        return self.agent.ports

    @property
    def turn_service(self) -> TurnService:
        return self.agent.runtime.turn_service

    def fastapi_app(self) -> Any:
        app = self.agent.to_fastapi_app()
        app.include_router(build_phase2_router(self))
        app.state.main_agent = self
        return app


def build_llm(
    settings: ServiceSettings, *, artifacts: ArtifactStorePort | None = None
) -> LLMEnginePort:
    """``artifacts`` enables wire-time image hydration (image refs → bytes)."""
    if settings.llm_mode == "mock":
        return MockLLMAdapter(
            rules=[DemoScenarioRouter()],
            context_window=settings.llm_context_window,
            artifact_store=artifacts,
            supports_vision=settings.llm_supports_vision,
        )
    vision = {"artifact_store": artifacts, "supports_vision": settings.llm_supports_vision}
    from agent_harness.adapters.outbound.pydantic_ai_llm import PydanticAIModelAdapter

    try:
        if settings.llm_mode == "openrouter":
            return PydanticAIModelAdapter.openrouter(
                api_key=settings.llm_api_key or "sk-or-no-key",
                model_name=settings.llm_model,
                app_name=settings.openrouter_app_name,
                site_url=settings.openrouter_site_url,
                context_window=settings.llm_context_window,
                **vision,
            )
        return PydanticAIModelAdapter.openai_compatible(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key or "sk-no-key",
            model_name=settings.llm_model,
            context_window=settings.llm_context_window,
            **vision,
        )
    except ImportError as exc:  # pragma: no cover - depends on the image
        raise RuntimeError(
            "LLM_MODE=litellm|openrouter needs the OpenAI client: install 'pydantic-ai-slim[openai]'"
        ) from exc


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError(f"environment variable {name} must be an integer") from exc


def build_concurrency_guard(env: Mapping[str, str] | None = None) -> RunConcurrencyGuard:
    """Pod-local run admission control from ``MAX_TOTAL_RUNS`` / ``RESERVED_INTERACTIVE_RUNS``
    / ``MAX_INTERACTIVE_PER_USER`` / ``MAX_BACKGROUND_PER_USER`` (fail fast on bad values)."""
    env = os.environ if env is None else env
    defaults = ConcurrencyPolicy()
    return RunConcurrencyGuard(
        ConcurrencyPolicy(
            max_total_runs=_env_int(env, "MAX_TOTAL_RUNS", defaults.max_total_runs),
            reserved_interactive_runs=_env_int(
                env, "RESERVED_INTERACTIVE_RUNS", defaults.reserved_interactive_runs
            ),
            max_interactive_per_user=_env_int(
                env, "MAX_INTERACTIVE_PER_USER", defaults.max_interactive_per_user
            ),
            max_background_per_user=_env_int(
                env, "MAX_BACKGROUND_PER_USER", defaults.max_background_per_user
            ),
        )
    )


def _sandbox_plugin_args(
    settings: ServiceSettings, *, owned_clients: list[Any] | None = None
) -> dict[str, Any]:
    if settings.sandbox_mode == "none":
        return {"sandbox": UnavailableSandbox()}
    if settings.sandbox_mode == "http":
        url = settings.sandbox_url

        def http_factory(artifacts: ArtifactStorePort) -> Any:
            import httpx

            from agent_harness.adapters.outbound.sandbox_http import HttpSandboxAdapter

            client = httpx.AsyncClient(base_url=url)
            if owned_clients is not None:
                owned_clients.append(client)
            return HttpSandboxAdapter(
                client,
                artifacts,
                shared_token=os.environ.get("SANDBOX_SHARED_TOKEN")
                or os.environ.get("SANDBOX_TOKEN")
                or None,
            )

        return {"sandbox_factory": http_factory}

    def local_factory(artifacts: ArtifactStorePort) -> Any:
        from agent_harness.adapters.outbound.sandbox_http import LocalSandboxAdapter

        return LocalSandboxAdapter(artifacts)

    return {"sandbox_factory": local_factory}


def create_main_agent_runtime(
    settings: ServiceSettings | None = None,
    *,
    llm: LLMEnginePort | None = None,
    a2a_client: A2AClientPort | None = None,
    permissions: PermissionPort | None = None,
    token_verifier: TokenVerifier | None = None,
    sessions: SessionStorePort | None = None,
    artifacts: ArtifactStorePort | None = None,
    bus: RealtimeBusPort | None = None,
    sandbox_factory: SandboxFactory | None = None,
    tkms: TKMSPort | None = None,
    source_ref: SourceReferencePort | None = None,
    guardrail: GuardrailPort | None = None,
    memory: MemoryPort | None = None,
    telemetry: TelemetryPort | None = None,
    directory: AgentDirectory | None = None,
    inbox: EventInboxPort | None = None,
    timers: TimerStorePort | None = None,
    outbox: OutboxPort | None = None,
    token_cipher: TokenCipherPort | None = None,
    task_runtime: TaskRuntimePort | None = None,
    concurrency: RunConcurrencyGuard | None = None,
    extra_plugins: Sequence[Any] = (),
) -> MainAgentService:
    settings = settings or ServiceSettings.from_env()
    directory = directory or AgentDirectory.load(settings.agent_config_path)

    sessions = sessions or InMemorySessionStoreAdapter()
    artifacts = artifacts or InMemoryArtifactStoreAdapter(session_check=sessions.get_session)
    bus = bus or InMemoryRealtimeBusAdapter(session_check=sessions.get_session)
    llm = llm or build_llm(settings, artifacts=artifacts)
    if permissions is None and not os.environ.get("AAA_URL"):
        permissions = MockAAAPermissionAdapter(demo_personas())

    http_client: Any = None
    if a2a_client is None:
        if settings.a2a_mode == "http":
            import httpx

            from agent_harness.adapters.outbound.a2a_client import GoogleA2AClientAdapter

            timeout = max((e.timeout_seconds for e in directory), default=120.0)
            http_client = httpx.AsyncClient(timeout=timeout)
            a2a_client = GoogleA2AClientAdapter(
                http_client, agent_directory=directory.urls(), timeout_seconds=timeout
            )
        else:
            a2a_client = MockDomainA2AClientAdapter(artifacts)

    evidence_pool = EvidencePool()
    tkms = tkms or MockTKMSAdapter()
    source_ref = source_ref or MockSourceReferenceAdapter()
    guardrail_plugin = GuardrailPlugin(guardrail)
    sandbox_clients: list[Any] = []
    sandbox_args: dict[str, Any] = (
        {"sandbox_factory": sandbox_factory}
        if sandbox_factory is not None
        else _sandbox_plugin_args(settings, owned_clients=sandbox_clients)
    )

    cipher = token_cipher or AesGcmTokenCipher.from_secret(
        os.environ.get("TOKEN_CIPHER_KEY", "enterprise-chat-dev-aes256-gcm-key-v1")
    )
    inbox = inbox or InMemoryEventInboxAdapter()
    timers = timers or InMemoryTimerStoreAdapter(cipher=cipher)
    outbox = outbox or InMemoryOutboxAdapter()
    task_runtime = task_runtime or DBOSRuntimeAdapter()
    # ONE guard shared by interactive turns (TurnService) and the AlwaysOnWorker
    concurrency = concurrency or build_concurrency_guard()
    timer_plugin = TimerPlugin(timers)
    notify_plugin = NotifyUserPlugin(outbox)

    plugins: list[Any] = [
        *DefaultEnterprisePlugins.standard(
            token_verifier=token_verifier,
            permissions=permissions,
            telemetry=telemetry,
            **sandbox_args,
        ),
        guardrail_plugin,
        TurnPlannerPlugin(),
        A2ARouterPlugin(
            a2a_client, bus, directory, artifacts=artifacts, evidence_pool=evidence_pool
        ),
        TKMSPlugin(tkms, artifacts, evidence_pool),
        SourceReferencePlugin(source_ref, evidence_pool, sessions),
        MultimodalVisionPlugin(artifacts, PillowMediaProcessor()),
        timer_plugin,
        notify_plugin,
        *extra_plugins,
    ]
    ports = HarnessPorts(
        llm=llm,
        sessions=sessions,
        artifacts=artifacts,
        bus=bus,
        skills=LayeredSkillRegistryAdapter(InMemorySkillSource(load_skills(settings.skills_dir))),
        memory=memory or FullSnapshotMemoryAdapter(),
        compaction=NonDestructiveCompactionAdapter(llm),
        ingestion=FastUploadIngestionAdapter(artifacts),
        task_runtime=task_runtime,
        concurrency=concurrency,
    )
    agent = AgentApp.for_main_agent(
        name=settings.service_name,
        description="Enterprise Main Agent",
        system_prompt_path=settings.system_prompt_path,
        plugins=plugins,
        ports=ports,
        config=OrchestratorConfig(max_iterations=settings.max_iterations),
        auto_create_sessions=settings.auto_create_sessions,
    )
    if http_client is not None:
        agent.add_lifecycle(shutdown=http_client.aclose)
    if sandbox_clients or (sandbox_factory is None and settings.sandbox_mode == "http"):

        async def _close_sandbox_clients() -> None:
            for client in sandbox_clients:
                await client.aclose()

        agent.add_lifecycle(shutdown=_close_sandbox_clients)

    async def _verify_timer_token(timer: Any, token: str) -> Any:
        return await agent.authenticator.authenticate(f"Bearer {token}")

    worker = AlwaysOnWorker(
        inbox=inbox,
        timers=timers,
        sessions=sessions,
        orchestrator=agent.runtime.orchestrator,
        cipher=cipher,
        permissions=permissions,
        auth_verifier=_verify_timer_token,
        concurrency=concurrency,
    )
    return MainAgentService(
        settings=settings,
        agent=agent,
        directory=directory,
        evidence_pool=evidence_pool,
        a2a_client=a2a_client,
        tkms=tkms,
        source_ref=source_ref,
        guardrail=guardrail_plugin.guardrail,
        inbox=inbox,
        timers=timers,
        outbox=outbox,
        task_runtime=task_runtime,
        always_on_worker=worker,
    )


class _LazyAsyncPgPool:
    """AsyncPG pool proxy initialized inside FastAPI lifespan so create_app() stays synchronous."""

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 20) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._pool: Any = None

    async def startup(self) -> None:
        import asyncpg

        self._pool = await asyncpg.create_pool(
            self._dsn, min_size=self._min_size, max_size=self._max_size
        )

    async def shutdown(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def acquire(self) -> Any:
        if self._pool is None:
            raise RuntimeError("asyncpg pool not started; ensure FastAPI lifespan is active")
        return self._pool.acquire()


def create_app(
    settings: ServiceSettings | None = None, service: MainAgentService | None = None
) -> Any:
    """FastAPI app factory: ``uvicorn main_agent_service.app:create_app --factory``."""
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    if service is None:
        settings = settings or ServiceSettings.from_env()
        database_url = os.environ.get("DATABASE_URL", "").strip()
        if database_url:
            import redis.asyncio as aioredis
            from minio import Minio

            from agent_harness.adapters.outbound.memory_snapshot import PgMemoryBackend
            from agent_harness.adapters.outbound.minio_artifact import (
                MinioObjectStorage,
                MinioWithPgFallbackAdapter,
                PgArtifactMetadataStore,
            )
            from agent_harness.adapters.outbound.pg_session_tree import PostgresSessionTreeAdapter
            from agent_harness.adapters.outbound.redis_bus import RedisBusAdapter

            pool = _LazyAsyncPgPool(database_url)
            sessions: SessionStorePort = PostgresSessionTreeAdapter(pool)
            bus_mode = os.environ.get("REALTIME_BUS_MODE", "redis").strip().lower()
            redis_url = os.environ.get("REDIS_URL", "").strip()
            redis_client: Any = None
            if bus_mode == "postgres" or not redis_url:
                from agent_harness.adapters.outbound.pg_bus import PostgresBusAdapter

                bus: RealtimeBusPort = PostgresBusAdapter(pool)
            else:
                redis_client = aioredis.from_url(redis_url, socket_timeout=15.0)
                bus = RedisBusAdapter(redis_client, session_check=sessions.get_session)

            minio_client = Minio(
                os.environ.get("MINIO_ENDPOINT", "minio:9000"),
                access_key=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
                secret_key=os.environ.get("MINIO_SECRET_KEY", "minioadmin123"),
                secure=os.environ.get("MINIO_SECURE", "false").lower() in ("1", "true", "yes"),
            )
            bucket = os.environ.get("MINIO_BUCKET", "enterprise-chat-artifacts")
            artifacts: ArtifactStorePort = MinioWithPgFallbackAdapter(
                MinioObjectStorage(minio_client, bucket),
                PgArtifactMetadataStore(pool),
            )
            cipher = AesGcmTokenCipher.from_secret(
                os.environ.get("TOKEN_CIPHER_KEY", "enterprise-chat-dev-aes256-gcm-key-v1")
            )
            memory_mode = os.environ.get("MEMORY_MODE", "structured").strip().lower()
            pg_memory: MemoryPort = (
                FullSnapshotMemoryAdapter(PgMemoryBackend(pool))
                if memory_mode == "snapshot"
                else StructuredMemoryAdapter(PgStructuredMemoryBackend(pool))
            )
            service = create_main_agent_runtime(
                settings,
                sessions=sessions,
                artifacts=artifacts,
                bus=bus,
                memory=pg_memory,
                inbox=PgEventInboxAdapter(pool),
                timers=PgTimerStoreAdapter(pool, cipher=cipher),
                outbox=PgOutboxAdapter(pool),
                token_cipher=cipher,
            )
            service.agent.add_lifecycle(startup=pool.startup, shutdown=pool.shutdown)
            if redis_client is not None:
                service.agent.add_lifecycle(shutdown=redis_client.aclose)
        else:
            service = create_main_agent_runtime(settings)
    return service.fastapi_app()
