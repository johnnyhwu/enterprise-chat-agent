"""REAL Docker Compose End-to-End Integration Test Suite.

Exercises the live 6-container Docker Compose stack:
  - Backend BFF       (http://localhost:8001)
  - Main Agent        (http://localhost:8002)
  - Sandbox Executor  (http://localhost:8003 — Linux container with ripgrep & Landlock)
  - PostgreSQL 16     (localhost:5432 — pgvector + non-superuser `enterprise_chat_app` RLS)
  - Redis 7           (localhost:6379 — real Pub/Sub + Streams Last-Event-ID replay)
  - MinIO             (localhost:9000 — real S3 object storage)

Run with:
    RUN_DOCKER_E2E=1 uv run pytest tests/test_docker_e2e.py -vv
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import asyncpg
import httpx
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_DOCKER_E2E") != "1",
    reason="Set RUN_DOCKER_E2E=1 with `docker compose up -d` running to execute real Docker E2E tests",
)

BFF_URL = os.environ.get("DOCKER_BFF_URL", "http://127.0.0.1:8001")
MAIN_URL = os.environ.get("DOCKER_MAIN_URL", "http://127.0.0.1:8002")
SANDBOX_URL = os.environ.get("DOCKER_SANDBOX_URL", "http://127.0.0.1:8003")
SANDBOX_TOKEN = os.environ.get("SANDBOX_SHARED_TOKEN", "docker-sandbox-secret")
PG_APP_DSN = os.environ.get(
    "DOCKER_PG_APP_DSN",
    "postgresql://enterprise_chat_app:enterprise_chat_app_pass@127.0.0.1:5432/enterprise_chat",
)


def _headers(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer token-{user}"}


async def _collect_sse_until_done(
    client: httpx.AsyncClient,
    session_id: str,
    user: str,
    *,
    last_event_id: str | None = None,
    read_timeout_seconds: float = 20.0,
) -> list[tuple[str, str, dict]]:
    """Read real SSE stream from Docker BFF until a `done` event arrives."""
    headers = _headers(user)
    if last_event_id:
        headers["Last-Event-ID"] = last_event_id
    events: list[tuple[str, str, dict]] = []

    async def _read() -> None:
        async with client.stream(
            "GET",
            f"{BFF_URL}/api/v1/sessions/{session_id}/stream",
            headers=headers,
            timeout=read_timeout_seconds,
        ) as resp:
            assert resp.status_code == 200
            ev_id = ""
            ev_type = ""
            data_lines: list[str] = []
            async for line in resp.aiter_lines():
                if line.startswith("id:"):
                    ev_id = line[3:].strip()
                elif line.startswith("event:"):
                    ev_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif line == "" and data_lines:
                    payload = json.loads("\n".join(data_lines))
                    resolved_type = ev_type or str(payload.get("event_type", ""))
                    events.append((ev_id, resolved_type, payload))
                    if resolved_type == "done":
                        return
                    ev_id = ""
                    ev_type = ""
                    data_lines = []

    await asyncio.wait_for(_read(), timeout=read_timeout_seconds)
    return events


async def test_docker_all_services_healthy_and_ui_served() -> None:
    """All 3 microservice containers report healthy and upgraded Demo UI is live."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        r_bff = await client.get(f"{BFF_URL}/health")
        r_main = await client.get(f"{MAIN_URL}/health")
        r_sbx = await client.get(f"{SANDBOX_URL}/health")
        assert r_bff.status_code == 200
        assert r_main.status_code == 200
        assert r_sbx.status_code == 200
        sbx_health = r_sbx.json()
        assert sbx_health["status"] == "ok"
        assert sbx_health["ripgrep_available"] is True

        # Verify upgraded production Web UI assets
        r_ui = await client.get(f"{BFF_URL}/")
        assert r_ui.status_code == 200
        assert 'id="scenario-grid"' in r_ui.text
        assert 'id="theme-toggle"' in r_ui.text
        assert 'id="drop-overlay"' in r_ui.text
        assert 'id="session-search"' in r_ui.text


