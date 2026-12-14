"""Phase 2 Always-On SDK Tool Plugins (100% pluggable, zero Core/adapter coupling, spec §21.1):

1. ``TimerPlugin``: ``schedule_followup``, ``schedule_cron``, ``list_timers``, ``cancel_timer``
   (enforces per-user active timer quota & minimum cron interval).
2. ``NotifyUserPlugin``: ``notify_user`` — writes to ``OutboxPort``; declares
   ``allowed_run_modes=frozenset({RunMode.BACKGROUND})`` so it is automatically invisible
   in interactive UI chat without hardcoding its name anywhere in ``TurnPlanner``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.runtime import (
    OutboxNotification,
    RunMode,
    SessionPolicy,
    TimerKind,
    TimerSpec,
    TimerStatus,
)
from agent_harness.domain.skill import PluginManifest, ToolDefinition, ToolSideEffect
from agent_harness.ports.runtime import OutboxPort, TimerStorePort
from agent_harness.tools.base import BuiltinTool, ToolContext, ToolOutput, req_str, schema

__all__ = [
    "NOTIFY_USER_PLUGIN_ID",
    "TIMER_PLUGIN_ID",
    "NotifyUserPlugin",
    "TimerPlugin",
]

TIMER_PLUGIN_ID = "timer_plugin"
NOTIFY_USER_PLUGIN_ID = "notify_user_plugin"

DEFAULT_MAX_ACTIVE_TIMERS = 20
DEFAULT_MIN_FOLLOWUP_SECONDS = 30
DEFAULT_MIN_CRON_INTERVAL_SECONDS = 300  # 5 minutes
MAX_FOLLOWUP_DELAY_SECONDS = 365 * 86_400  # one year: beyond that timedelta math is pointless
#: consecutive cron firings inspected for the minimum gap; checking only the first gap
#: lets irregular schedules ("0,10,11,12 * * * *") hide a per-minute burst behind it
CRON_GAP_SAMPLE_FIRINGS = 48


class TimerPlugin:
    """Gives the agent self-scheduling capability (Ambient -> Always-On)."""

    plugin_id = TIMER_PLUGIN_ID

    def __init__(
        self,
        timers: TimerStorePort,
        *,
        max_active_timers: int = DEFAULT_MAX_ACTIVE_TIMERS,
        min_followup_seconds: int = DEFAULT_MIN_FOLLOWUP_SECONDS,
        min_cron_interval_seconds: int = DEFAULT_MIN_CRON_INTERVAL_SECONDS,
    ) -> None:
        self._timers = timers
        self._max_active = max_active_timers
        self._min_followup = min_followup_seconds
        self._min_cron_interval = min_cron_interval_seconds
        built = self.tools()
        self.manifest = PluginManifest(
            plugin_id=TIMER_PLUGIN_ID,
            version="0.4.0",
            tools=tuple(t.definition for t in built),
            prompt_fragment=(
                "Use schedule_followup for one-shot reminders (reuses this session) and "
                "schedule_cron for recurring reports (opens a fresh session per run)."
            ),
        )
        self.handlers: dict[str, Any] = {t.definition.name: t.handler for t in built}

    async def _check_quota(self, ctx: ToolContext) -> None:
        active = await self._timers.list_timers(ctx.auth, active_only=True)
        if len(active) >= self._max_active:
            raise ValidationError(
                f"active timer quota exceeded ({self._max_active} active timers max)"
            )

    def _check_cron_gaps(self, cron_expr: str, first_run: datetime) -> None:
        """Every gap between the first ``CRON_GAP_SAMPLE_FIRINGS`` firings must respect
        ``min_cron_interval_seconds`` (not just the first one)."""
        prev = first_run
        for _ in range(CRON_GAP_SAMPLE_FIRINGS - 1):
            nxt = self._timers.next_cron_time(cron_expr, base=prev)
            if (nxt - prev).total_seconds() < self._min_cron_interval:
                raise ValidationError(
                    f"cron interval must be at least {self._min_cron_interval} seconds "
                    f"between every run (runs at {prev.isoformat()} and {nxt.isoformat()})"
                )
            prev = nxt

    async def schedule_followup(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        await self._check_quota(ctx)
        name = req_str(args, "name", max_len=200)
        prompt = req_str(args, "prompt", max_len=4_000)
        delay_seconds = args.get("delay_seconds", 300)
        if (
            isinstance(delay_seconds, bool)
            or not isinstance(delay_seconds, int | float)
            or not math.isfinite(delay_seconds)  # NaN / ±Infinity from JSON
            or delay_seconds < self._min_followup
            or delay_seconds > MAX_FOLLOWUP_DELAY_SECONDS
        ):
            raise ValidationError(
                f"delay_seconds must be a number between {self._min_followup} and "
                f"{MAX_FOLLOWUP_DELAY_SECONDS} seconds"
            )
        policy_raw = args.get("session_policy")
        policy = SessionPolicy(policy_raw) if policy_raw else SessionPolicy.REUSE_SESSION
        fire_at = utcnow() + timedelta(seconds=float(delay_seconds))
        spec = TimerSpec(
            id=new_id(),
            user_id=ctx.auth.user_id,
            kind=TimerKind.FOLLOW_UP,
            name=name,
            prompt=prompt,
            next_run_at=fire_at,
            session_policy=policy,
            session_id=ctx.session_id if policy is SessionPolicy.REUSE_SESSION else None,
        )
        created = await self._timers.create(ctx.auth, spec)
        return ToolOutput(
            content=(
                f"Scheduled follow-up '{created.name}' (id={created.id}) "
                f"for {created.next_run_at.isoformat()} (policy={created.effective_session_policy.value})."
            ),
            metadata={"timer_id": created.id, "kind": "follow_up"},
        )

    async def schedule_cron(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        await self._check_quota(ctx)
        name = req_str(args, "name", max_len=200)
        prompt = req_str(args, "prompt", max_len=4_000)
        cron_expr = req_str(args, "cron_expr", max_len=128)
        first_run = self._timers.next_cron_time(cron_expr)
        self._check_cron_gaps(cron_expr, first_run)
        policy_raw = args.get("session_policy")
        policy = SessionPolicy(policy_raw) if policy_raw else SessionPolicy.NEW_SESSION
        spec = TimerSpec(
            id=new_id(),
            user_id=ctx.auth.user_id,
            kind=TimerKind.CRON,
            name=name,
            prompt=prompt,
            cron_expr=cron_expr,
            next_run_at=first_run,
            session_policy=policy,
            session_id=ctx.session_id if policy is SessionPolicy.REUSE_SESSION else None,
        )
        created = await self._timers.create(ctx.auth, spec)
        return ToolOutput(
            content=(
                f"Scheduled recurring cron '{created.name}' (id={created.id}, cron='{cron_expr}') "
                f"next run at {created.next_run_at.isoformat()} (policy={created.effective_session_policy.value})."
            ),
            metadata={"timer_id": created.id, "kind": "cron"},
        )

    async def list_timers(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        active_only = bool(args.get("active_only", False))
        rows = await self._timers.list_timers(ctx.auth, active_only=active_only)
        if not rows:
            return ToolOutput(content="No timers scheduled.")
        lines = [
            f"- {t.id} | {t.kind.value} | {t.status.value} | {t.name} | next={t.next_run_at.isoformat()}"
            for t in rows
        ]
        return ToolOutput(content="\n".join(lines), metadata={"count": len(rows)})

    async def cancel_timer(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        timer_id = req_str(args, "timer_id", max_len=128)
        updated = await self._timers.update_status(ctx.auth, timer_id, TimerStatus.CANCELLED)
        return ToolOutput(
            content=f"Cancelled timer '{updated.name}' (id={updated.id}).",
            metadata={"timer_id": updated.id},
        )

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "schedule_followup",
                    "Schedule a one-shot follow-up wake-up alarm (default: reuses this session).",
                    schema(
                        {
                            "name": {"type": "string"},
                            "prompt": {"type": "string"},
                            "delay_seconds": {"type": "integer", "minimum": 30},
                            "session_policy": {
                                "type": "string",
                                "enum": ["reuse_session", "new_session"],
                            },
                        },
                        ["name", "prompt"],
                    ),
                    side_effect=ToolSideEffect.IDEMPOTENT_WRITE,
                ),
                self.schedule_followup,
            ),
            BuiltinTool(
                ToolDefinition(
                    "schedule_cron",
                    "Schedule a recurring 5-field cron job (default: creates a fresh session each run).",
                    schema(
                        {
                            "name": {"type": "string"},
                            "prompt": {"type": "string"},
                            "cron_expr": {"type": "string"},
                            "session_policy": {
                                "type": "string",
                                "enum": ["new_session", "reuse_session"],
                            },
                        },
                        ["name", "prompt", "cron_expr"],
                    ),
                    side_effect=ToolSideEffect.IDEMPOTENT_WRITE,
                ),
                self.schedule_cron,
            ),
            BuiltinTool(
                ToolDefinition(
                    "list_timers",
                    "List the current user's scheduled cron jobs and follow-up alarms.",
                    schema({"active_only": {"type": "boolean"}}),
                    side_effect=ToolSideEffect.READ_ONLY,
                ),
                self.list_timers,
            ),
            BuiltinTool(
                ToolDefinition(
                    "cancel_timer",
                    "Cancel an existing timer by id.",
                    schema({"timer_id": {"type": "string"}}, ["timer_id"]),
                    side_effect=ToolSideEffect.IDEMPOTENT_WRITE,
                ),
                self.cancel_timer,
            ),
        ]

    def manifest(self) -> PluginManifest:
        return PluginManifest(
            plugin_id=TIMER_PLUGIN_ID,
            version="0.4.0",
            tools=tuple(t.definition for t in self.tools()),
            prompt_fragment=(
                "Use schedule_followup for one-shot reminders (reuses this session) and "
                "schedule_cron for recurring reports (opens a fresh session per run)."
            ),
        )


class NotifyUserPlugin:
    """Background-mode outbound notification tool (hidden in interactive UI chat via TurnPlan)."""

    plugin_id = NOTIFY_USER_PLUGIN_ID

    def __init__(self, outbox: OutboxPort) -> None:
        self._outbox = outbox
        built = self.tools()
        self.manifest = PluginManifest(
            plugin_id=NOTIFY_USER_PLUGIN_ID,
            version="0.4.0",
            tools=tuple(t.definition for t in built),
            prompt_fragment=(
                "You are running in background mode. If there is nothing actionable to report, "
                "finish silently without calling notify_user. Only call notify_user when the "
                "user genuinely needs to be informed."
            ),
        )
        self.handlers: dict[str, Any] = {t.definition.name: t.handler for t in built}

    async def notify_user(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        title = req_str(args, "title", max_len=256)
        body = req_str(args, "body", max_len=8_000)
        priority = str(args.get("priority", "normal"))
        if priority not in ("low", "normal", "high"):
            raise ValidationError("priority must be low, normal, or high")
        idemp = ctx.idempotency_key or f"{ctx.turn_id}:{ctx.tool_call_id or new_id()}"
        notif = OutboxNotification(
            id=new_id(),
            user_id=ctx.auth.user_id,
            session_id=ctx.session_id,
            title=title,
            body=body,
            priority=priority,
            idempotency_key=idemp,
        )
        saved, inserted = await self._outbox.enqueue(ctx.auth, notif)
        status = "queued" if inserted else "already_queued"
        return ToolOutput(
            content=f"Notification {status} (id={saved.id}): {saved.title}",
            metadata={"notification_id": saved.id, "deduplicated": not inserted},
        )

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "notify_user",
                    "Send a concise notification to the user from a background scheduled run.",
                    schema(
                        {
                            "title": {"type": "string"},
                            "body": {"type": "string"},
                            "priority": {"type": "string", "enum": ["low", "normal", "high"]},
                        },
                        ["title", "body"],
                    ),
                    side_effect=ToolSideEffect.IDEMPOTENT_WRITE,
                    allowed_run_modes=frozenset({RunMode.BACKGROUND.value}),
                ),
                self.notify_user,
            )
        ]
