"""Run concurrency isolation: interactive vs. background admission control (spec §21.5).

A single pod-local :class:`RunConcurrencyGuard` is shared by every run entry point:

* **Interactive** runs (``TurnService``: start / resume / HITL answer) are admitted
  non-blockingly; when the pod or the user is saturated the caller gets
  :class:`RateLimitExceededError` at once (HTTP 429 + ``Retry-After``).
* **Background** runs (``AlwaysOnWorker``) may only use ``max_total_runs -
  reserved_interactive_runs`` slots, so a flood of timers / inbox events can never
  starve interactive users. They wait briefly for a slot, then back off.

Per-user caps keep one tenant from monopolising either pool. Counters only hold
user ids in memory and :meth:`RunConcurrencyGuard.snapshot` exposes aggregates only.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType

from agent_harness.domain.errors import RateLimitExceededError, ValidationError

__all__ = ["ConcurrencyPolicy", "RunConcurrencyGuard", "RunPermit"]

#: default client back-off hint carried by :class:`RateLimitExceededError`
RETRY_AFTER_SECONDS = 2


@dataclass(frozen=True, slots=True)
class ConcurrencyPolicy:
    max_total_runs: int = 64
    reserved_interactive_runs: int = 32
    max_interactive_per_user: int = 5
    max_background_per_user: int = 2
    background_wait_timeout: float = 5.0

    def __post_init__(self) -> None:
        if self.max_total_runs < 1:
            raise ValidationError("max_total_runs must be >= 1")
        if self.reserved_interactive_runs < 0:
            raise ValidationError("reserved_interactive_runs must be >= 0")
        if self.reserved_interactive_runs > self.max_total_runs:
            raise ValidationError("reserved_interactive_runs must not exceed max_total_runs")
        if self.max_interactive_per_user < 1:
            raise ValidationError("max_interactive_per_user must be >= 1")
        if self.max_background_per_user < 1:
            raise ValidationError("max_background_per_user must be >= 1")
        if self.background_wait_timeout < 0:
            raise ValidationError("background_wait_timeout must be >= 0")

    @property
    def max_background_runs(self) -> int:
        return self.max_total_runs - self.reserved_interactive_runs


class RunPermit:
    """One admitted run; :meth:`release` is idempotent (safe in any ``finally``)."""

    __slots__ = ("_release", "_released")

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._release()

    def __enter__(self) -> RunPermit:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    async def __aenter__(self) -> RunPermit:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


class RunConcurrencyGuard:
    """Pod-local admission control shared by interactive and background run paths."""

    def __init__(self, policy: ConcurrencyPolicy | None = None) -> None:
        self._policy = policy or ConcurrencyPolicy()
        self.active_interactive = 0
        self.active_background = 0
        self.per_user_interactive: dict[str, int] = {}
        self.per_user_background: dict[str, int] = {}
        self._cond: asyncio.Condition | None = None
        self._notifiers: set[asyncio.Task[None]] = set()

    @property
    def policy(self) -> ConcurrencyPolicy:
        return self._policy

    @property
    def active_total(self) -> int:
        return self.active_interactive + self.active_background

    # ------------------------------------------------------------------ interactive
    def try_acquire_interactive(self, user_id: str) -> RunPermit:
        """Admit an interactive run now or raise :class:`RateLimitExceededError`."""
        if self.active_total >= self._policy.max_total_runs:
            raise RateLimitExceededError(
                "the agent is at capacity; please retry shortly",
                retry_after_seconds=RETRY_AFTER_SECONDS,
            )
        if self.per_user_interactive.get(user_id, 0) >= self._policy.max_interactive_per_user:
            raise RateLimitExceededError(
                "too many concurrent runs for this user; please retry shortly",
                retry_after_seconds=RETRY_AFTER_SECONDS,
            )
        self.active_interactive += 1
        self.per_user_interactive[user_id] = self.per_user_interactive.get(user_id, 0) + 1
        return RunPermit(lambda: self._release(user_id, background=False))

    # ------------------------------------------------------------------ background
    def _background_available(self, user_id: str) -> bool:
        return (
            self.active_background < self._policy.max_background_runs
            and self.active_total < self._policy.max_total_runs
            and self.per_user_background.get(user_id, 0) < self._policy.max_background_per_user
        )

    def _take_background(self, user_id: str) -> RunPermit:
        self.active_background += 1
        self.per_user_background[user_id] = self.per_user_background.get(user_id, 0) + 1
        return RunPermit(lambda: self._release(user_id, background=True))

    async def acquire_background(
        self,
        user_id: str,
        *,
        timeout: float | None = None,  # noqa: ASYNC109 - bounded wait is the API
    ) -> RunPermit:
        """Admit a background run, waiting up to ``timeout`` seconds for a free slot."""
        if self._background_available(user_id):
            return self._take_background(user_id)
        wait = self._policy.background_wait_timeout if timeout is None else timeout
        if wait > 0:
            cond = self._condition()
            deadline = time.monotonic() + wait
            async with cond:
                while not self._background_available(user_id):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(cond.wait(), remaining)
                    except TimeoutError:
                        break
                if self._background_available(user_id):
                    return self._take_background(user_id)
        raise RateLimitExceededError(
            "background run capacity is saturated", retry_after_seconds=RETRY_AFTER_SECONDS
        )

    # ------------------------------------------------------------------ bookkeeping
    def snapshot(self) -> dict[str, int]:
        """Aggregate counters only (no user ids)."""
        return {
            "active_interactive": self.active_interactive,
            "active_background": self.active_background,
            "active_total": self.active_total,
            "max_total_runs": self._policy.max_total_runs,
            "reserved_interactive_runs": self._policy.reserved_interactive_runs,
            "max_background_runs": self._policy.max_background_runs,
        }

    def _condition(self) -> asyncio.Condition:
        # created lazily so the guard can be constructed outside a running loop
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    def _release(self, user_id: str, *, background: bool) -> None:
        counts = self.per_user_background if background else self.per_user_interactive
        if background:
            self.active_background -= 1
        else:
            self.active_interactive -= 1
        remaining = counts.get(user_id, 0) - 1
        if remaining > 0:
            counts[user_id] = remaining
        else:
            counts.pop(user_id, None)  # keep the maps bounded by *active* users
        if self._cond is None:
            return  # nobody has ever waited
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # released outside an event loop: no waiter can be parked
        task = loop.create_task(self._notify(self._cond))
        self._notifiers.add(task)
        task.add_done_callback(self._notifiers.discard)

    @staticmethod
    async def _notify(cond: asyncio.Condition) -> None:
        async with cond:
            cond.notify_all()
