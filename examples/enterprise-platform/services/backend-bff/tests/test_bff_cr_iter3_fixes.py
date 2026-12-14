"""Regression tests for Codebase Fix Iteration 3 — Backend BFF (C3-1, C3-4)."""

from __future__ import annotations

import io
import urllib.parse
from collections.abc import AsyncIterator

import httpx
import pymupdf
import pytest
from backend_bff.app import create_app
from backend_bff.demo_agent import build_demo_orchestrator
from backend_bff.runtime import BffSettings
from PIL import Image

from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, MockTurn

ALICE = {"Authorization": "Bearer token-alice"}
BOB = {"Authorization": "Bearer token-bob"}

SETTINGS = BffSettings(
    mock_llm_delay_seconds=0.0,
    docling_delay_seconds=0.0,
    domain_thinking_delay_seconds=0.0,
    sse_heartbeat_seconds=5.0,
)


def _tiny_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
async def bff_client() -> AsyncIterator[httpx.AsyncClient]:
    def _orch_factory(rt, settings):
        return build_demo_orchestrator(
            rt,
            settings,
            llm=MockLLMAdapter(script=[MockTurn(text="background ok")] * 4),
        )

    app = create_app(settings=SETTINGS, orchestrator_factory=_orch_factory)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bff.test",
        ) as client,
    ):
        yield client


# =============================================================================== C3-1


async def test_bff_inprocess_tick_is_scoped_to_caller_tenant(bff_client: httpx.AsyncClient) -> None:
    """C3-1: Bob's POST /api/v1/timers/tick must neither fire nor lease Alice's due timer."""
    create_resp = await bff_client.post(
        "/api/v1/timers",
        json={
            "kind": "cron",
            "name": "alice report",
            "prompt": "Generate Alice's report",
            "cron_expr": "0 9 * * 1",
            "fire_immediately": True,
        },
        headers=ALICE,
    )
    assert create_resp.status_code == 201, create_resp.text

    # Bob ticks -> must see 0 due timers and must not execute or lease Alice's timer
    bob_tick = await bff_client.post("/api/v1/timers/tick", headers=BOB)
    assert bob_tick.status_code == 200, bob_tick.text
    assert bob_tick.json()["due_timers"] == 0
    assert bob_tick.json()["executed_runs"] == 0

    # Alice ticks -> her due timer is still untouched and fires cleanly
    alice_tick = await bff_client.post("/api/v1/timers/tick", headers=ALICE)
    assert alice_tick.status_code == 200, alice_tick.text
    assert alice_tick.json()["due_timers"] == 1
    assert alice_tick.json()["executed_runs"] == 1


# =============================================================================== C3-4


async def test_cjk_filename_download_and_inline_preview_rfc5987(
    bff_client: httpx.AsyncClient,
) -> None:
    """C3-4: CJK filenames download and preview with HTTP 200 and RFC 5987 Content-Disposition."""
    sess = await bff_client.post("/api/v1/sessions", json={"title": "cjk"}, headers=ALICE)
    assert sess.status_code == 201, sess.text
    sid = sess.json()["id"]

    # 1. CJK PDF -> attachment download
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Q4 Financial Report")
    pdf_bytes = doc.tobytes()
    pdf_upload = await bff_client.post(
        f"/api/v1/sessions/{sid}/uploads",
        files={"file": ("財報.pdf", pdf_bytes, "application/pdf")},
        headers=ALICE,
    )
    assert pdf_upload.status_code in (200, 201, 202), pdf_upload.text
    pdf_id = pdf_upload.json()["artifact"]["id"]

    dl = await bff_client.get(f"/api/v1/artifacts/{pdf_id}/download", headers=ALICE)
    assert dl.status_code == 200, dl.text
    cd = dl.headers["content-disposition"]
    assert cd.startswith("attachment; ")
    assert cd.isascii()
    assert f"filename*=UTF-8''{urllib.parse.quote('財報.pdf', safe='')}" in cd

    # 2. CJK PNG -> inline preview via /content and download via /download
    png_upload = await bff_client.post(
        f"/api/v1/sessions/{sid}/uploads",
        files={"file": ("營收圖表.png", _tiny_png(), "image/png")},
        headers=ALICE,
    )
    assert png_upload.status_code in (200, 201, 202), png_upload.text
    png_id = png_upload.json()["artifact"]["id"]

    inline = await bff_client.get(
        f"/api/v1/sessions/{sid}/artifacts/{png_id}/content", headers=ALICE
    )
    assert inline.status_code == 200, inline.text
    cd_inline = inline.headers["content-disposition"]
    assert cd_inline.startswith("inline; ")
    assert cd_inline.isascii()
    assert f"filename*=UTF-8''{urllib.parse.quote('營收圖表.png', safe='')}" in cd_inline
