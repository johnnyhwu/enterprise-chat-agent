"""6-layer lifecycle Hook taxonomy and the isolating ``HookBus`` (spec §4.1).

Hook points and how they map onto the spec's six lifecycle layers:

=============  =====================================================================
HookPoint      Spec layer / typical hooks
=============  =====================================================================
PRE_RUN        L1 Input + L2 session start: InputGuardrailHook, attachment wait,
               AAAPermissionHook (inject allowed agents / skills / MCP tools).
PRE_TURN       L2 context build + L3 model call + L5 before_turn: memory snapshot,
               EventStreamBuffer wiring, OTel LLM span start.
PRE_TOOL       L4 before_tool_call: re-authorisation, HITL confirmation,
               argument rewriting.
AFTER_TOOL     L4 after_tool_call / on_tool_error: EvidenceCollector.
POST_TURN      L5 after_turn / finalize_response: SourceReferencePlugin.
ON_ERROR       L6 on_cancel / on_error / on_finally: partial checkpoint, release
               per-user concurrency slot, flush spans, async memory consolidation.
=============  =====================================================================

Dispatch semantics
------------------
* Hooks for a point run sequentially, **highest ``priority`` first**; ties keep
  registration order (stable, deterministic).
* Each hook returns a ``HookResult``:
    - ``allow()``         – continue unchanged (returning ``None`` is equivalent);
    - ``modify(...)``     – shallow-merge a patch into the payload seen by later hooks;
    - ``short_circuit()`` – stop the chain; the caller must honour the decision.
* Isolation: a hook that raises, times out or violates the contract is
    - ``FAIL_OPEN``   → recorded in ``HookOutcome.failures`` and skipped;
    - ``FAIL_CLOSED`` → aborts dispatch with ``HookExecutionError``.
  ``asyncio.CancelledError`` is never swallowed.
* Identity is immutable: ``AuthContext`` is passed read-only and a patch may never
  touch the protected keys ``user_id`` / ``auth`` (defence line 1).
* Copy isolation: every hook receives a deep copy of the payload's mutable
  containers (dicts / lists / sets), so mutating a nested object in place can leak
  neither into the caller's data nor into later hooks; only ``modify()`` changes state.
* Abandoned-worker circuit breaker: a ``FAIL_OPEN`` hook that times out
  ``breaker_threshold`` times in a row is suppressed for ``breaker_cooldown_seconds``
  (default 60 s), so a hanging plugin cannot pile up abandoned tasks or add its
  timeout to every call. After the cooldown one trial call is allowed (half-open):
  success closes the breaker, another timeout re-opens it. ``FAIL_CLOSED`` hooks are
  never suppressed: skipping a security hook would silently fail open.
* Per-turn plugin opt-out (spec §18): hooks registered with an ``owner`` (the
  ``PluginLoader`` passes the plugin id) are skipped when that owner is in
  ``dispatch(skip_owners=...)``. ``FAIL_CLOSED`` hooks and every ``ON_ERROR`` hook
  (cleanup / slot release) are never skipped this way.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import HookExecutionError, ValidationError

logger = logging.getLogger(__name__)

PROTECTED_PAYLOAD_KEYS: frozenset[str] = frozenset({"user_id", "auth"})
DEFAULT_PRIORITY = 100
DEFAULT_BREAKER_THRESHOLD = 2
DEFAULT_BREAKER_COOLDOWN_SECONDS = 60.0
CIRCUIT_OPEN_ERROR = "CircuitOpen"
_MAX_COPY_DEPTH = 32


def isolate_payload(value: Any, _depth: int = 0) -> Any:
    """Deep-copy mutable containers; leave other objects (frozen dataclasses,
    ``AuthContext``, callables, locks …) shared, since they may not be copyable."""
    if _depth > _MAX_COPY_DEPTH:
        return value
    if isinstance(value, Mapping):
        return {k: isolate_payload(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [isolate_payload(v, _depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(isolate_payload(v, _depth + 1) for v in value)
    if isinstance(value, set | frozenset):
        return type(value)(isolate_payload(v, _depth + 1) for v in value)
    if isinstance(value, bytearray):
        return bytearray(value)
    return value


class HookPoint(StrEnum):
    PRE_RUN = "pre_run"
    PRE_TURN = "pre_turn"
    PRE_TOOL = "pre_tool"
    AFTER_TOOL = "after_tool"
    POST_TURN = "post_turn"
    ON_ERROR = "on_error"


class FailurePolicy(StrEnum):
    FAIL_OPEN = "fail_open"
    FAIL_CLOSED = "fail_closed"


class HookAction(StrEnum):
    ALLOW = "allow"
    MODIFY = "modify"
    SHORT_CIRCUIT = "short_circuit"


@dataclass(frozen=True, slots=True)
class HookResult:
    action: HookAction = HookAction.ALLOW
    patch: Mapping[str, Any] = field(default_factory=dict)
    reason: str = ""
    value: Any = None
    #: Optional sanitized summary to project into subsequent LLM context on short-circuit.
    context_summary: str | None = None
    #: Optional redacted/masked copy of the blocked input to store instead of raw text.
    redacted_input: str | None = None

    @classmethod
    def allow(cls) -> HookResult:
        return cls(HookAction.ALLOW)

    @classmethod
    def modify(cls, patch: Mapping[str, Any] | None = None, /, **changes: Any) -> HookResult:
        merged = {**(patch or {}), **changes}
        if not merged:
            raise ValidationError("modify() requires at least one change")
        return cls(HookAction.MODIFY, patch=merged)

    @classmethod
    def short_circuit(
        cls,
        reason: str,
        value: Any = None,
        *,
        context_summary: str | None = None,
        redacted_input: str | None = None,
    ) -> HookResult:
        return cls(
            HookAction.SHORT_CIRCUIT,
            reason=reason,
            value=value,
            context_summary=context_summary,
            redacted_input=redacted_input,
        )


@dataclass(frozen=True, slots=True)
class HookContext:
    point: HookPoint
    auth: AuthContext
    payload: Mapping[str, Any]
    session_id: str | None = None
    turn_id: str | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.payload.get(key, default)


class Hook(ABC):
    """Base class; subclass one of the six layer-specific hook types below."""

    point: ClassVar[HookPoint]
    name: str = ""
    priority: int = DEFAULT_PRIORITY
    failure_policy: FailurePolicy = FailurePolicy.FAIL_OPEN
    timeout_seconds: float | None = None

    @abstractmethod
    async def handle(self, ctx: HookContext) -> HookResult | None: ...

    @property
    def hook_name(self) -> str:
        return self.name or type(self).__name__


class PreRunHook(Hook):
    point = HookPoint.PRE_RUN


class PreTurnHook(Hook):
    point = HookPoint.PRE_TURN


class PreToolHook(Hook):
    point = HookPoint.PRE_TOOL


class AfterToolHook(Hook):
    point = HookPoint.AFTER_TOOL


class PostTurnHook(Hook):
    point = HookPoint.POST_TURN


class OnErrorHook(Hook):
    point = HookPoint.ON_ERROR


@dataclass(frozen=True, slots=True)
class HookFailure:
    hook_name: str
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class HookOutcome:
    point: HookPoint
    payload: Mapping[str, Any]
    short_circuited: bool = False
    short_circuit_by: str | None = None
    reason: str = ""
    value: Any = None
    context_summary: str | None = None
    redacted_input: str | None = None
    modified_by: tuple[str, ...] = ()
    executed: tuple[str, ...] = ()
    failures: tuple[HookFailure, ...] = ()

    @property
    def allowed(self) -> bool:
        return not self.short_circuited


class _ContractViolation(Exception):
    pass


@dataclass(order=True, slots=True)
class _Registration:
    sort_key: tuple[int, int]
    hook: Hook = field(compare=False)
    owner: str | None = field(default=None, compare=False)


@dataclass(slots=True)
class _BreakerState:
    consecutive_timeouts: int = 0
    open_until: float | None = None
    #: half-open: exactly one caller probes the hook after the cooldown; others stay out
    probe_in_flight: bool = False


class HookBus:
    def __init__(
        self,
        *,
        breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD,
        breaker_cooldown_seconds: float = DEFAULT_BREAKER_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if breaker_threshold < 1:
            raise ValidationError("breaker_threshold must be >= 1")
        if breaker_cooldown_seconds < 0:
            raise ValidationError("breaker_cooldown_seconds must be >= 0")
        self._registrations: dict[HookPoint, list[_Registration]] = {p: [] for p in HookPoint}
        self._names: set[str] = set()
        self._seq = itertools.count()
        self._breaker_threshold = breaker_threshold
        self._breaker_cooldown = breaker_cooldown_seconds
        self._clock = clock
        self._breakers: dict[str, _BreakerState] = {}

    # -- circuit breaker
    def is_suppressed(self, name: str) -> bool:
        state = self._breakers.get(name)
        return (
            state is not None
            and state.open_until is not None
            and (state.probe_in_flight or self._clock() < state.open_until)
        )

    def _admit(self, name: str) -> _BreakerState | bool:
        """``False``: circuit open, skip. ``True``: closed, run. A ``_BreakerState``: this
        caller won the half-open probe (``probe_in_flight`` set; the caller clears it)."""
        state = self._breakers.get(name)
        if state is None or state.open_until is None:
            return True
        if state.probe_in_flight or self._clock() < state.open_until:
            return False
        state.probe_in_flight = True
        return state

    def reset_breaker(self, name: str) -> None:
        self._breakers.pop(name, None)

    def _record_timeout(self, name: str) -> None:
        state = self._breakers.setdefault(name, _BreakerState())
        state.consecutive_timeouts += 1
        if state.consecutive_timeouts >= self._breaker_threshold:
            state.open_until = self._clock() + self._breaker_cooldown
            logger.error(
                "hook %s timed out %d times in a row; suppressed for %.0fs",
                name,
                state.consecutive_timeouts,
                self._breaker_cooldown,
            )

    def _record_success(self, name: str) -> None:
        self._breakers.pop(name, None)

    # -- registration
    def register(self, hook: Hook, *, owner: str | None = None) -> None:
        if not isinstance(hook, Hook):
            raise ValidationError(f"{hook!r} is not a Hook")
        point = getattr(type(hook), "point", None)
        if not isinstance(point, HookPoint):
            raise ValidationError(f"{hook.hook_name} does not declare a HookPoint")
        if isinstance(hook.priority, bool) or not isinstance(hook.priority, int):
            raise ValidationError("hook priority must be an int")
        if hook.hook_name in self._names:
            raise ValidationError(f"duplicate hook name {hook.hook_name!r}")
        self._names.add(hook.hook_name)
        bucket = self._registrations[point]
        bucket.append(_Registration((-hook.priority, next(self._seq)), hook, owner))
        bucket.sort()

    def register_many(self, hooks: list[Hook] | tuple[Hook, ...]) -> None:
        for hook in hooks:
            self.register(hook)

    def unregister(self, name: str) -> bool:
        for point, bucket in self._registrations.items():
            for reg in bucket:
                if reg.hook.hook_name == name:
                    bucket.remove(reg)
                    self._names.discard(name)
                    self._registrations[point] = bucket
                    self._breakers.pop(name, None)
                    return True
        return False

    def hooks_for(self, point: HookPoint) -> list[Hook]:
        return [reg.hook for reg in self._registrations[point]]

    def owner_of(self, name: str) -> str | None:
        for bucket in self._registrations.values():
            for reg in bucket:
                if reg.hook.hook_name == name:
                    return reg.owner
        return None

    def _active(self, point: HookPoint, skip_owners: frozenset[str]) -> list[Hook]:
        if not skip_owners or point is HookPoint.ON_ERROR:
            return self.hooks_for(point)
        return [
            reg.hook
            for reg in self._registrations[point]
            if reg.owner is None
            or reg.owner not in skip_owners
            or reg.hook.failure_policy is FailurePolicy.FAIL_CLOSED
        ]

    # -- dispatch
    async def dispatch(
        self,
        point: HookPoint,
        auth: AuthContext,
        *,
        payload: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
        skip_owners: frozenset[str] = frozenset(),
    ) -> HookOutcome:
        if not isinstance(auth, AuthContext):
            raise ValidationError("dispatch requires a verified AuthContext")
        point = HookPoint(point)
        current: dict[str, Any] = isolate_payload(dict(payload or {}))
        modified_by: list[str] = []
        executed: list[str] = []
        failures: list[HookFailure] = []

        for hook in self._active(point, frozenset(skip_owners)):
            name = hook.hook_name
            fail_open = hook.failure_policy is not FailurePolicy.FAIL_CLOSED
            admitted = self._admit(name) if fail_open else True
            if admitted is False:
                failures.append(
                    HookFailure(name, CIRCUIT_OPEN_ERROR, "suppressed after repeated timeouts")
                )
                continue
            probe = admitted if isinstance(admitted, _BreakerState) else None
            ctx = HookContext(
                point=point,
                auth=auth,
                payload=MappingProxyType(isolate_payload(current)),
                session_id=session_id,
                turn_id=turn_id,
            )
            try:
                result = await self._invoke(hook, ctx)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, TimeoutError) and fail_open:
                    self._record_timeout(name)  # a failed probe re-opens the circuit
                failure = HookFailure(name, type(exc).__name__, str(exc))
                if hook.failure_policy is FailurePolicy.FAIL_CLOSED:
                    logger.error("fail-closed hook %s failed at %s: %s", name, point, exc)
                    raise HookExecutionError(
                        name, point.value, str(exc) or type(exc).__name__
                    ) from exc
                logger.warning("fail-open hook %s failed at %s: %r (skipped)", name, point, exc)
                failures.append(failure)
                continue
            finally:
                if probe is not None:
                    probe.probe_in_flight = False

            if fail_open:
                self._record_success(name)
            executed.append(name)
            if result.action is HookAction.MODIFY:
                current.update(isolate_payload(dict(result.patch)))
                modified_by.append(name)
            elif result.action is HookAction.SHORT_CIRCUIT:
                return HookOutcome(
                    point=point,
                    payload=MappingProxyType(current),
                    short_circuited=True,
                    short_circuit_by=name,
                    reason=result.reason,
                    value=result.value,
                    context_summary=result.context_summary,
                    redacted_input=result.redacted_input,
                    modified_by=tuple(modified_by),
                    executed=tuple(executed),
                    failures=tuple(failures),
                )

        return HookOutcome(
            point=point,
            payload=MappingProxyType(current),
            modified_by=tuple(modified_by),
            executed=tuple(executed),
            failures=tuple(failures),
        )

    @staticmethod
    async def _invoke(hook: Hook, ctx: HookContext) -> HookResult:
        if hook.timeout_seconds is not None:
            async with asyncio.timeout(hook.timeout_seconds):
                result = await hook.handle(ctx)
        else:
            result = await hook.handle(ctx)
        if result is None:
            return HookResult.allow()
        if not isinstance(result, HookResult):
            raise _ContractViolation(f"hook returned {type(result).__name__}, expected HookResult")
        if result.action is HookAction.MODIFY:
            forbidden = PROTECTED_PAYLOAD_KEYS.intersection(result.patch)
            if forbidden:
                raise _ContractViolation(f"hooks may not modify protected keys {sorted(forbidden)}")
        return result
