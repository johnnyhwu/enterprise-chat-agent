"""``LangfuseOTelAdapter``: ``TelemetryPort`` emitting OpenTelemetry spans (spec §11).

Langfuse ingests OTLP traces, so the adapter only depends on ``opentelemetry-api``; the
exporter / ``TracerProvider`` is configured by the service at start-up. The W3C
``traceparent`` propagation across BFF -> Main Agent -> LiteLLM/Sandbox/A2A is handled
by the HTTP client/server instrumentation.

Privacy: spans carry ``enduser.id`` / ``langfuse.user.id`` (internal observability) but
never credentials: attribute keys that look like secrets are dropped, values are
coerced to OTel-safe primitives and long strings truncated. When ``opentelemetry`` is
not installed the adapter degrades to a no-op.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from agent_harness.domain.auth import AuthContext

__all__ = ["LangfuseOTelAdapter", "sanitize_attributes"]

_SECRET_MARKERS = ("token", "secret", "password", "authorization", "api_key", "apikey", "cookie")
MAX_ATTRIBUTE_CHARS = 4_096


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SECRET_MARKERS)


def _coerce(value: Any) -> Any:
    if isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return value[:MAX_ATTRIBUTE_CHARS]
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        items = [_coerce(v) for v in value][:128]
        kinds = {type(v) for v in items}
        if len(kinds) <= 1 and not (kinds & {list, tuple}):
            return items
        return [str(v)[:MAX_ATTRIBUTE_CHARS] for v in items]
    if value is None:
        return None
    return str(value)[:MAX_ATTRIBUTE_CHARS]


def sanitize_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        key = str(key)
        if _is_secret_key(key):
            continue
        coerced = _coerce(value)
        if coerced is not None:
            clean[key] = coerced
    return clean


class LangfuseOTelAdapter:
    def __init__(self, tracer: Any = None, *, service_name: str = "agent-harness") -> None:
        self._service = service_name
        self._trace: Any = None
        try:
            from opentelemetry import trace

            self._trace = trace
        except ImportError:  # pragma: no cover - depends on environment
            trace = None
        if tracer is None and trace is not None:
            tracer = trace.get_tracer(service_name)
        self._tracer = tracer

    @asynccontextmanager
    async def span(
        self,
        name: str,
        *,
        auth: AuthContext | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[None]:
        if self._tracer is None:
            yield None
            return
        attrs = sanitize_attributes(attributes)
        attrs["service.name"] = self._service
        if auth is not None:
            attrs["enduser.id"] = auth.user_id
            attrs["langfuse.user.id"] = auth.user_id
            if auth.request_id:
                attrs["request.id"] = auth.request_id
        with self._tracer.start_as_current_span(
            name, attributes=attrs, record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                yield None
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError | GeneratorExit):
                    span.record_exception(exc)
                    if self._trace is not None:
                        from opentelemetry.trace import Status, StatusCode

                        span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                raise

    def record_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None:
        if self._trace is None:
            return
        span = self._trace.get_current_span()
        span.add_event(name, attributes=sanitize_attributes(attributes))

    async def flush(self) -> None:
        if self._trace is None:
            return
        provider = self._trace.get_tracer_provider()
        force_flush = getattr(provider, "force_flush", None)
        if callable(force_flush):
            await asyncio.to_thread(force_flush)
