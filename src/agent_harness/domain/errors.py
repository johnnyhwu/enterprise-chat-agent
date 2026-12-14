"""Domain error hierarchy.

Cross-tenant access is deliberately reported as *not found* (never "forbidden")
so that a probing tenant cannot learn whether another user's resource exists.
"""

from __future__ import annotations


class HarnessError(Exception):
    """Base class for every error raised by the harness core."""


class AuthenticationError(HarnessError):
    """The caller's identity is missing or malformed (e.g. empty user_id)."""


class ValidationError(HarnessError, ValueError):
    """A domain invariant was violated by the supplied data."""


class PathTraversalError(ValidationError):
    """A virtual workspace path tried to escape its sandbox root."""


class NotFoundError(HarnessError, LookupError):
    """The resource does not exist *for this tenant*."""


class SessionNotFoundError(NotFoundError):
    pass


class NodeNotFoundError(NotFoundError):
    pass


class CheckpointNotFoundError(NotFoundError):
    pass


class PendingInputNotFoundError(NotFoundError):
    pass


class ArtifactNotFoundError(NotFoundError):
    pass


class SkillNotFoundError(NotFoundError):
    pass


class InvalidStateTransitionError(HarnessError):
    """A state machine (queue item, checkpoint phase, ...) refused a transition."""


class CheckpointPhaseError(InvalidStateTransitionError):
    """Checkpoint phases must advance along the 4-phase cumulative state machine."""


class ConcurrencyConflictError(HarnessError):
    """Optimistic-lock revision mismatch or identifier collision."""


class HookExecutionError(HarnessError):
    """A fail-closed hook raised, or a hook violated the HookBus contract."""

    def __init__(self, hook_name: str, point: str, message: str) -> None:
        super().__init__(f"hook {hook_name!r} at {point!r} failed: {message}")
        self.hook_name = hook_name
        self.point = point


class RateLimitExceededError(HarnessError):
    """A run was refused because a concurrency limit (global or per-user) is saturated.

    ``retry_after_seconds`` is a client hint (mapped to HTTP ``Retry-After``).
    """

    def __init__(
        self, message: str = "concurrency limit exceeded", *, retry_after_seconds: int = 2
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
