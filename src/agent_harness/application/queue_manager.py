"""PendingQueueManager: Antigravity-style pending input queue (spec §5.3).

* ``enqueue`` / ``edit`` / ``delete`` — the UI may change or cancel an item while
  it is still ``queued``; the store's state machine refuses anything else.
* ``next_iter`` (default) — consumed atomically at the next iteration boundary
  (after the current tool batch, before the next LLM call) via
  ``take_for_iteration``.
* ``force_steer`` — persisted, then broadcast on ``RealtimeBusPort`` as a
  ``FORCE_STEER`` control signal so whichever pod runs the turn cancels its
  in-flight step immediately and injects the message.
* ``after_turn`` — consumed by ``take_after_turn`` once the current turn
  finishes, chaining a new turn.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.events import ControlSignal, ControlSignalType
from agent_harness.domain.pending_queue import InjectionMode, PendingInput, PendingStatus
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import PendingQueuePort

ITERATION_MODES = (InjectionMode.NEXT_ITER, InjectionMode.FORCE_STEER)


class PendingQueueManager:
    def __init__(self, queue: PendingQueuePort, bus: RealtimeBusPort) -> None:
        self._queue = queue
        self._bus = bus

    # ------------------------------------------------------------------ UI side
    async def enqueue(
        self,
        auth: AuthContext,
        session_id: str,
        content: str,
        *,
        injection_mode: InjectionMode = InjectionMode.NEXT_ITER,
        attachment_ids: Sequence[str] = (),
    ) -> PendingInput:
        item = await self._queue.enqueue(
            auth, session_id, content, injection_mode=injection_mode, attachment_ids=attachment_ids
        )
        if item.injection_mode is InjectionMode.FORCE_STEER:
            await self._signal_steer(auth, item)
        return item

    async def edit(
        self,
        auth: AuthContext,
        session_id: str,
        pending_id: str,
        *,
        content: str | None = None,
        injection_mode: InjectionMode | None = None,
    ) -> PendingInput:
        before = await self._queue.get_pending(auth, session_id, pending_id)
        item = await self._queue.update_pending(
            auth, session_id, pending_id, content=content, injection_mode=injection_mode
        )
        if (
            item.injection_mode is InjectionMode.FORCE_STEER
            and before.injection_mode is not InjectionMode.FORCE_STEER
        ):
            await self._signal_steer(auth, item)
        return item

    async def delete(self, auth: AuthContext, session_id: str, pending_id: str) -> PendingInput:
        return await self._queue.cancel_pending(auth, session_id, pending_id)

    async def force_steer(
        self, auth: AuthContext, session_id: str, pending_id: str
    ) -> PendingInput:
        return await self.edit(
            auth, session_id, pending_id, injection_mode=InjectionMode.FORCE_STEER
        )

    async def cancel_turn(
        self, auth: AuthContext, session_id: str, turn_id: str | None = None
    ) -> None:
        await self._bus.publish_control(
            auth, ControlSignal(ControlSignalType.CANCEL, session_id=session_id, turn_id=turn_id)
        )

    async def list_queued(self, auth: AuthContext, session_id: str) -> list[PendingInput]:
        return await self._queue.list_pending(auth, session_id, status=PendingStatus.QUEUED)

    # ------------------------------------------------------------------ harness side
    async def take_for_iteration(
        self, auth: AuthContext, session_id: str, turn_id: str
    ) -> list[PendingInput]:
        """Atomically consume next_iter + force_steer items (FIFO) at a boundary."""
        return await self._queue.consume_pending(
            auth, session_id, turn_id=turn_id, modes=ITERATION_MODES
        )

    async def take_after_turn(
        self, auth: AuthContext, session_id: str, turn_id: str
    ) -> list[PendingInput]:
        return await self._queue.consume_pending(
            auth, session_id, turn_id=turn_id, modes=(InjectionMode.AFTER_TURN,)
        )

    async def has_iteration_input(self, auth: AuthContext, session_id: str) -> bool:
        return any(
            p.injection_mode in ITERATION_MODES for p in await self.list_queued(auth, session_id)
        )

    def control_signals(self, auth: AuthContext, session_id: str) -> AsyncIterator[ControlSignal]:
        return self._bus.subscribe_control(auth, session_id)

    async def _signal_steer(self, auth: AuthContext, item: PendingInput) -> None:
        await self._bus.publish_control(
            auth,
            ControlSignal(
                ControlSignalType.FORCE_STEER,
                session_id=item.session_id,
                pending_input_id=item.id,
            ),
        )
