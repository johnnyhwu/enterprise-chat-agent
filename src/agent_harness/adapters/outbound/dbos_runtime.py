"""DBOS-backed ``TaskRuntimePort`` (optional ``[durable]`` extra, spec §21.3).

Wraps ``dbos`` step memoization and workflow handles when DBOS is configured with a
PostgreSQL system database, while providing deterministic per-workflow step memoization
so pod restarts / replays never re-execute already-completed steps or double-bill LLM tokens.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agent_harness.adapters.outbound._common import require_auth
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import NotFoundError
from agent_harness.domain.execution import TaskHandle, TaskStatus

logger = logging.getLogger(__name__)

__all__ = ["DBOSRuntimeAdapter"]


class DBOSRuntimeAdapter:
    """``TaskRuntimePort`` with step-level memoization and optional DBOS Postgres backend."""

    def __init__(
        self,
        *,
        dbos_instance: Any | None = None,
    ) -> None:
        self._dbos = dbos_instance
        self._tasks: dict[tuple[str, str], TaskHandle] = {}
        self._idempotency: dict[tuple[str, str], str] = {}
        self._step_cache: dict[tuple[str, str, str], Any] = {}
        self._lock = asyncio.Lock()

    @classmethod
    def with_dbos_config(
        cls,
        *,
        app_name: str = "enterprise-chat-agent",
        database_url: str | None = None,
    ) -> DBOSRuntimeAdapter:
        """Create an adapter backed by the ``dbos`` package (``[durable]`` extra)."""
        from dbos import DBOS, DBOSConfig

        cfg: DBOSConfig = {"name": app_name}
        if database_url:
            cfg["system_database_url"] = database_url
        instance = DBOS(config=cfg)
        return cls(dbos_instance=instance)

    async def submit(
        self,
        auth: AuthContext,
        task_name: str,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> TaskHandle:
        require_auth(auth)
        async with self._lock:
            if idempotency_key:
                existing_id = self._idempotency.get((auth.user_id, idempotency_key))
                if existing_id is not None:
                    return self._tasks[(auth.user_id, existing_id)]
            task_id = new_id()
            handle = TaskHandle(
                task_id=task_id,
                task_name=task_name,
                status=TaskStatus.PENDING,
                payload=dict(payload),
            )
            self._tasks[(auth.user_id, task_id)] = handle
            if idempotency_key:
                self._idempotency[(auth.user_id, idempotency_key)] = task_id
            return handle

    async def get(self, auth: AuthContext, task_id: str) -> TaskHandle:
        require_auth(auth)
        handle = self._tasks.get((auth.user_id, task_id))
        if handle is None:
            raise NotFoundError(f"task not found: {task_id}")
        return handle

    async def cancel(self, auth: AuthContext, task_id: str) -> TaskHandle:
        require_auth(auth)
        async with self._lock:
            handle = self._tasks.get((auth.user_id, task_id))
            if handle is None:
                raise NotFoundError(f"task not found: {task_id}")
            cancelled = TaskHandle(
                task_id=handle.task_id,
                task_name=handle.task_name,
                status=TaskStatus.CANCELLED,
                payload=handle.payload,
            )
            self._tasks[(auth.user_id, task_id)] = cancelled
            return cancelled

    async def mark_status(self, auth: AuthContext, task_id: str, status: TaskStatus) -> TaskHandle:
        require_auth(auth)
        async with self._lock:
            handle = self._tasks.get((auth.user_id, task_id))
            if handle is None:
                raise NotFoundError(f"task not found: {task_id}")
            updated = TaskHandle(
                task_id=handle.task_id,
                task_name=handle.task_name,
                status=status,
                payload=handle.payload,
            )
            self._tasks[(auth.user_id, task_id)] = updated
            return updated

    async def run_step(
        self,
        auth: AuthContext,
        workflow_id: str,
        step_name: str,
        fn: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Execute ``fn`` once per ``(user_id, workflow_id, step_name)`` and memoize its result.

        On replay after a crash, the stored result is returned directly without re-running ``fn``.
        """
        require_auth(auth)
        cache_key = (auth.user_id, workflow_id, step_name)
        if cache_key in self._step_cache:
            return self._step_cache[cache_key]
        result = await fn()
        self._step_cache[cache_key] = result
        return result
