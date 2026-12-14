"""Phase 2 Always-On HTTP endpoints mounted on Main Agent Service (spec §21.2, §21.5).

All endpoints authenticate via the harness's ``SSOAuthMiddleware`` / ``TokenVerifier``
and propagate an immutable ``AuthContext`` — ``user_id`` is never accepted from request bodies.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from agent_harness.adapters.outbound.phase2_stores import compute_next_cron_run
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import AuthenticationError, NotFoundError, ValidationError
from agent_harness.domain.runtime import (
    InboxEvent,
    RunMode,
    SessionPolicy,
    TimerKind,
    TimerSpec,
    TimerStatus,
)
from agent_harness.tools.always_on import (
    CRON_GAP_SAMPLE_FIRINGS,
    DEFAULT_MAX_ACTIVE_TIMERS,
    DEFAULT_MIN_CRON_INTERVAL_SECONDS,
)

__all__ = ["build_phase2_router"]

MAX_FOLLOWUP_DELAY_SECONDS = 365 * 86_400


def _validate_cron_gaps(cron_expr: str, first_run: datetime) -> None:
    """Every gap across the first ``CRON_GAP_SAMPLE_FIRINGS`` runs must be >= 300s."""
    prev = first_run
    for _ in range(CRON_GAP_SAMPLE_FIRINGS - 1):
        nxt = compute_next_cron_run(cron_expr, base=prev)
        if (nxt - prev).total_seconds() < DEFAULT_MIN_CRON_INTERVAL_SECONDS:
            raise ValidationError(
                f"cron interval must be at least {DEFAULT_MIN_CRON_INTERVAL_SECONDS} seconds "
                f"between every run (runs at {prev.isoformat()} and {nxt.isoformat()})"
            )
        prev = nxt


class CreateTimerRequest(BaseModel):
    kind: str = Field(default="cron", description="cron | follow_up")
    name: str = Field(..., min_length=1, max_length=200)
    prompt: str = Field(..., min_length=1, max_length=4000)
    cron_expr: str | None = Field(default=None, max_length=128)
    delay_seconds: int | None = Field(default=None, ge=0)
    session_policy: str | None = Field(default=None)
    session_id: str | None = Field(default=None)
    fire_immediately: bool = Field(
        default=False, description="Set next_run_at=now for deterministic scheduling/testing"
    )


class EnqueueInboxRequest(BaseModel):
    source: str = Field(default="webhook", min_length=1, max_length=32)
    external_event_id: str = Field(..., min_length=1, max_length=256)
    session_id: str | None = Field(default=None)
    run_mode: str = Field(default="background")
    payload: dict[str, Any] = Field(default_factory=dict)


def _serialize_timer(t: TimerSpec) -> dict[str, Any]:
    return {
        "id": t.id,
        "kind": t.kind.value,
        "name": t.name,
        "prompt": t.prompt,
        "cron_expr": t.cron_expr,
        "session_policy": t.effective_session_policy.value,
        "session_id": t.session_id,
        "status": t.status.value,
        "next_run_at": t.next_run_at.isoformat(),
        "last_run_at": t.last_run_at.isoformat() if t.last_run_at else None,
        "has_encrypted_token": t.encrypted_token is not None,
        "created_at": t.created_at.isoformat(),
    }


def build_phase2_router(service: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["phase2-always-on"])

    async def _auth(request: Request) -> AuthContext:
        auth_header = request.headers.get("authorization", "")
        token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        if not token:
            token = request.headers.get("x-sso-token", "").strip()
        if not token:
            raise HTTPException(status_code=401, detail="missing SSO token")
        try:
            return await service.agent.authenticator.authenticate(f"Bearer {token}")
        except AuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @router.post("/timers", status_code=status.HTTP_201_CREATED)
    async def create_timer(
        body: CreateTimerRequest, auth: AuthContext = Depends(_auth)
    ) -> dict[str, Any]:
        try:
            active = await service.timers.list_timers(auth, active_only=True)
            if len(active) >= DEFAULT_MAX_ACTIVE_TIMERS:
                raise ValidationError(
                    f"active timer quota exceeded ({DEFAULT_MAX_ACTIVE_TIMERS} active timers max)"
                )
            kind = TimerKind(body.kind)
            policy = SessionPolicy(body.session_policy) if body.session_policy else None
            now = utcnow()
            if kind is TimerKind.CRON:
                if not body.cron_expr:
                    raise ValidationError("cron_expr is required for cron timers")
                first_run = compute_next_cron_run(body.cron_expr, base=now)
                _validate_cron_gaps(body.cron_expr, first_run)
                next_run = now - timedelta(seconds=1) if body.fire_immediately else first_run
            else:
                delay = body.delay_seconds if body.delay_seconds is not None else 60
                if (
                    isinstance(delay, bool)
                    or not isinstance(delay, int | float)
                    or delay < 0
                    or delay > MAX_FOLLOWUP_DELAY_SECONDS
                    or not math.isfinite(delay)
                ):
                    raise ValidationError(
                        f"delay_seconds must be finite and between 0 and "
                        f"{MAX_FOLLOWUP_DELAY_SECONDS} seconds"
                    )
                next_run = (
                    now - timedelta(seconds=1)
                    if body.fire_immediately
                    else now + timedelta(seconds=delay)
                )
            spec = TimerSpec(
                id=new_id(),
                user_id=auth.user_id,
                kind=kind,
                name=body.name,
                prompt=body.prompt,
                cron_expr=body.cron_expr,
                session_policy=policy,
                session_id=body.session_id,
                next_run_at=next_run,
            )
            created = await service.timers.create(auth, spec)
            return _serialize_timer(created)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/timers")
    async def list_timers(
        active_only: bool = False, auth: AuthContext = Depends(_auth)
    ) -> dict[str, Any]:
        rows = await service.timers.list_timers(auth, active_only=active_only)
        return {"timers": [_serialize_timer(t) for t in rows]}

    @router.post("/timers/{timer_id}/pause")
    async def pause_timer(timer_id: str, auth: AuthContext = Depends(_auth)) -> dict[str, Any]:
        try:
            updated = await service.timers.update_status(auth, timer_id, TimerStatus.PAUSED)
            return _serialize_timer(updated)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/timers/{timer_id}/resume")
    async def resume_timer(timer_id: str, auth: AuthContext = Depends(_auth)) -> dict[str, Any]:
        try:
            updated = await service.timers.update_status(auth, timer_id, TimerStatus.ACTIVE)
            return _serialize_timer(updated)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/timers/{timer_id}")
    async def delete_timer(timer_id: str, auth: AuthContext = Depends(_auth)) -> dict[str, Any]:
        deleted = await service.timers.delete(auth, timer_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="timer not found")
        return {"deleted": True, "id": timer_id}

    @router.post("/timers/refresh-token")
    async def refresh_timer_tokens(auth: AuthContext = Depends(_auth)) -> dict[str, Any]:
        count = await service.timers.refresh_user_tokens(auth, resume_reauth_paused=True)
        return {"refreshed": count}

    @router.post("/timers/tick")
    async def tick_timers(auth: AuthContext = Depends(_auth)) -> dict[str, Any]:
        summary = await service.always_on_worker.tick(user_id=auth.user_id)
        return {
            "due_timers": summary.due_timers,
            "enqueued_events": summary.enqueued_events,
            "executed_runs": summary.executed_runs,
            "reauth_paused": summary.reauth_paused,
            "errors": summary.errors,
        }

    @router.post("/inbox", status_code=status.HTTP_202_ACCEPTED)
    async def enqueue_inbox(
        body: EnqueueInboxRequest, auth: AuthContext = Depends(_auth)
    ) -> dict[str, Any]:
        try:
            ev = InboxEvent(
                id=new_id(),
                user_id=auth.user_id,
                session_id=body.session_id,
                source=body.source,
                external_event_id=body.external_event_id,
                run_mode=RunMode(body.run_mode),
                payload=body.payload,
            )
            saved, inserted = await service.inbox.enqueue(auth, ev)
            return {
                "event_id": saved.id,
                "status": saved.status.value,
                "deduplicated": not inserted,
            }
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/notifications")
    async def list_notifications(
        unread_only: bool = False, auth: AuthContext = Depends(_auth)
    ) -> dict[str, Any]:
        rows = await service.outbox.list_notifications(auth, unread_only=unread_only)
        return {
            "notifications": [
                {
                    "id": n.id,
                    "session_id": n.session_id,
                    "timer_id": n.timer_id,
                    "title": n.title,
                    "body": n.body,
                    "priority": n.priority,
                    "status": n.status.value,
                    "created_at": n.created_at.isoformat(),
                }
                for n in rows
            ]
        }

    @router.post("/notifications/{notification_id}/read")
    async def mark_notification_read(
        notification_id: str, auth: AuthContext = Depends(_auth)
    ) -> dict[str, Any]:
        updated = await service.outbox.mark_delivered(auth, [notification_id])
        return {"marked": updated}

    return router