async def test_docker_real_linux_sandbox_security_and_grep() -> None:
    """Verify real Linux sandbox-executor container enforces shared token, blocks pip, runs rg."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        # Missing shared token -> 401
        r_unauth = await client.post(f"{SANDBOX_URL}/v1/exec", json={"command": "echo hi"})
        assert r_unauth.status_code == 401

        auth = {"Authorization": f"Bearer {SANDBOX_TOKEN}"}
        # Forbidden pip install -> 403
        r_pip = await client.post(
            f"{SANDBOX_URL}/v1/exec", headers=auth, json={"command": "pip install requests"}
        )
        assert r_pip.status_code == 403

        # Path traversal -> 400
        r_trav = await client.post(
            f"{SANDBOX_URL}/v1/exec",
            headers=auth,
            json={"command": "ls", "files": {"../escape.txt": "aGk="}},
        )
        assert r_trav.status_code == 400

        # Real ripgrep execution inside Linux container
        r_grep = await client.post(
            f"{SANDBOX_URL}/v1/grep",
            headers=auth,
            json={"pattern": "quarterly", "files": {"notes.md": "cXVhcnRlcmx5IHJldmVudWU="}},
        )
        assert r_grep.status_code == 200
        body = r_grep.json()
        assert body["engine"] == "ripgrep"
        assert len(body["matches"]) == 1


async def test_docker_full_e2e_charting_minio_redis_and_postgres_rls() -> None:
    """Full 6-container E2E: BFF -> Main Agent -> Linux Sandbox -> MinIO -> Redis SSE -> PG RLS."""
    async with httpx.AsyncClient(timeout=20.0) as client:
        # 1. Alice creates a session (persisted in real PostgreSQL)
        r_create = await client.post(
            f"{BFF_URL}/api/v1/sessions",
            headers=_headers("alice"),
            json={"title": "Docker E2E Charting"},
        )
        assert r_create.status_code == 201
        sid = r_create.json()["id"]

        # 2. Dispatch charting turn -> Main Agent calls real Linux Sandbox -> writes artifact to MinIO
        r_msg = await client.post(
            f"{BFF_URL}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={"content": "Plot our quarterly revenue chart by region"},
        )
        assert r_msg.status_code == 202

        # 3. Consume real Redis Streams SSE until DONE
        events = await _collect_sse_until_done(client, sid, "alice")
        assert len(events) >= 2
        assert events[-1][1] == "done"

        # 4. Verify Last-Event-ID reconnect replays ONLY strictly newer events from Redis Streams
        midpoint_id = events[0][0]
        replayed = await _collect_sse_until_done(client, sid, "alice", last_event_id=midpoint_id)
        assert len(replayed) == len(events) - 1
        assert all(ev_id != midpoint_id for ev_id, _, _ in replayed)

        # 5. Verify generated chart artifact is stored in REAL MinIO or PG fallback
        r_arts = await client.get(
            f"{BFF_URL}/api/v1/sessions/{sid}/artifacts", headers=_headers("alice")
        )
        assert r_arts.status_code == 200
        paths = [a["virtual_path"] for a in r_arts.json()["artifacts"]]
        assert "/outputs/revenue_by_region.chart.json" in paths

        # 6. Verify Guardrail & TKMS + Citations on real Docker stack
        r_tkms = await client.post(
            f"{BFF_URL}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={"content": "What is our company travel reimbursement policy?"},
        )
        assert r_tkms.status_code == 202
        tkms_events = await _collect_sse_until_done(
            client, sid, "alice", last_event_id=events[-1][0]
        )
        assert any(ev_type == "citation" for _, ev_type, _ in tkms_events)

        # 7. Cross-tenant HTTP penetration as Bob -> MUST be 404
        for url in [
            f"{BFF_URL}/api/v1/sessions/{sid}",
            f"{BFF_URL}/api/v1/sessions/{sid}/nodes",
            f"{BFF_URL}/api/v1/sessions/{sid}/artifacts",
            f"{BFF_URL}/api/v1/sessions/{sid}/stream",
        ]:
            r_bob = await client.get(url, headers=_headers("bob"))
            assert r_bob.status_code == 404, f"Leak on {url}: {r_bob.status_code}"

    # 8. REAL PostgreSQL Engine-Level RLS Verification as non-superuser `enterprise_chat_app`!
    conn = await asyncpg.connect(PG_APP_DSN)
    try:
        # Without app.current_user_id set -> 0 rows visible
        async with conn.transaction():
            rows_unset = await conn.fetch("SELECT id FROM sessions WHERE id = $1", uuid.UUID(sid))
            assert rows_unset == []

        # As Bob -> Alice's session is 100% invisible at PG engine level
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_user_id', 'bob', true)")
            rows_bob = await conn.fetch("SELECT id FROM sessions WHERE id = $1", uuid.UUID(sid))
            assert rows_bob == []

        # As Bob attempting to INSERT a row stamped user_id='alice' -> REJECTED by RLS WITH CHECK
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_user_id', 'bob', true)")
                await conn.execute(
                    "INSERT INTO sessions (id, user_id, title) VALUES ($1, 'alice', 'forged')",
                    uuid.uuid4(),
                )

        # As Alice -> Alice's session IS visible
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_user_id', 'alice', true)")
            rows_alice = await conn.fetch("SELECT id FROM sessions WHERE id = $1", uuid.UUID(sid))
            assert len(rows_alice) == 1
    finally:
        await conn.close()


async def test_docker_turn_plan_client_options_e2e() -> None:
    """Verify TurnPlan + client_options end-to-end through live Nginx -> BFF -> Main Agent -> Redis/PG."""
    ui_url = os.environ.get("DOCKER_UI_URL", "http://127.0.0.1:8080")
    async with httpx.AsyncClient(timeout=20.0) as client:
        # 0. Identity key inside client_options MUST be rejected with 422
        sid = (
            await client.post(
                f"{ui_url}/api/v1/sessions",
                headers=_headers("alice"),
                json={"title": "Docker TurnPlan E2E"},
            )
        ).json()["id"]

        r_bad = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={"content": "hi", "client_options": {"user_id": "bob"}},
        )
        assert r_bad.status_code == 422

        # 1. tkms_spaces=[] disables search_tkms & suppresses TKMS tool + citations
        r_no_tkms = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={
                "content": "What is our company travel reimbursement policy?",
                "client_options": {"tkms_spaces": []},
            },
        )
        assert r_no_tkms.status_code == 202
        ev1 = await _collect_sse_until_done(client, sid, "alice")
        assert not any(
            t == "tool_status" and p.get("payload", {}).get("tool_name") == "search_tkms"
            for _, t, p in ev1
        )
        done1 = ev1[-1][2].get("payload", {})
        assert "search_tkms" in (done1.get("turn_plan") or {}).get("disabled_tools", [])

        # 2. mode="chat_only" disables all tool calls (tool_choice="none")
        r_chat = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={
                "content": "Plot our quarterly revenue chart by region",
                "client_options": {"mode": "chat_only"},
            },
        )
        assert r_chat.status_code == 202
        ev2 = await _collect_sse_until_done(client, sid, "alice", last_event_id=ev1[-1][0])
        assert not any(t == "tool_status" for _, t, _ in ev2)
        done2 = ev2[-1][2].get("payload", {})
        assert (done2.get("turn_plan") or {}).get("first_iter_tool_choice") == "none"

        # 3. disabled_agents=["finance_agent"] blocks A2A call_agent to finance_agent
        r_no_fin = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={
                "content": "Show finance revenue by quarter",
                "client_options": {"disabled_agents": ["finance_agent"]},
            },
        )
        assert r_no_fin.status_code == 202
        ev3 = await _collect_sse_until_done(client, sid, "alice", last_event_id=ev2[-1][0])
        assert not any(t == "domain_thinking" for _, t, _ in ev3)
        done3 = ev3[-1][2].get("payload", {})
        assert "finance_agent" in (done3.get("turn_plan") or {}).get("disabled_agents", [])


async def test_docker_multimodal_four_lanes_and_vision_e2e() -> None:
    """Verify v0.3.0 Four-Lane Fast Upload, lazy inline image download, tenant isolation, and vision turn in Docker."""
    import io

    import pymupdf as fitz
    from PIL import Image

    ui_url = os.environ.get("DOCKER_UI_URL", "http://127.0.0.1:8080")
    async with httpx.AsyncClient(timeout=30.0) as client:
        sid = (
            await client.post(
                f"{ui_url}/api/v1/sessions",
                headers=_headers("alice"),
                json={"title": "Docker Multimodal E2E"},
            )
        ).json()["id"]

        # 1. Lane B (Tabular CSV) -> ready immediately with profile.md
        csv_bytes = b"region,q1,q2\nAPAC,120,145\nEMEA,95,110\nNA,210,230\n"
        r_csv = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/uploads",
            headers=_headers("alice"),
            files={"file": ("revenue.csv", csv_bytes, "text/csv")},
        )
        assert r_csv.status_code == 201, r_csv.text
        csv_body = r_csv.json()
        assert csv_body["lane"] == "tabular"
        assert csv_body["status"] == "ready"
        assert csv_body.get("profile_path", "").endswith("profile.md")

        # 2. Lane C (Image 2400x1200 PNG) -> downscaled display <= 1568px + inline download + tenant isolation
        img = Image.new("RGB", (2400, 1200), color=(42, 118, 210))
        img_buf = io.BytesIO()
        img.save(img_buf, format="PNG")
        r_img = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/uploads",
            headers=_headers("alice"),
            files={"file": ("dashboard.png", img_buf.getvalue(), "image/png")},
        )
        assert r_img.status_code == 201, r_img.text
        img_body = r_img.json()
        assert img_body["lane"] == "image"
        assert img_body["status"] == "ready"
        assert img_body["orig_width"] == 2400 and img_body["orig_height"] == 1200
        assert max(img_body["disp_width"], img_body["disp_height"]) <= 1568
        display_id = img_body["display_artifact_id"]
        assert display_id

        # Authenticated inline download succeeds for Alice, 404 for Bob
        r_dl_alice = await client.get(
            f"{ui_url}/api/v1/artifacts/{display_id}/download?inline=1",
            headers=_headers("alice"),
        )
        assert r_dl_alice.status_code == 200
        assert "inline" in r_dl_alice.headers.get("content-disposition", "")
        r_dl_bob = await client.get(
            f"{ui_url}/api/v1/artifacts/{display_id}/download?inline=1",
            headers=_headers("bob"),
        )
        assert r_dl_bob.status_code == 404

        # 3. Lane D (2-page PDF: page 1 text, page 2 blank/scanned) -> scanned_pages == [2]
        pdf_doc = fitz.open()
        p1 = pdf_doc.new_page()
        p1.insert_text((72, 72), "Quarterly Enterprise Revenue Report 2026 — Summary Section")
        pdf_doc.new_page()  # blank / scanned page
        pdf_bytes = pdf_doc.tobytes()
        pdf_doc.close()

        r_pdf = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/uploads",
            headers=_headers("alice"),
            files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_pdf.status_code == 201, r_pdf.text
        pdf_body = r_pdf.json()
        assert pdf_body["lane"] == "document"
        assert pdf_body["pages"] == 2
        assert pdf_body["scanned_pages"] == [2]

        # 4. Step 0 Security Gate: password-protected PDF rejected with 400
        enc_doc = fitz.open()
        enc_doc.new_page().insert_text((72, 72), "Secret")
        enc_bytes = enc_doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw="secret123",
            owner_pw="owner123",
        )
        enc_doc.close()
        r_enc = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/uploads",
            headers=_headers("alice"),
            files={"file": ("locked.pdf", enc_bytes, "application/pdf")},
        )
        assert r_enc.status_code == 400

        # 5. Send a user turn attaching the image -> /tree stores lightweight image_refs (NO base64!)
        r_msg = await client.post(
            f"{ui_url}/api/v1/sessions/{sid}/messages",
            headers=_headers("alice"),
            json={
                "content": "Please inspect this uploaded chart image and zoom into the top-left.",
                "attachment_ids": [img_body["artifact_id"]],
            },
        )
        assert r_msg.status_code == 202, r_msg.text
        events = await _collect_sse_until_done(client, sid, "alice")
        assert events[-1][1] == "done"

        tree = (
            await client.get(f"{ui_url}/api/v1/sessions/{sid}/tree", headers=_headers("alice"))
        ).json()
        path_nodes = tree.get("active_path") or []
        user_nodes = [n for n in path_nodes if n.get("node_type") == "user"]
        assert any(n["payload"].get("image_refs") for n in user_nodes)
        assert "data:image/" not in str(tree)


async def test_docker_phase2_always_on_e2e() -> None:
    """Verify Phase 2 Always-On end-to-end against live 9-container Docker stack (Nginx -> BFF -> Main Agent -> PG RLS)."""
    ui_url = os.environ.get("DOCKER_UI_URL", "http://127.0.0.1:8080")
    async with httpx.AsyncClient(timeout=30.0) as client:
        # 1. Create an originating session for Alice's follow-up timer
        orig_sess = (
            await client.post(
                f"{ui_url}/api/v1/sessions",
                headers=_headers("alice"),
                json={"title": "Phase 2 Follow-up Origin"},
            )
        ).json()
        orig_sid = orig_sess["id"]

        # 2. Create Cron timer (defaults to new_session) & Follow-up timer (defaults to reuse_session)
        r_cron = await client.post(
            f"{ui_url}/api/v1/timers",
            headers=_headers("alice"),
            json={
                "kind": "cron",
                "name": "Docker Weekly Digest",
                "prompt": "Summarize weekly operational status.",
                "cron_expr": "0 9 * * 1",
                "fire_immediately": True,
            },
        )
        assert r_cron.status_code == 201, r_cron.text
        cron_timer = r_cron.json()
        assert cron_timer["session_policy"] == "new_session"
        assert cron_timer["has_encrypted_token"] is True

        r_fu = await client.post(
            f"{ui_url}/api/v1/timers",
            headers=_headers("alice"),
            json={
                "kind": "follow_up",
                "name": "Docker Follow-up Check",
                "prompt": "Check back on the previous request.",
                "session_id": orig_sid,
                "fire_immediately": True,
            },
        )
        assert r_fu.status_code == 201, r_fu.text
        fu_timer = r_fu.json()
        assert fu_timer["session_policy"] == "reuse_session"
        assert fu_timer["has_encrypted_token"] is True

        # 3. Verify strict PG RLS cross-tenant isolation: Bob cannot see or delete Alice's timers
        bob_list = (await client.get(f"{ui_url}/api/v1/timers", headers=_headers("bob"))).json()
        bob_ids = {t["id"] for t in bob_list.get("timers", [])}
        assert cron_timer["id"] not in bob_ids
        assert fu_timer["id"] not in bob_ids
        r_bob_del = await client.delete(
            f"{ui_url}/api/v1/timers/{cron_timer['id']}", headers=_headers("bob")
        )
        assert r_bob_del.status_code == 404

        # 4. Trigger scheduler tick -> Cron opens new [排程] session, Follow-up reuses orig_sid
        r_tick = await client.post(f"{ui_url}/api/v1/timers/tick", headers=_headers("alice"))
        assert r_tick.status_code == 200, r_tick.text
        tick_body = r_tick.json()
        assert tick_body["due_timers"] >= 2
        assert tick_body["executed_runs"] >= 2
        assert tick_body["errors"] == 0

        alice_sessions = (
            await client.get(f"{ui_url}/api/v1/sessions", headers=_headers("alice"))
        ).json()
        sess_list = (
            alice_sessions
            if isinstance(alice_sessions, list)
            else alice_sessions.get("sessions", [])
        )
        assert any("[排程] Docker Weekly Digest" in (s.get("title") or "") for s in sess_list)

        # Follow-up reused orig_sid and appended an assistant turn
        orig_tree = (
            await client.get(f"{ui_url}/api/v1/sessions/{orig_sid}/tree", headers=_headers("alice"))
        ).json()
        assert any(n.get("node_type") == "assistant" for n in (orig_tree.get("active_path") or []))

        # 5. Event Inbox deduplication against live PG UNIQUE constraint
        ext_id = f"docker-e2e-evt-{uuid.uuid4()}"
        r_in1 = await client.post(
            f"{ui_url}/api/v1/inbox",
            headers=_headers("alice"),
            json={"source": "webhook", "external_event_id": ext_id, "payload": {"prompt": "ping"}},
        )
        assert r_in1.status_code == 202 and r_in1.json()["deduplicated"] is False
        r_in2 = await client.post(
            f"{ui_url}/api/v1/inbox",
            headers=_headers("alice"),
            json={"source": "webhook", "external_event_id": ext_id, "payload": {"prompt": "ping"}},
        )
        assert r_in2.status_code == 202 and r_in2.json()["deduplicated"] is True

        # 6. Refresh encrypted timer tokens & verify Notifications endpoint + cleanup
        r_ref = await client.post(
            f"{ui_url}/api/v1/timers/refresh-token", headers=_headers("alice")
        )
        assert r_ref.status_code == 200 and r_ref.json()["refreshed"] >= 1
        r_notif = await client.get(f"{ui_url}/api/v1/notifications", headers=_headers("alice"))
        assert r_notif.status_code == 200 and "notifications" in r_notif.json()

        await client.delete(f"{ui_url}/api/v1/timers/{cron_timer['id']}", headers=_headers("alice"))
        await client.delete(f"{ui_url}/api/v1/timers/{fu_timer['id']}", headers=_headers("alice"))
