"""Regression tests for the Main Agent side of the v0.2.1 bug-fix batch.

* #1  ``REALTIME_BUS_MODE=postgres`` (or no ``REDIS_URL``) builds ``PostgresBusAdapter``.
* #6  ``/internal/v1/turns/hitl`` honours an explicit ``decision``; ``/cancel`` unblocks a
      turn parked in ``WAITING_HITL``.
* #14 ``demo_personas`` is shared with the BFF (single source of the chart skill grants).
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from main_agent_service import app as main_app
from main_agent_service.config import ServiceSettings
from test_main_agent_service import auth_for, bearer, make_service, new_sid, run_turn, scripted

from agent_harness.adapters.mocks import mock_aaa
from agent_harness.adapters.outbound.pg_bus import PostgresBusAdapter
from agent_harness.adapters.outbound.pydantic_ai_llm import MockTurn
from agent_harness.domain.events import StreamEventType
from agent_harness.domain.session import ToolCallRecord, TurnStatus

# =============================================================================== #1 pg bus


@pytest.mark.parametrize(
    "env",
    [
        {"REALTIME_BUS_MODE": "postgres", "REDIS_URL": "redis://redis:6379/0"},
        {"REALTIME_BUS_MODE": "redis"},  # REDIS_URL unset -> PostgreSQL fallback
    ],
)
def test_bug1_create_app_with_postgres_bus(monkeypatch, env) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@db/enterprise_chat")
    monkeypatch.delenv("REDIS_URL", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    app = main_app.create_app(ServiceSettings())  # used to raise TypeError
    bus = app.state.main_agent.ports.bus
    assert isinstance(bus, PostgresBusAdapter)
    assert isinstance(bus._pool, main_app._LazyAsyncPgPool)  # shared lazy pool, no connect yet


# =============================================================================== #6 HITL


def _asking_llm():
    return scripted(
        MockTurn(
            tool_calls=(
                ToolCallRecord("h1", "ask_user", {"question": "Which quarter?", "options": ["Q1"]}),
            )
        ),
        MockTurn(text="never reached"),
    )


async def test_bug6_hitl_route_honours_explicit_cancel_decision(tmp_path: Path) -> None:
    service, bus, _ = make_service(tmp_path, llm=_asking_llm())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service.fastapi_app()), base_url="http://m"
    ) as c:
        sid = new_sid()
        first = (await run_turn(c, "alice", "Compare quarters", session_id=sid)).json()
        assert first["outcome"] == "waiting_hitl"
        body = {
            "session_id": sid,
            "turn_id": first["turn_id"],
            "answer": "Q1 sounds right to me, go ahead and continue with that one",
            "decision": "cancel",
            "wait": True,
        }
        done = await c.post("/internal/v1/turns/hitl", json=body, headers=bearer("alice"))
        assert done.status_code == 200, done.text
        assert done.json()["outcome"] == "cancelled"
        bad = await c.post(
            "/internal/v1/turns/hitl",
            json={**body, "decision": "maybe"},
            headers=bearer("alice"),
        )
        assert bad.status_code == 422


async def test_bug6_cancel_route_unblocks_waiting_hitl(tmp_path: Path) -> None:
    service, bus, _ = make_service(tmp_path, llm=_asking_llm())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service.fastapi_app()), base_url="http://m"
    ) as c:
        sid = new_sid()
        first = (await run_turn(c, "alice", "Compare quarters", session_id=sid)).json()
        assert first["outcome"] == "waiting_hitl"
        stolen = await c.post(
            "/internal/v1/turns/cancel", json={"session_id": sid}, headers=bearer("bob")
        )
        assert stolen.status_code == 404
        r = await c.post(
            "/internal/v1/turns/cancel", json={"session_id": sid}, headers=bearer("alice")
        )
        assert r.status_code == 202
        result = await service.turn_service.wait(
            await auth_for(service, "alice"), first["turn_id"], timeout_seconds=5
        )
        assert result.outcome.value == "cancelled"
    auth = await auth_for(service, "alice")
    session = await service.ports.sessions.get_session(auth, sid)
    assert session.status is TurnStatus.IDLE and session.active_turn_id is None
    done = bus.of(sid, StreamEventType.DONE)
    assert done[-1].payload["outcome"] == "cancelled"


# =============================================================================== #14 personas


def test_bug14_demo_personas_single_source_of_truth() -> None:
    assert main_app.demo_personas is mock_aaa.demo_personas
    personas = main_app.demo_personas()
    assert {"ag-chart", "ag-grid"} <= personas["alice"].skills
    assert {"ag-chart", "ag-grid"} <= personas["bob"].skills
    assert "ag-grid" in personas["carol"].skills and "ag-chart" not in personas["carol"].skills
    assert personas["default"] == personas["carol"]
    # the plain mock personas stay unchanged (other tests depend on them)
    assert "ag-chart" not in mock_aaa.DEFAULT_PERSONAS["alice"].skills
