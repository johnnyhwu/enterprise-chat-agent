"""Composition root for the BFF's outbound ports (settings + adapter wiring).

Two storage profiles:

* ``memory`` (default) — in-process twins of the production adapters
  (``InMemorySessionStoreAdapter``, ``InMemoryRealtimeBusAdapter``,
  ``InMemoryArtifactStoreAdapter``). Zero infrastructure: ``uvicorn backend_bff.app:app``.
* ``postgres`` — PostgreSQL session tree + RLS, Redis Streams bus and MinIO with PG
  fallback, shared with the Main Agent Service pods.

Upload ingestion (``BFF_INGESTION_MODE``):

* ``fast`` (default) — ``FastUploadIngestionAdapter``: Step-0 security gate + synchronous
  Four-Lane preprocessing (text / tabular / image / document) at upload time;
* ``mock`` — the legacy asynchronous ``MockDocumentIngestionAdapter`` (Docling stand-in).
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from agent_harness.adapters.mocks.mock_aaa import MockAAAPermissionAdapter, demo_personas
from agent_harness.adapters.mocks.mock_docling import MockDocumentIngestionAdapter
from agent_harness.adapters.outbound.fast_upload_ingestion import FastUploadIngestionAdapter
from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
from agent_harness.adapters.outbound.redis_bus import InMemoryRealtimeBusAdapter
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.ports.execution import DocumentIngestionPort
from agent_harness.ports.governance import PermissionPort
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import ArtifactStorePort, PendingQueuePort, SessionStorePort


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw not in (None, "") else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw not in (None, "") else default


@dataclass(frozen=True, slots=True)
class BffSettings:
    dispatch_mode: str = "inprocess"  # "inprocess" | "http"
    main_agent_url: str = ""
    storage: str = "memory"  # "memory" | "postgres"
    database_url: str = ""
    redis_url: str = ""
    minio_endpoint: str = ""
    minio_access_key: str = field(default="", repr=False)
    minio_secret_key: str = field(default="", repr=False)
    minio_bucket: str = "agent-artifacts"
    minio_secure: bool = False
    allow_demo_tokens: bool = True
    max_active_turns_per_user: int = 5
    max_upload_bytes: int = 50 * 1024 * 1024
    sse_heartbeat_seconds: float = 15.0
    mock_llm_delay_seconds: float = 0.02
    docling_delay_seconds: float = 1.5
    domain_thinking_delay_seconds: float = 0.3
    dispatch_timeout_seconds: float = 10.0
    serve_ui: bool = True
    ingestion_mode: str = "fast"  # "fast" | "mock"

    @classmethod
    def from_env(cls) -> BffSettings:
        main_agent_url = os.environ.get("MAIN_AGENT_URL", "").rstrip("/")
        mode = os.environ.get("BFF_DISPATCH_MODE") or ("http" if main_agent_url else "inprocess")
        database_url = os.environ.get("DATABASE_URL", "")
        storage = os.environ.get("BFF_STORAGE") or ("postgres" if database_url else "memory")
        return cls(
            dispatch_mode=mode.strip().lower(),
            main_agent_url=main_agent_url,
            storage=storage.strip().lower(),
            database_url=database_url,
            redis_url=os.environ.get("REDIS_URL", ""),
            minio_endpoint=os.environ.get("MINIO_ENDPOINT", ""),
            minio_access_key=os.environ.get("MINIO_ACCESS_KEY", ""),
            minio_secret_key=os.environ.get("MINIO_SECRET_KEY", ""),
            minio_bucket=os.environ.get("MINIO_BUCKET", "agent-artifacts"),
            minio_secure=_env_bool("MINIO_SECURE", False),
            allow_demo_tokens=_env_bool("BFF_ALLOW_DEMO_TOKENS", True),
            max_active_turns_per_user=_env_int("BFF_MAX_ACTIVE_TURNS_PER_USER", 5),
            max_upload_bytes=_env_int("BFF_MAX_UPLOAD_BYTES", 50 * 1024 * 1024),
            sse_heartbeat_seconds=_env_float("BFF_SSE_HEARTBEAT_SECONDS", 15.0),
            mock_llm_delay_seconds=_env_float("BFF_MOCK_LLM_DELAY_SECONDS", 0.02),
            docling_delay_seconds=_env_float("BFF_DOCLING_DELAY_SECONDS", 1.5),
            domain_thinking_delay_seconds=_env_float("BFF_DOMAIN_THINKING_DELAY_SECONDS", 0.3),
            dispatch_timeout_seconds=_env_float("BFF_DISPATCH_TIMEOUT_SECONDS", 10.0),
            serve_ui=_env_bool("BFF_SERVE_UI", True),
            ingestion_mode=os.environ.get("BFF_INGESTION_MODE", "fast").strip().lower(),
        )


@dataclass(slots=True)
class BffRuntime:
    """Every outbound port the BFF (and an in-process Main Agent) shares."""

    sessions: SessionStorePort
    pending: PendingQueuePort
    bus: RealtimeBusPort
    artifacts: ArtifactStorePort
    ingestion: DocumentIngestionPort
    permissions: PermissionPort | None
    queue: PendingQueueManager = field(init=False)
    closers: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.queue = PendingQueueManager(self.pending, self.bus)

    async def aclose(self) -> None:
        for closer in reversed(self.closers):
            with contextlib.suppress(Exception):
                await closer()
        self.closers.clear()


def build_ingestion(
    settings: BffSettings, artifacts: ArtifactStorePort
) -> FastUploadIngestionAdapter | MockDocumentIngestionAdapter:
    if settings.ingestion_mode == "mock":
        return MockDocumentIngestionAdapter(
            artifacts, processing_delay_seconds=settings.docling_delay_seconds
        )
    if settings.ingestion_mode != "fast":
        raise ValueError("BFF_INGESTION_MODE must be 'fast' or 'mock'")
    return FastUploadIngestionAdapter(artifacts)


def build_memory_runtime(settings: BffSettings | None = None) -> BffRuntime:
    settings = settings or BffSettings()
    store = InMemorySessionStoreAdapter()

    async def session_check(auth: Any, session_id: str) -> None:
        await store.get_session(auth, session_id)

    bus = InMemoryRealtimeBusAdapter(session_check=session_check)
    artifacts = InMemoryArtifactStoreAdapter(session_check=session_check)
    ingestion = build_ingestion(settings, artifacts)
    runtime = BffRuntime(
        sessions=store,
        pending=store,
        bus=bus,
        artifacts=artifacts,
        ingestion=ingestion,
        permissions=MockAAAPermissionAdapter(demo_personas()),
    )
    runtime.closers.append(ingestion.aclose)
    return runtime


async def build_postgres_runtime(settings: BffSettings) -> BffRuntime:  # pragma: no cover
    """Production wiring (needs PostgreSQL, Redis and MinIO; exercised in integration envs)."""
    import asyncpg
    import redis.asyncio as aioredis
    from minio import Minio

    from agent_harness.adapters.outbound.minio_artifact import (
        MinioObjectStorage,
        MinioWithPgFallbackAdapter,
        PgArtifactMetadataStore,
    )
    from agent_harness.adapters.outbound.pg_session_tree import PostgresSessionTreeAdapter
    from agent_harness.adapters.outbound.redis_bus import RedisBusAdapter

    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=20)
    store = PostgresSessionTreeAdapter(pool)

    async def session_check(auth: Any, session_id: str) -> None:
        await store.get_session(auth, session_id)

    redis_client: Any = None
    bus_mode = os.environ.get("REALTIME_BUS_MODE", "redis").strip().lower()
    if bus_mode == "postgres" or not settings.redis_url:
        from agent_harness.adapters.outbound.pg_bus import PostgresBusAdapter

        bus: RealtimeBusPort = PostgresBusAdapter(pool)
    else:
        redis_client = aioredis.from_url(settings.redis_url, socket_timeout=15.0)
        bus = RedisBusAdapter(redis_client, session_check=session_check)
    client = Minio(
        settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=settings.minio_secure,
    )
    artifacts = MinioWithPgFallbackAdapter(
        MinioObjectStorage(client, settings.minio_bucket), PgArtifactMetadataStore(pool)
    )
    # AAA is a Clean Mock Adapter in Phase 1 (spec §12.1); uploads use the Fast lanes.
    ingestion = build_ingestion(settings, artifacts)
    runtime = BffRuntime(
        sessions=store,
        pending=store,
        bus=bus,
        artifacts=artifacts,
        ingestion=ingestion,
        permissions=MockAAAPermissionAdapter(demo_personas()),
    )
    closers: list[Callable[[], Awaitable[Any]]] = [pool.close, ingestion.aclose]
    if redis_client is not None:
        closers.append(redis_client.aclose)
    runtime.closers.extend(closers)
    return runtime
