"""Backend BFF — Phase 2 Always-On endpoints (spec §21.2 / §21.5).

* ``http`` mode: the BFF is a thin authenticated proxy to the Main Agent Service. The
  caller's own ``Authorization`` / ``X-SSO-Token`` header is forwarded verbatim, forged
  ``user_id`` fields never cross the boundary, and upstream failures map to ``502``.
* ``inprocess`` demo mode: the same JSON contract is served from in-memory harness stores
  (AES-256-GCM encrypted tokens, deduplicated inbox, outbox notifications, worker tick).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from backend_bff.app import (
    HttpPhase2Gateway,
    LocalPhase2Gateway,
    create_app,
)
from backend_bff.demo_agent import build_demo_orchestrator
from backend_bff.runtime import BffSettings

from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, MockTurn
from agent_harness.domain.common import new_id
from agent_harness.domain.runtime import EncryptedTokenBlob, OutboxNotification

ALICE = {"Authorization": "Bearer token-alice"}
BOB = {"Authorization": "Bearer token-bob"}
MAIN_AGENT = "http://main-agent.test"

SETTINGS = BffSettings(
    mock_llm_delay_seconds=0.0,
    docling_delay_seconds=0.0,
    domain_thinking_delay_seconds=0.0,
    sse_heartbeat_seconds=5.0,
)


# =============================================================================== http proxy mode


@dataclass
class Upstream:
    """Records every proxied request and answers with a scripted response."""

    requests: list[httpx.Request] = field(default_factory=list)
    status: int = 200
    body: Any = field(default_factory=lambda: {"ok": True})
    raw: bytes | None = None
    raise_exc: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        return httpx.Response(self.status, json=self.body)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    def last_json(self) -> Any:
        return json.loads(self.last.content) if self.last.content else None


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
async def proxy(upstream: Upstream) -> AsyncIterator[httpx.AsyncClient]:
    settings = BffSettings(dispatch_mode="http", main_agent_url=MAIN_AGENT)
    gateway = HttpPhase2Gateway(
        MAIN_AGENT, client=httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
    )
    app = create_app(settings, phase2_gateway=gateway)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bff"
    ) as client:
        yield client


PROXIED_ROUTES = [
    ("POST", "/api/v1/timers", {"name": "weekly", "prompt": "report", "cron_expr": "0 9 * * 1"}),
    ("GET", "/api/v1/timers", None),
    ("POST", "/api/v1/timers/t-1/pause", None),
    ("POST", "/api/v1/timers/t-1/resume", None),
    ("DELETE", "/api/v1/timers/t-1", None),
    ("POST", "/api/v1/timers/refresh-token", None),
    ("POST", "/api/v1/timers/tick", None),
    ("POST", "/api/v1/inbox", {"external_event_id": "evt-1", "payload": {"prompt": "hi"}}),
    ("GET", "/api/v1/notifications", None),
    ("POST", "/api/v1/notifications/n-1/read", None),
]


@pytest.mark.parametrize(("method", "path", "body"), PROXIED_ROUTES)
async def test_http_mode_proxies_every_phase2_route_with_caller_token(
    proxy: httpx.AsyncClient, upstream: Upstream, method: str, path: str, body: Any
) -> None:
    upstream.body = {"echo": path}
    resp = await proxy.request(method, path, json=body, headers=ALICE)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"echo": path}
    assert len(upstream.requests) == 1
    sent = upstream.last
    assert sent.method == method
    assert str(sent.url).split("?")[0] == f"{MAIN_AGENT}{path}"
    # the caller's own credential is forwarded verbatim — the BFF never mints identity
    assert sent.headers["authorization"] == "Bearer token-alice"
    assert "cookie" not in sent.headers


async def test_http_mode_strips_forged_user_id_from_bodies(
    proxy: httpx.AsyncClient, upstream: Upstream
) -> None:
    await proxy.post(
        "/api/v1/timers",
        headers=ALICE,
        json={"name": "n", "prompt": "p", "kind": "follow_up", "user_id": "bob"},
    )
    sent = upstream.last_json()
    assert "user_id" not in sent
    # only explicitly-sent fields cross the boundary (Main Agent applies its own defaults)
    assert sent == {"name": "n", "prompt": "p", "kind": "follow_up"}

    await proxy.post(
        "/api/v1/inbox",
        headers=ALICE,
        json={"external_event_id": "e", "user_id": "bob", "payload": {"prompt": "x"}},
    )
    sent = upstream.last_json()
    assert "user_id" not in sent and sent["external_event_id"] == "e"


async def test_http_mode_forwards_x_sso_token_and_request_id(
    proxy: httpx.AsyncClient, upstream: Upstream
) -> None:
    resp = await proxy.get(
        "/api/v1/timers", headers={"X-SSO-Token": "token-alice", "X-Request-ID": "req-42"}
    )
    assert resp.status_code == 200
    sent = upstream.last
    assert sent.headers["x-sso-token"] == "token-alice"
    assert sent.headers["x-request-id"] == "req-42"
    assert "authorization" not in sent.headers


async def test_http_mode_forwards_query_params(
    proxy: httpx.AsyncClient, upstream: Upstream
) -> None:
    await proxy.get("/api/v1/timers", params={"active_only": "true"}, headers=ALICE)
    assert upstream.last.url.params["active_only"] == "true"
    await proxy.get("/api/v1/notifications", params={"unread_only": "1"}, headers=ALICE)
    assert upstream.last.url.params["unread_only"] == "true"
    await proxy.get("/api/v1/notifications", headers=ALICE)
    assert "unread_only" not in upstream.last.url.params


async def test_http_mode_rejects_unauthenticated_without_calling_upstream(
    proxy: httpx.AsyncClient, upstream: Upstream
) -> None:
    for method, path, body in PROXIED_ROUTES:
        resp = await proxy.request(method, path, json=body)
        assert resp.status_code == 401, (method, path)
        resp = await proxy.request(
            method, path, json=body, headers={"Authorization": "Bearer forged"}
        )
        assert resp.status_code == 401, (method, path)
    assert upstream.requests == []


@pytest.mark.parametrize("status", [201, 202, 400, 404, 422])
async def test_http_mode_passes_through_upstream_client_statuses(
    proxy: httpx.AsyncClient, upstream: Upstream, status: int
) -> None:
    upstream.status, upstream.body = status, {"detail": f"upstream {status}"}
    resp = await proxy.delete("/api/v1/timers/alice-timer", headers=BOB)
    assert resp.status_code == status
    assert resp.json() == {"detail": f"upstream {status}"}


async def test_http_mode_maps_upstream_errors_to_502(
    proxy: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.status, upstream.body = 500, {"detail": "secret stack trace"}
    resp = await proxy.get("/api/v1/timers", headers=ALICE)
    assert resp.status_code == 502
    assert "secret" not in resp.text

    upstream.status, upstream.raw = 200, b"<html>not json</html>"
    resp = await proxy.get("/api/v1/timers", headers=ALICE)
    assert resp.status_code == 200 and "detail" in resp.json()

    upstream.raise_exc = httpx.ConnectError("down")
    resp = await proxy.get("/api/v1/timers", headers=ALICE)
    assert resp.status_code == 502 and "unreachable" in resp.json()["detail"]


async def test_http_mode_validates_bodies_and_path_ids_before_proxying(
    proxy: httpx.AsyncClient, upstream: Upstream
) -> None:
    resp = await proxy.post("/api/v1/timers", headers=ALICE, json={"name": "", "prompt": "p"})
    assert resp.status_code == 422
    resp = await proxy.post("/api/v1/inbox", headers=ALICE, json={"payload": {}})
    assert resp.status_code == 422
    resp = await proxy.post("/api/v1/timers/..%2F..%2Fadmin/pause", headers=ALICE)
    assert resp.status_code == 404
    assert upstream.requests == []


async def test_http_gateway_requires_base_url() -> None:
    with pytest.raises(ValueError):
        HttpPhase2Gateway("")


# =============================================================================== in-process mode


def _local_app(llm: MockLLMAdapter | None = None) -> Any:
    def factory(rt, st):
        return build_demo_orchestrator(rt, st, llm=llm)

    return create_app(SETTINGS, orchestrator_factory=factory)


@pytest.fixture
async def local() -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    llm = MockLLMAdapter(script=[MockTurn(text="Weekly report ready.")] * 4)
    app = _local_app(llm)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bff"
    ) as client:
        yield client, app


def _gateway(app: Any) -> LocalPhase2Gateway:
    gw = app.state.bff.p2
    assert isinstance(gw, LocalPhase2Gateway)
    return gw


async def test_inprocess_timer_lifecycle_and_encrypted_token(local) -> None:
    client, app = local
    resp = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={"name": "weekly", "prompt": "build report", "cron_expr": "0 9 * * 1"},
    )
    assert resp.status_code == 201, resp.text
    timer = resp.json()
    assert timer["kind"] == "cron" and timer["session_policy"] == "new_session"
    assert timer["status"] == "active" and timer["has_encrypted_token"] is True
    assert "token-alice" not in resp.text  # never echoes the credential
    tid = timer["id"]

    stored = await _gateway(app).timers.get(await _auth(app, "token-alice"), tid)
    assert isinstance(stored.encrypted_token, EncryptedTokenBlob)
    assert b"token-alice" not in stored.encrypted_token.ciphertext

    listed = (await client.get("/api/v1/timers", headers=ALICE)).json()["timers"]
    assert [t["id"] for t in listed] == [tid]

    assert (await client.post(f"/api/v1/timers/{tid}/pause", headers=ALICE)).json()[
        "status"
    ] == "paused"
    active = await client.get("/api/v1/timers", params={"active_only": "true"}, headers=ALICE)
    assert active.json()["timers"] == []
    assert (await client.post(f"/api/v1/timers/{tid}/resume", headers=ALICE)).json()[
        "status"
    ] == "active"

    resp = await client.delete(f"/api/v1/timers/{tid}", headers=ALICE)
    assert resp.status_code == 200 and resp.json() == {"deleted": True, "id": tid}
    assert (await client.get("/api/v1/timers", headers=ALICE)).json()["timers"] == []
    assert (await client.delete(f"/api/v1/timers/{tid}", headers=ALICE)).status_code == 404


async def _auth(app: Any, token: str):
    principal = await app.state.bff.verifier.verify(token)
    return principal.auth


async def test_inprocess_follow_up_defaults_to_reuse_session(local) -> None:
    client, _ = local
    resp = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={"kind": "follow_up", "name": "check", "prompt": "check again", "delay_seconds": 120},
    )
    assert resp.status_code == 201
    assert resp.json()["session_policy"] == "reuse_session"


async def test_inprocess_validation_errors(local) -> None:
    client, _ = local
    bad_cron = await client.post(
        "/api/v1/timers", headers=ALICE, json={"name": "n", "prompt": "p", "cron_expr": "nope"}
    )
    assert bad_cron.status_code == 400
    missing_cron = await client.post(
        "/api/v1/timers", headers=ALICE, json={"name": "n", "prompt": "p"}
    )
    assert missing_cron.status_code == 400
    bad_kind = await client.post(
        "/api/v1/timers", headers=ALICE, json={"kind": "hourly", "name": "n", "prompt": "p"}
    )
    assert bad_kind.status_code == 400
    bad_mode = await client.post(
        "/api/v1/inbox", headers=ALICE, json={"external_event_id": "e", "run_mode": "nope"}
    )
    assert bad_mode.status_code == 400


async def test_inprocess_cross_tenant_isolation_and_forged_user_id(local) -> None:
    client, _ = local
    resp = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={"name": "alice-only", "prompt": "p", "cron_expr": "0 9 * * 1", "user_id": "bob"},
    )
    tid = resp.json()["id"]
    assert (await client.get("/api/v1/timers", headers=BOB)).json()["timers"] == []
    for method, path in [
        ("POST", f"/api/v1/timers/{tid}/pause"),
        ("POST", f"/api/v1/timers/{tid}/resume"),
        ("DELETE", f"/api/v1/timers/{tid}"),
    ]:
        assert (await client.request(method, path, headers=BOB)).status_code == 404
    # Alice's timer survived Bob's attempts untouched
    (timer,) = (await client.get("/api/v1/timers", headers=ALICE)).json()["timers"]
    assert timer["id"] == tid and timer["status"] == "active"


async def test_inprocess_inbox_idempotency_is_per_tenant(local) -> None:
    client, _ = local
    body = {"source": "webhook", "external_event_id": "evt-1", "payload": {"prompt": "hi"}}
    first = await client.post("/api/v1/inbox", headers=ALICE, json=body)
    assert first.status_code == 202 and first.json()["deduplicated"] is False
    second = await client.post("/api/v1/inbox", headers=ALICE, json=body)
    assert second.json() == {**first.json(), "deduplicated": True}
    bob = await client.post("/api/v1/inbox", headers=BOB, json=body)
    assert bob.json()["deduplicated"] is False
    assert bob.json()["event_id"] != first.json()["event_id"]


async def test_inprocess_notifications_list_and_mark_read(local) -> None:
    client, app = local
    gw = _gateway(app)
    alice = await _auth(app, "token-alice")
    notif = OutboxNotification(
        id=new_id(), user_id="alice", title="Report", body="ready", idempotency_key="k1"
    )
    await gw.outbox.enqueue(alice, notif)

    rows = (await client.get("/api/v1/notifications", headers=ALICE)).json()["notifications"]
    assert [n["id"] for n in rows] == [notif.id] and rows[0]["status"] == "pending"
    assert (await client.get("/api/v1/notifications", headers=BOB)).json()["notifications"] == []

    # Bob cannot mark Alice's notification as read
    bob_mark = await client.post(f"/api/v1/notifications/{notif.id}/read", headers=BOB)
    assert bob_mark.json() == {"marked": 0}
    mark = await client.post(f"/api/v1/notifications/{notif.id}/read", headers=ALICE)
    assert mark.json() == {"marked": 1}
    unread = await client.get(
        "/api/v1/notifications", params={"unread_only": "true"}, headers=ALICE
    )
    assert unread.json()["notifications"] == []


async def test_inprocess_x_sso_token_header_authenticates(local) -> None:
    client, _ = local
    resp = await client.post(
        "/api/v1/timers",
        headers={"X-SSO-Token": "token-alice"},
        json={"name": "n", "prompt": "p", "cron_expr": "0 9 * * 1"},
    )
    assert resp.status_code == 201
    listed = await client.get("/api/v1/timers", headers=ALICE)
    assert len(listed.json()["timers"]) == 1
    assert (await client.get("/api/v1/timers", headers={"X-SSO-Token": "bad"})).status_code == 401


async def test_inprocess_tick_runs_due_cron_in_new_scheduled_session(local) -> None:
    client, _ = local
    resp = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={
            "name": "weekly",
            "prompt": "build the weekly report",
            "cron_expr": "0 9 * * 1",
            "fire_immediately": True,
        },
    )
    tid = resp.json()["id"]
    tick = await client.post("/api/v1/timers/tick", headers=ALICE)
    assert tick.status_code == 200, tick.text
    summary = tick.json()
    assert summary["due_timers"] == 1 and summary["enqueued_events"] == 1
    assert summary["executed_runs"] == 1 and summary["errors"] == 0

    sessions = (await client.get("/api/v1/sessions", headers=ALICE)).json()
    titles = [s["title"] for s in sessions["sessions"]]
    assert any(t.startswith("[排程] weekly") for t in titles)
    # cron advanced to the next weekly slot and stays active
    (timer,) = (await client.get("/api/v1/timers", headers=ALICE)).json()["timers"]
    assert timer["id"] == tid and timer["status"] == "active" and timer["last_run_at"]
    # Bob sees no scheduled session
    bob_sessions = (await client.get("/api/v1/sessions", headers=BOB)).json()["sessions"]
    assert not any(s["title"].startswith("[排程]") for s in bob_sessions)


async def test_inprocess_tick_without_orchestrator_is_503() -> None:
    from backend_bff.app import Phase2Response
    from backend_bff.auth import DemoTokenVerifier

    gw = LocalPhase2Gateway(verifier=DemoTokenVerifier())
    principal = await DemoTokenVerifier().verify("token-alice")
    result = await gw.forward(principal, "POST", "/timers/tick", headers={})
    assert result == Phase2Response(503, {"detail": "background runs are unavailable"})
    unknown = await gw.forward(principal, "GET", "/nope", headers={})
    assert unknown.status_code == 404


async def test_inprocess_timer_validation_parity_quota_cron_gaps_and_delay_bounds(local) -> None:
    client, _ = local

    # Oversized delay_seconds must be rejected cleanly (never 500 OverflowError).
    huge_delay = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={
            "kind": "follow_up",
            "name": "huge",
            "prompt": "later",
            "delay_seconds": 365 * 86_400 + 1,
        },
    )
    assert huge_delay.status_code == 422

    # Sub-5-minute cron expressions and irregular bursts are rejected, even with fire_immediately=True.
    for expr in ("* * * * *", "0,10,11,12 * * * *"):
        resp = await client.post(
            "/api/v1/timers",
            headers=ALICE,
            json={
                "kind": "cron",
                "name": "too-fast",
                "prompt": "ping",
                "cron_expr": expr,
                "fire_immediately": True,
            },
        )
        assert resp.status_code == 400, (expr, resp.text)

    # Missing cron_expr is still rejected when fire_immediately=True.
    missing = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={"kind": "cron", "name": "no-expr", "prompt": "ping", "fire_immediately": True},
    )
    assert missing.status_code == 400

    # Active timer quota (20) enforced per tenant.
    for i in range(20):
        ok = await client.post(
            "/api/v1/timers",
            headers=ALICE,
            json={"kind": "follow_up", "name": f"t-{i}", "prompt": "p", "delay_seconds": 60},
        )
        assert ok.status_code == 201, ok.text
    over = await client.post(
        "/api/v1/timers",
        headers=ALICE,
        json={"kind": "follow_up", "name": "t-20", "prompt": "p", "delay_seconds": 60},
    )
    assert over.status_code == 400
    assert "quota" in over.json()["detail"].lower()
