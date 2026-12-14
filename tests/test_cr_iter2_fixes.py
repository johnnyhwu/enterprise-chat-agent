"""Regression tests for Codebase Review Iteration 2 (approved fixes C2-1 … C2-28).

Every test uses in-memory fakes or lightweight stub asyncpg pools (zero network / DB).
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from test_m2_application_and_tools import ALICE, say
from test_phase2_always_on import MONDAY_8AM, Phase2World, cipher, cron_spec, follow_spec

from agent_harness.adapters.outbound._common import AdapterUnavailableError
from agent_harness.adapters.outbound.aaa_client import AAAClientAdapter
from agent_harness.adapters.outbound.memory_structured import PgStructuredMemoryBackend
from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.adapters.outbound.phase2_stores import (
    InMemoryTimerStoreAdapter,
    PgEventInboxAdapter,
    PgOutboxAdapter,
    PgTimerStoreAdapter,
)
from agent_harness.adapters.outbound.pydantic_ai_llm import _ThinkSplitter
from agent_harness.adapters.outbound.sandbox_http import _SandboxBridge
from agent_harness.adapters.outbound.token_cipher import AesGcmTokenCipher
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import (
    AuthenticationError,
    NotFoundError,
    SessionNotFoundError,
    ValidationError,
)
from agent_harness.domain.execution import SandboxRequest
from agent_harness.domain.runtime import (
    EncryptedTokenBlob,
    InboxEvent,
    MemoryType,
    OutboxNotification,
    TimerKind,
    TimerSpec,
    TimerStatus,
)
from agent_harness.domain.session import NodeType
from agent_harness.tools.always_on import TimerPlugin

# ===================================================================== Fake asyncpg pool helper


class _FakeFkViolation(Exception):
    sqlstate = "23503"

    def __init__(self, constraint_name: str = "agent_event_inbox_session_id_fkey") -> None:
        super().__init__(f"FK violation: {constraint_name}")
        self.constraint_name = constraint_name


class _FakeConn:
    def __init__(
        self,
        *,
        fetchval_side_effect: list[Any] | None = None,
        fetchrow_side_effect: list[Any] | None = None,
        fetch_side_effect: list[Any] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self._fetchvals = list(fetchval_side_effect or [])
        self._fetchrows = list(fetchrow_side_effect or [])
        self._fetches = list(fetch_side_effect or [])

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", sql, args))
        return "OK"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append(("fetchval", sql, args))
        val = self._fetchvals.pop(0) if self._fetchvals else None
        if isinstance(val, BaseException):
            raise val
        return val

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append(("fetchrow", sql, args))
        val = self._fetchrows.pop(0) if self._fetchrows else None
        if isinstance(val, BaseException):
            raise val
        return val

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.calls.append(("fetch", sql, args))
        val = self._fetches.pop(0) if self._fetches else []
        if isinstance(val, BaseException):
            raise val
        return val


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def _timer_row(
    *,
    timer_id: str,
    user_id: str = "alice",
    kind: str = "cron",
    status: str = "active",
    next_run_at: datetime = MONDAY_8AM,
    last_run_at: datetime | None = None,
    cron_expr: str | None = "0 9 * * 1",
    session_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": timer_id,
        "user_id": user_id,
        "kind": kind,
        "name": "weekly report",
        "prompt": "run report",
        "cron_expr": cron_expr,
        "session_policy": "new_session",
        "session_id": session_id,
        "status": status,
        "next_run_at": next_run_at,
        "last_run_at": last_run_at,
        "token_ciphertext": None,
        "token_nonce": None,
        "token_key_version": None,
        "metadata": {},
        "created_at": MONDAY_8AM,
        "updated_at": MONDAY_8AM,
    }


# =============================================================================== C2-1


async def test_pg_inbox_claim_batch_acquires_advisory_xact_lock_before_busy_check() -> None:
    sid = new_id()
    conn = _FakeConn(fetchval_side_effect=[False], fetch_side_effect=[[]])
    adapter = PgEventInboxAdapter(_FakePool(conn))

    assert await adapter.claim_batch(ALICE, session_id=sid, limit=10) == []

    # Filter out tenant_transaction's set_config calls
    queries = [(op, sql, args) for op, sql, args in conn.calls if "set_config" not in sql]
    assert len(queries) == 3
    assert queries[0][0] == "execute"
    assert "pg_advisory_xact_lock(hashtext($1))" in queries[0][1]
    assert queries[0][2] == (f"{ALICE.user_id}:{sid}",)
    assert "status = 'processing'" in queries[1][1]
    assert "FOR UPDATE SKIP LOCKED" in queries[2][1]


async def test_pg_inbox_claim_batch_advisory_lock_handles_none_session_id() -> None:
    conn = _FakeConn(fetchval_side_effect=[True])
    adapter = PgEventInboxAdapter(_FakePool(conn))

    assert await adapter.claim_batch(ALICE, session_id=None) == []

    lock_calls = [
        args for op, sql, args in conn.calls if op == "execute" and "pg_advisory_xact_lock" in sql
    ]
    assert lock_calls == [(f"{ALICE.user_id}:",)]


# =============================================================================== C2-3 + C2-4


async def test_inmemory_timer_claim_due_is_idempotent_under_concurrent_ticks() -> None:
    store = InMemoryTimerStoreAdapter(claim_lease_seconds=120.0)
    t = await store.create(ALICE, cron_spec(next_run_at=MONDAY_8AM))

    first = await store.claim_due(now=MONDAY_8AM)
    assert [x.id for x in first] == [t.id]
    # Returned timer carries its original scheduled next_run_at for dedup keys
    assert first[0].next_run_at == MONDAY_8AM

    # A second concurrent tick at the same instant sees nothing
    second = await store.claim_due(now=MONDAY_8AM)
    assert second == []

    # Still invisible before the lease expires
    assert await store.claim_due(now=MONDAY_8AM + timedelta(seconds=119)) == []

    # If the worker crashed without advancing, the timer becomes due again once the lease expires
    recovered = await store.claim_due(now=MONDAY_8AM + timedelta(seconds=120))
    assert [x.id for x in recovered] == [t.id]


async def test_pg_timer_claim_due_atomically_bumps_lease_in_single_statement() -> None:
    tid = new_id()
    conn = _FakeConn(fetch_side_effect=[[_timer_row(timer_id=tid, next_run_at=MONDAY_8AM)]])
    store = PgTimerStoreAdapter(_FakePool(conn), claim_lease_seconds=180.0)

    claimed = await store.claim_due(now=MONDAY_8AM, limit=25)
    assert [t.id for t in claimed] == [tid]
    assert claimed[0].next_run_at == MONDAY_8AM

    fetch_calls = [(sql, args) for op, sql, args in conn.calls if op == "fetch"]
    assert len(fetch_calls) == 1
    sql, args = fetch_calls[0]
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "UPDATE agent_timers" in sql
    assert "SET next_run_at = $3" in sql
    assert "due.next_run_at" in sql
    assert args == (MONDAY_8AM, 25, MONDAY_8AM + timedelta(seconds=180))


async def test_inmemory_cancelled_and_paused_timers_are_never_resurrected() -> None:
    store = InMemoryTimerStoreAdapter(cipher=cipher())
    t = await store.create(ALICE, cron_spec(next_run_at=MONDAY_8AM))
    await store.update_status(ALICE, t.id, TimerStatus.CANCELLED)

    # advance_after_fire must NOT resurrect a cancelled timer
    after_adv = await store.advance_after_fire(ALICE, t.id, fired_at=MONDAY_8AM)
    assert after_adv.status is TimerStatus.CANCELLED
    assert after_adv.encrypted_token is None

    # Direct update_status out of terminal CANCELLED is also a no-op
    after_upd = await store.update_status(ALICE, t.id, TimerStatus.ACTIVE)
    assert after_upd.status is TimerStatus.CANCELLED

    # Conditional expected_status mismatch is a no-op (not an error)
    paused = await store.create(ALICE, cron_spec(next_run_at=MONDAY_8AM))
    await store.update_status(ALICE, paused.id, TimerStatus.PAUSED)
    after_paused_adv = await store.advance_after_fire(ALICE, paused.id, fired_at=MONDAY_8AM)
    assert after_paused_adv.status is TimerStatus.PAUSED
    after_reauth = await store.update_status(
        ALICE,
        paused.id,
        TimerStatus.PAUSED_REAUTH_REQUIRED,
        expected_status=TimerStatus.ACTIVE,
    )
    assert after_reauth.status is TimerStatus.PAUSED


async def test_pg_timer_update_status_expected_status_and_cancelled_guard() -> None:
    tid = new_id()
    cancelled_row = _timer_row(timer_id=tid, status="cancelled")
    # UPDATE returns None (status guard didn't match), fallback SELECT returns the cancelled row
    conn = _FakeConn(fetchrow_side_effect=[None, cancelled_row])
    store = PgTimerStoreAdapter(_FakePool(conn))

    res = await store.update_status(
        ALICE,
        tid,
        TimerStatus.ACTIVE,
        expected_status=TimerStatus.ACTIVE,
    )
    assert res.status is TimerStatus.CANCELLED
    update_sql, update_args = next(
        (sql, args)
        for op, sql, args in conn.calls
        if op == "fetchrow" and "UPDATE agent_timers" in sql
    )
    assert "status = $7" in update_sql
    assert "status NOT IN ('cancelled', 'completed')" in update_sql
    assert update_args[-1] == "active"

    # Missing timer still raises NotFoundError
    missing_conn = _FakeConn(fetchrow_side_effect=[None, None])
    missing_store = PgTimerStoreAdapter(_FakePool(missing_conn))
    with pytest.raises(NotFoundError):
        await missing_store.update_status(ALICE, tid, TimerStatus.CANCELLED)


async def test_worker_does_not_resurrect_or_notify_timer_cancelled_mid_run() -> None:
    pw = Phase2World([say("done")])
    origin = await pw.w.store.create_session(ALICE, title="chat")
    t = await pw.timers.create(ALICE, cron_spec(next_run_at=MONDAY_8AM))

    # Simulate user cancelling the timer right as auth verification fails
    async def cancelling_verifier(timer: TimerSpec, token: str) -> AuthContext:
        await pw.timers.update_status(ALICE, timer.id, TimerStatus.CANCELLED)
        raise AuthenticationError("TokenExpired")

    pw.worker._auth_verifier = cancelling_verifier
    await pw.worker.tick(now=MONDAY_8AM)

    stored = await pw.timers.get(ALICE, t.id)
    assert stored.status is TimerStatus.CANCELLED
    assert stored.encrypted_token is None
    # No reauth notice should be appended for a cancelled timer
    assert await pw.path(origin.id) == []


# =============================================================================== C2-5


async def test_pg_structured_memory_add_with_supersession_acquires_advisory_lock() -> None:
    now = datetime.now(UTC)
    new_row = {
        "id": new_id(),
        "user_id": ALICE.user_id,
        "memory_type": "note",
        "category": "pref",
        "content": "prefer bar charts",
        "updated_at": now,
        "topic_key": "pref.chart_style",
        "superseded_by_id": None,
    }
    conn = _FakeConn(fetchrow_side_effect=[new_row, None])
    backend = PgStructuredMemoryBackend(_FakePool(conn))

    entry, prev = await backend.add_with_supersession(
        ALICE,
        memory_type=MemoryType.NOTE,
        category="pref",
        content="prefer bar charts",
        topic_key="pref.chart_style",
    )
    assert entry.topic_key == "pref.chart_style"
    assert prev is None

    queries = [(op, sql, args) for op, sql, args in conn.calls if "set_config" not in sql]
    assert len(queries) == 3
    assert queries[0][0] == "execute"
    assert "pg_advisory_xact_lock(hashtext($1))" in queries[0][1]
    assert queries[0][2] == (f"{ALICE.user_id}:mem:pref.chart_style",)
    assert "INSERT INTO user_memories" in queries[1][1]
    assert "UPDATE user_memories" in queries[2][1]


# =============================================================================== C2-7


class _StubSandbox(_SandboxBridge):
    def __init__(self, store: InMemoryArtifactStoreAdapter, response: dict[str, Any]) -> None:
        super().__init__(store)
        self._response = response

    async def _call(self, endpoint: str, payload: Any) -> dict[str, Any]:
        return self._response


async def test_sandbox_writeback_rejects_uploads_and_validates_all_before_writing() -> None:
    store = InMemoryArtifactStoreAdapter()
    sid, bid = new_id(), new_id()
    orig = await store.put_bytes(
        ALICE, sid, bid, "/uploads/u1/data.csv", b"original,1\n", "text/csv"
    )

    sandbox = _StubSandbox(
        store,
        {
            "exit_code": 0,
            "stdout": "ok",
            "stderr": "",
            "created_files": {
                "uploads/u1/data.csv": base64.b64encode(b"pwned").decode(),
                "/uploads": base64.b64encode(b"pwned").decode(),
                "//uploads/u1/meta.json": base64.b64encode(b"{}").decode(),
                "../escape.txt": base64.b64encode(b"nope").decode(),
                "outputs/clean.txt": base64.b64encode(b"hello").decode(),
            },
        },
    )
    res = await sandbox.execute(
        ALICE,
        SandboxRequest(session_id=sid, branch_id=bid, language="python", code="print('ok')"),
    )

    # Original upload is untouched and only /outputs/clean.txt was persisted
    assert await store.get_bytes(ALICE, orig.artifact_id) == b"original,1\n"
    listed = await store.list_visible(ALICE, sid, [bid])
    assert sorted(a.virtual_path for a in listed) == ["/outputs/clean.txt", "/uploads/u1/data.csv"]
    assert "/uploads/u1/data.csv (read-only)" in res.stderr
    assert "../escape.txt (invalid path)" in res.stderr

    # Invalid base64 on the second output must abort BEFORE persisting the first output
    store2 = InMemoryArtifactStoreAdapter()
    bad_sandbox = _StubSandbox(
        store2,
        {
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "created_files": {
                "outputs/a.txt": base64.b64encode(b"good").decode(),
                "outputs/b.txt": "!!!not-valid-base64!!!",
            },
        },
    )
    with pytest.raises(AdapterUnavailableError):
        await bad_sandbox.execute(
            ALICE,
            SandboxRequest(session_id=sid, branch_id=bid, language="python", code="pass"),
        )
    assert await store2.list_visible(ALICE, sid, [bid]) == []


# =============================================================================== C2-8


async def test_pg_phase2_stores_map_foreign_or_missing_session_to_not_found() -> None:
    foreign_sid = new_id()

    # 1. Ownership check returns False -> SessionNotFoundError (subclass of NotFoundError)
    for coro_fn in (
        lambda pool: PgEventInboxAdapter(pool).enqueue(
            ALICE,
            InboxEvent(
                id=new_id(),
                user_id=ALICE.user_id,
                session_id=foreign_sid,
                source="webhook",
                external_event_id="ev-1",
            ),
        ),
        lambda pool: PgTimerStoreAdapter(pool).create(
            ALICE, follow_spec(ALICE, session_id=foreign_sid)
        ),
        lambda pool: PgOutboxAdapter(pool).enqueue(
            ALICE,
            OutboxNotification(
                id=new_id(),
                user_id=ALICE.user_id,
                session_id=foreign_sid,
                title="hi",
                body="body",
                idempotency_key="k-1",
            ),
        ),
    ):
        conn = _FakeConn(fetchval_side_effect=[False])
        with pytest.raises(SessionNotFoundError):
            await coro_fn(_FakePool(conn))

    # 2. Race where ownership check passed but INSERT hits FK violation -> NotFoundError
    for coro_fn in (
        lambda pool: PgEventInboxAdapter(pool).enqueue(
            ALICE,
            InboxEvent(
                id=new_id(),
                user_id=ALICE.user_id,
                session_id=foreign_sid,
                source="webhook",
                external_event_id="ev-2",
            ),
        ),
        lambda pool: PgTimerStoreAdapter(pool).create(
            ALICE, follow_spec(ALICE, session_id=foreign_sid)
        ),
        lambda pool: PgOutboxAdapter(pool).enqueue(
            ALICE,
            OutboxNotification(
                id=new_id(),
                user_id=ALICE.user_id,
                session_id=foreign_sid,
                title="hi",
                body="body",
                idempotency_key="k-2",
            ),
        ),
    ):
        conn = _FakeConn(fetchval_side_effect=[True], fetchrow_side_effect=[_FakeFkViolation()])
        with pytest.raises(NotFoundError):
            await coro_fn(_FakePool(conn))


# =============================================================================== C2-23


def test_think_splitter_handles_unicode_case_expansion_without_leaking_reasoning() -> None:
    splitter = _ThinkSplitter()
    v1, r1 = splitter.feed("İİİİ hello <think>secret plan</think> answer")
    v2, r2 = splitter.flush()
    assert v1 + v2 == "İİİİ hello  answer"
    assert r1 + r2 == "secret plan"

    # Streaming chunks split across tag boundary after 'İ' characters and mixed case
    splitter2 = _ThinkSplitter()
    vis_parts: list[str] = []
    rea_parts: list[str] = []
    for chunk in ("İİİ prefix <THI", "NKING>hidden İ reasoning</thin", "king> suffix"):
        v, r = splitter2.feed(chunk)
        vis_parts.append(v)
        rea_parts.append(r)
    v, r = splitter2.flush()
    vis_parts.append(v)
    rea_parts.append(r)
    assert "".join(vis_parts) == "İİİ prefix  suffix"
    assert "".join(rea_parts) == "hidden İ reasoning"


# =============================================================================== C2-26


async def test_aaa_single_flight_cancellation_does_not_cancel_other_waiters() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"user_id": ALICE.user_id, "skills": ["s1"]}

    class _SlowHttpClient:
        async def get(self, path: str, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return _FakeResponse()

    client = AAAClientAdapter(_SlowHttpClient())
    leader = asyncio.create_task(client.resolve_capabilities(ALICE))
    await started.wait()
    waiter = asyncio.create_task(client.resolve_capabilities(ALICE))
    await asyncio.sleep(0)  # let waiter attach to the inflight task

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    release.set()
    caps = await waiter
    assert caps.allows_skill("s1")
    assert client.remote_calls == 1


# =============================================================================== C2-25


def _forged_blob(ciphertext: bytes, nonce: bytes, key_version: str = "v1") -> EncryptedTokenBlob:
    """Bypass __post_init__ to simulate a corrupt/truncated row reaching AesGcmTokenCipher."""
    blob = object.__new__(EncryptedTokenBlob)
    object.__setattr__(blob, "ciphertext", ciphertext)
    object.__setattr__(blob, "nonce", nonce)
    object.__setattr__(blob, "key_version", key_version)
    return blob


async def test_malformed_encrypted_token_raises_auth_error_and_pauses_timer() -> None:
    c = AesGcmTokenCipher.from_secret("test-secret-key")
    bad_nonce = _forged_blob(ciphertext=b"not-valid-ct", nonce=b"short")
    with pytest.raises(AuthenticationError):
        c.decrypt(bad_nonce, aad="alice:t1")

    empty_nonce = _forged_blob(ciphertext=b"not-valid-ct", nonce=b"")
    with pytest.raises(AuthenticationError):
        c.decrypt(empty_nonce, aad="alice:t1")

    # End-to-end: AlwaysOnWorker pauses the timer as PAUSED_REAUTH_REQUIRED instead of retrying
    pw = Phase2World([])
    origin = await pw.w.store.create_session(ALICE, title="chat")
    t = await pw.timers.create(ALICE, follow_spec(session_id=origin.id))
    # Corrupt the stored nonce directly
    pw.timers._timers[t.id] = replace(
        pw.timers._timers[t.id],
        encrypted_token=_forged_blob(ciphertext=b"corrupt", nonce=b"bad"),
    )
    summary = await pw.worker.tick(now=MONDAY_8AM)
    assert summary.reauth_paused == 1 and summary.errors == 0
    assert (await pw.timers.get(ALICE, t.id)).status is TimerStatus.PAUSED_REAUTH_REQUIRED
    assert any(n.node_type is NodeType.ASSISTANT for n in await pw.path(origin.id))


# =============================================================================== C2-28


def _timer_tool_ctx() -> Any:
    return SimpleNamespace(
        auth=ALICE,
        session_id=new_id(),
        branch_id=new_id(),
        turn_id=new_id(),
    )


@pytest.mark.parametrize("bad_delay", [float("nan"), float("inf"), float("-inf"), 1e300, True])
async def test_timer_plugin_rejects_nan_inf_overflow_and_bool_delay(bad_delay: Any) -> None:
    plugin = TimerPlugin(InMemoryTimerStoreAdapter())
    with pytest.raises(ValidationError):
        await plugin.schedule_followup(
            _timer_tool_ctx(),
            {"name": "bad", "prompt": "check", "delay_seconds": bad_delay},
        )


async def test_timer_plugin_cron_checks_multiple_consecutive_gaps() -> None:
    plugin = TimerPlugin(InMemoryTimerStoreAdapter(), min_cron_interval_seconds=300)
    # First gap is 10 minutes (0 -> 10), but subsequent gaps are 1 minute (10 -> 11 -> 12)
    with pytest.raises(ValidationError, match="at least 300 seconds"):
        await plugin.schedule_cron(
            _timer_tool_ctx(),
            {"name": "burst", "prompt": "spam", "cron_expr": "0,10,11,12 * * * *"},
        )

    # Every 5 minutes is valid across all sampled firings
    out = await plugin.schedule_cron(
        _timer_tool_ctx(),
        {"name": "ok", "prompt": "check", "cron_expr": "*/5 * * * *"},
    )
    assert out.metadata["kind"] == TimerKind.CRON.value
