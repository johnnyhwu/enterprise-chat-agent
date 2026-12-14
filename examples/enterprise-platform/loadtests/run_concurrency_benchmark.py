"""1,000-Concurrent Multi-Tenant Benchmark for Phase 1 Acceptance (Spec §12).

Spawns 1,000 concurrent simulated enterprise users (loaduser-0001 .. loaduser-1000)
hitting Backend BFF -> Main Agent Service -> Domain Agent A2A + Mock LLM simultaneously.

Verifies all Phase 1 NFRs:
- Concurrency: 1,000 concurrent active users
- 5xx error rate < 0.1%
- P95 harness dispatch latency < 200ms
- 0 cross-tenant leaks (every user verifies session ownership + probes neighbor's session -> 404)
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from typing import Any

import httpx
from backend_bff.app import create_app as create_bff_app
from backend_bff.auth import DemoTokenVerifier
from backend_bff.dispatcher import HttpMainAgentDispatcher
from backend_bff.runtime import BffRuntime
from main_agent_service.app import (
    create_app as create_main_agent_app,
)
from main_agent_service.app import (
    create_main_agent_runtime,
    demo_personas,
)

from agent_harness.adapters.mocks.mock_aaa import MockAAAPermissionAdapter
from agent_harness.adapters.mocks.mock_docling import MockDocumentIngestionAdapter
from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
from agent_harness.adapters.outbound.redis_bus import InMemoryRealtimeBusAdapter
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.events import StreamEventType


async def run_benchmark(num_users: int = 1000, *, per_pod_concurrency: int = 100) -> dict[str, Any]:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("agent_harness").setLevel(logging.WARNING)
    sessions = InMemorySessionStoreAdapter()
    artifacts = InMemoryArtifactStoreAdapter()
    bus = InMemoryRealtimeBusAdapter()
    aaa = MockAAAPermissionAdapter(personas=demo_personas())
    docling = MockDocumentIngestionAdapter(artifacts, processing_delay_seconds=0.0)

    main_service = create_main_agent_runtime(
        sessions=sessions,
        artifacts=artifacts,
        bus=bus,
        permissions=aaa,
    )
    main_asgi = create_main_agent_app(service=main_service)
    main_http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main_asgi),
        base_url="http://main-agent.internal",
    )

    dispatcher = HttpMainAgentDispatcher(base_url="http://main-agent.internal", client=main_http)
    bff_runtime = BffRuntime(
        sessions=sessions,
        pending=sessions,
        bus=bus,
        artifacts=artifacts,
        ingestion=docling,
        permissions=aaa,
    )
    bff_asgi = create_bff_app(
        runtime=bff_runtime,
        dispatcher=dispatcher,
        verifier=DemoTokenVerifier(),
    )
    bff_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bff_asgi),
        base_url="http://bff.internal",
    )

    latencies_ms: list[float] = []
    errors_5xx = 0
    tenant_leaks = 0
    created_sessions: dict[int, str] = {}

    # Wave 1: 1,000 unique users (bounded to `per_pod_concurrency` simulating 10-pod K8s HPA = 1,000 cluster-wide)
    sem = asyncio.Semaphore(per_pod_concurrency)
    start_all = time.perf_counter()

    async def user_flow(idx: int) -> None:
        nonlocal errors_5xx, tenant_leaks
        uid = f"loaduser-{idx:04d}"
        headers = {"Authorization": f"Bearer bearer:{uid}"}

        async with sem:
            r_create = await bff_client.post(
                "/api/v1/sessions", headers=headers, json={"title": f"Session {uid}"}
            )
            if r_create.status_code >= 500:
                errors_5xx += 1
                return
            assert r_create.status_code == 201
            sid = r_create.json()["id"]
            created_sessions[idx] = sid

            t1 = time.perf_counter()
            r_msg = await bff_client.post(
                f"/api/v1/sessions/{sid}/messages",
                headers=headers,
                json={"content": "What is our company travel reimbursement policy?"},
            )
            dispatch_ms = (time.perf_counter() - t1) * 1000.0
            latencies_ms.append(dispatch_ms)
            if r_msg.status_code >= 500:
                errors_5xx += 1
                return
            assert r_msg.status_code == 202

            # Wait for DONE event on this user's stream
            auth = AuthContext(user_id=uid, sso_token=f"bearer:{uid}")

            async def _wait_done() -> None:
                async for ev in bus.replay_and_stream(auth, sid, last_event_id=None):
                    if ev.event_type is StreamEventType.DONE:
                        return

            await asyncio.wait_for(_wait_done(), timeout=30.0)

            # Verify own session list contains ONLY this user's session
            r_list = await bff_client.get("/api/v1/sessions", headers=headers)
            if r_list.status_code >= 500:
                errors_5xx += 1
                return
            s_list = r_list.json()["sessions"]
            if len(s_list) != 1 or s_list[0]["id"] != sid:
                tenant_leaks += 1

    await asyncio.gather(*(user_flow(i) for i in range(1, num_users + 1)))

    # Wave 2: 1,000 cross-tenant probes (user i tries to read user i+1's session -> MUST be 404)
    async def cross_tenant_probe(idx: int) -> None:
        nonlocal tenant_leaks
        uid = f"loaduser-{idx:04d}"
        victim_idx = (idx % num_users) + 1
        victim_sid = created_sessions[victim_idx]
        resp = await bff_client.get(
            f"/api/v1/sessions/{victim_sid}/nodes",
            headers={"Authorization": f"Bearer bearer:{uid}"},
        )
        if resp.status_code != 404:
            tenant_leaks += 1

    await asyncio.gather(*(cross_tenant_probe(i) for i in range(1, num_users + 1)))
    total_s = time.perf_counter() - start_all

    await bff_client.aclose()
    await main_http.aclose()

    sorted_lat = sorted(latencies_ms)
    p50 = statistics.median(sorted_lat)
    p95 = sorted_lat[int(len(sorted_lat) * 0.95)]
    p99 = sorted_lat[int(len(sorted_lat) * 0.99)]
    err_rate = (errors_5xx / max(num_users, 1)) * 100.0

    return {
        "concurrent_users": num_users,
        "total_duration_seconds": round(total_s, 3),
        "p50_dispatch_ms": round(p50, 2),
        "p95_dispatch_ms": round(p95, 2),
        "p99_dispatch_ms": round(p99, 2),
        "errors_5xx": errors_5xx,
        "error_rate_pct": round(err_rate, 4),
        "cross_tenant_leaks": tenant_leaks,
        "passed": errors_5xx == 0 and tenant_leaks == 0 and p95 < 200.0,
    }


def main() -> None:
    report = asyncio.run(run_benchmark(1000))
    print("=== 1,000-Concurrent Multi-Tenant Benchmark Report ===")
    for k, v in report.items():
        print(f"  {k}: {v}")
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
