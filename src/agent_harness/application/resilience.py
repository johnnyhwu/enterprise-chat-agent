"""LLM resilience shields (pure stdlib + ``domain/`` only — no infrastructure imports).

* :class:`ErrorClassifier` — turns provider / proxy / transport exceptions into a
  structured :class:`ClassifiedError` (overflow vs. OOM vs. quota vs. transient) with a
  ``Retry-After`` hint, so callers never retry a quota error or compress-retry an OOM.
* :class:`RunawayStreamWatch` — O(N) detector for verbatim repetition loops in a live
  token stream (bounded 64 KB tail window).
* :class:`LoopGuardrailController` — blocks the 3rd identical failing tool call and
  A→B→A→B multi-call cycles within a turn.
* Wire hygiene: :func:`sanitize_surrogates`, :func:`strip_think`, :func:`redact_secrets`,
  :func:`sanitize_wire_messages`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any

from agent_harness.domain.llm import LLMMessage, MessageRole
from agent_harness.domain.session import ToolCallRecord

__all__ = [
    "MAX_RETRY_AFTER_SECONDS",
    "PROGRESS_RESET_TOOLS",
    "REPETITION_LOOP_INTERRUPTED",
    "ClassifiedError",
    "ErrorClassifier",
    "FailoverReason",
    "LLMStreamIdleTimeout",
    "LoopGuardrailController",
    "RunawayStreamWatch",
    "normalize_tool_call_id",
    "parse_duration",
    "parse_retry_after",
    "redact_secrets",
    "sanitize_surrogates",
    "sanitize_wire_messages",
    "strip_think",
]

MAX_RETRY_AFTER_SECONDS = 900.0  # never sleep longer than 15 minutes on a provider hint


# =============================================================================================
# Error classification
# =============================================================================================


class FailoverReason(StrEnum):
    CONTEXT_OVERFLOW = "context_overflow"
    MEMORY_CEILING = "memory_ceiling"
    QUOTA_EXHAUSTED = "quota_exhausted"
    TRANSIENT = "transient"
    AUTH = "auth"
    BAD_REQUEST = "bad_request"
    UNKNOWN = "unknown"


class LLMStreamIdleTimeout(TimeoutError):
    """No chunk arrived from the provider within ``stream_idle_timeout_seconds``."""


class ClassifiedError(Exception):
    """A provider failure with a structured recovery decision.

    ``retryable``: the same request may simply be retried (after backoff).
    ``should_compress``: the request will only succeed after shrinking the context.
    """

    def __init__(
        self,
        reason: FailoverReason,
        *,
        retryable: bool,
        should_compress: bool = False,
        retry_after_seconds: float | None = None,
        status_code: int | None = None,
        message: str = "",
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message or reason.value)
        self.reason = reason
        self.retryable = retryable
        self.should_compress = should_compress
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code
        self.message = message
        self.cause = cause

    def __repr__(self) -> str:
        return (
            f"ClassifiedError(reason={self.reason.value!r}, retryable={self.retryable}, "
            f"should_compress={self.should_compress}, "
            f"retry_after_seconds={self.retry_after_seconds})"
        )


_TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 529})

# Must be checked BEFORE overflow: these mention "tokens" / "memory" but are not fixable by
# compaction. Compress-retrying an OOM shrinks nothing that matters and spirals forever.
_MEMORY_CEILING = re.compile(
    r"out of memory|\boom\b|failed to allocate|cannot allocate|insufficient (?:gpu |device )?memory"
    r"|kv[ _-]?cache (?:is )?full|free space in the kv[ _-]?cache|llama_decode"
    r"|prefill.{0,40}memory|memory.{0,40}prefill",
    re.I | re.S,
)
# Bedrock reports *rate limiting* as "ThrottlingException: Too many tokens" — not overflow.
_NON_OVERFLOW_THROTTLE = re.compile(
    r"throttlingexception|too many tokens(?:,| per| processed| in the last)|tokens per minute"
    r"|too many requests",
    re.I,
)
_QUOTA = re.compile(
    r"insufficient_quota|exceeded your current quota|quota (?:exceeded|exhausted)|billing"
    r"|out of budget|budget (?:exceeded|exhausted|has been exceeded)|credit balance"
    r"|insufficient (?:credits|balance|funds)|payment required|requires more credits",
    re.I,
)
_OVERFLOW = re.compile(
    r"prompt is too long|context_length_exceeded|context[ _]length|maximum context"
    r"|exceeds? the (?:model'?s? )?context(?: window)?|context window|request_too_large"
    r"|input is too long|too many (?:input )?tokens|reduce the length of the (?:messages|prompt)"
    r"|max(?:imum)?[ _]model[ _]len|input length.{0,40}exceeds",
    re.I | re.S,
)
_TRANSIENT_TEXT = re.compile(
    r"timed? ?out|timeout|econnreset|econnrefused|connection (?:reset|refused|aborted|error)"
    r"|server disconnected|remote ?protocol|peer closed|incomplete chunked|broken pipe"
    r"|temporarily unavailable|overloaded|bad gateway|service unavailable|rate.?limit",
    re.I,
)
_TRANSIENT_TYPES = frozenset(
    {
        "TimeoutError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "ReadError",
        "WriteError",
        "RemoteProtocolError",
        "NetworkError",
        "TransportError",
        "APIConnectionError",
        "APITimeoutError",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "ConnectionRefusedError",
        "BrokenPipeError",
        "LLMStreamIdleTimeout",
        "ServerDisconnectedError",
    }
)


def _status_of(exc: BaseException) -> int | None:
    for obj in (exc, getattr(exc, "response", None)):
        if obj is None:
            continue
        for attr in ("status_code", "status", "http_status"):
            value = getattr(obj, attr, None)
            if isinstance(value, int) and 100 <= value <= 599:
                return value
    return None


def _headers_of(exc: BaseException) -> Mapping[str, Any] | None:
    for obj in (exc, getattr(exc, "response", None)):
        headers = getattr(obj, "headers", None) if obj is not None else None
        if headers is not None and hasattr(headers, "items"):
            return headers
    return None


def _text_of(exc: BaseException) -> str:
    parts = [str(exc)]
    for attr in ("body", "message", "code", "type"):
        value = getattr(exc, attr, None)
        if value is None:
            continue
        if isinstance(value, Mapping | list):
            try:
                parts.append(json.dumps(value, default=str))
            except (TypeError, ValueError):
                parts.append(str(value))
        else:
            parts.append(str(value))
    return " ".join(parts)


def _chain(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in out and len(out) < 8:
        out.append(cur)
        cur = cur.__cause__ or cur.__context__
    return out


class ErrorClassifier:
    """Stateless, pure classifier. Order matters: OOM → throttle → quota → overflow → …"""

    def classify(self, exc: BaseException) -> ClassifiedError:
        if isinstance(exc, ClassifiedError):
            return exc
        chain = _chain(exc)
        status = next((s for s in map(_status_of, chain) if s is not None), None)
        text = " ".join(_text_of(e) for e in chain)
        type_names = {t.__name__ for e in chain for t in type(e).__mro__}
        headers = next((h for h in map(_headers_of, chain) if h is not None), None)
        retry_after = parse_retry_after(headers, text)
        msg = text[:500]

        def make(
            reason: FailoverReason, retryable: bool, compress: bool = False
        ) -> ClassifiedError:
            return ClassifiedError(
                reason,
                retryable=retryable,
                should_compress=compress,
                retry_after_seconds=retry_after if retryable else None,
                status_code=status,
                message=msg,
                cause=exc,
            )

        if _MEMORY_CEILING.search(text):
            return make(FailoverReason.MEMORY_CEILING, retryable=False, compress=False)
        if _NON_OVERFLOW_THROTTLE.search(text) and not _QUOTA.search(text):
            return make(FailoverReason.TRANSIENT, retryable=True)
        if status == 402 or _QUOTA.search(text):
            return make(FailoverReason.QUOTA_EXHAUSTED, retryable=False)
        if status == 413 or _OVERFLOW.search(text):
            return make(FailoverReason.CONTEXT_OVERFLOW, retryable=False, compress=True)
        if status in _TRANSIENT_STATUS:
            return make(FailoverReason.TRANSIENT, retryable=True)
        if status in (401, 403):
            return make(FailoverReason.AUTH, retryable=False)
        if status is not None and 400 <= status < 500:
            return make(FailoverReason.BAD_REQUEST, retryable=False)
        if type_names & _TRANSIENT_TYPES or _TRANSIENT_TEXT.search(text):
            return make(FailoverReason.TRANSIENT, retryable=True)
        return make(FailoverReason.UNKNOWN, retryable=False)


# ----------------------------------------------------------------------------- Retry-After

_DURATION_PART = re.compile(
    r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|h|hours?|m(?!s)|min(?:ute)?s?|s|sec(?:ond)?s?)", re.I
)
_BODY_RETRY = re.compile(
    r"(?:retry[ _-]?after|try again in|retry in|retrydelay|retry_delay|please wait)"
    r"[\"'\s:=]*\"?((?:\d+(?:\.\d+)?\s*(?:ms|milliseconds?|h|hours?|m|mins?|minutes?|s|secs?|seconds?)?\s*)+)",
    re.I,
)


def parse_duration(value: str) -> float | None:
    """``'1m30s'`` → 90, ``'250ms'`` → 0.25, ``'12'`` / ``'12.5'`` → seconds."""
    value = value.strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    total = 0.0
    matched = False
    for num, unit in _DURATION_PART.findall(value):
        matched = True
        n = float(num)
        u = unit.lower()
        if u.startswith("ms") or u.startswith("milli"):
            total += n / 1000
        elif u.startswith("h"):
            total += n * 3600
        elif u == "m" or u.startswith("min"):
            total += n * 60
        else:
            total += n
    return total if matched else None


def parse_retry_after(
    headers: Mapping[str, Any] | None, body: str | None = None, *, now: datetime | None = None
) -> float | None:
    """Seconds to wait, from ``retry-after-ms`` / ``retry-after`` headers or the body.

    Supports numeric seconds, HTTP dates and compound durations; capped at 15 minutes.
    """
    seconds: float | None = None
    if headers:
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
        if (ms := lower.get("retry-after-ms")) is not None:
            try:
                seconds = float(ms) / 1000
            except ValueError:
                seconds = None
        if seconds is None and (ra := lower.get("retry-after")) is not None:
            seconds = parse_duration(ra)
            if seconds is None:
                try:
                    when = parsedate_to_datetime(ra)
                except (TypeError, ValueError, IndexError):
                    when = None
                if when is not None:
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=UTC)
                    seconds = max(0.0, (when - (now or datetime.now(UTC))).total_seconds())
        if seconds is None:
            for key in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
                if (v := lower.get(key)) is not None and (d := parse_duration(v)) is not None:
                    seconds = d
                    break
    if seconds is None and body:
        m = _BODY_RETRY.search(body)
        if m:
            seconds = parse_duration(m.group(1))
    if seconds is None:
        return None
    return min(max(0.0, seconds), MAX_RETRY_AFTER_SECONDS)


# =============================================================================================
# Runaway stream repetition detector
# =============================================================================================

REPETITION_LOOP_INTERRUPTED = (
    "\n\n[Output interrupted: the model started repeating itself verbatim. "
    "The repeated text was discarded.]"
)


class RunawayStreamWatch:
    """Detects a model stuck emitting the same >=``min_unit`` chars over and over.

    Keeps only a bounded tail (default 64 KB); each check is O(window) and runs at most
    every ``check_every`` new chars, so total cost is O(N). A loop is reported when a
    verbatim-periodic suffix covers >= ``min_coverage`` of the window with >= 3 repeats.
    A distinct-line-ratio guard keeps markdown tables / SQL / CSV (structurally repetitive,
    but not verbatim-periodic over long spans) from triggering.
    """

    def __init__(
        self,
        *,
        window_chars: int = 64 * 1024,
        min_unit: int = 60,
        min_coverage: float = 0.5,
        min_repeats: int = 3,
        check_every: int = 256,
        min_chars: int = 360,
    ) -> None:
        self._window = window_chars
        self._min_unit = min_unit
        self._coverage = min_coverage
        self._repeats = min_repeats
        self._every = check_every
        self._min_chars = min_chars
        self._tail = ""
        self._since_check = 0
        self.triggered = False
        self.loop_start: int | None = None  # offset into the *total* text where the loop began
        self.keep_chars: int | None = None  # text length to keep: everything + one loop unit
        self._total = 0

    def feed(self, chunk: str) -> bool:
        """Add streamed text; returns True once a runaway loop is detected."""
        if self.triggered:
            return True
        if not chunk:
            return False
        self._tail += chunk
        self._total += len(chunk)
        if len(self._tail) > self._window:
            self._tail = self._tail[-self._window :]
        self._since_check += len(chunk)
        if self._since_check < self._every or len(self._tail) < self._min_chars:
            return False
        self._since_check = 0
        covered, period = self._periodic_suffix(self._tail)
        if covered:
            self.triggered = True
            self.loop_start = self._total - covered
            self.keep_chars = self.loop_start + period
        return self.triggered

    def _periodic_suffix(self, t: str) -> tuple[int, int]:
        n = len(t)
        probe = t[n - self._min_unit :]
        prev = t.rfind(probe, 0, n - 1)
        if prev < 0:
            return 0, 0
        period = (n - self._min_unit) - prev
        if period <= 0:
            return 0, 0
        j = n - 1
        while j - period >= 0 and t[j] == t[j - period]:
            j -= 1
        covered = (n - 1 - j) + period  # periodic run plus its first unit
        covered = min(covered, n)
        if covered < max(self._min_unit * 2, period * self._repeats):
            return 0, 0
        if covered < self._coverage * n:
            return 0, 0
        lines = [ln.strip() for ln in t[n - covered :].splitlines() if ln.strip()]
        if len(lines) >= 4 and len(set(lines)) / len(lines) > 0.5:
            return 0, 0  # many distinct lines: structured content, not a loop
        return covered, period


# =============================================================================================
# Tool-call loop guardrail
# =============================================================================================

PROGRESS_RESET_TOOLS = frozenset({"write_file", "apply_patch", "exec"})


def _signature(call: ToolCallRecord) -> str:
    try:
        args = json.dumps(dict(call.arguments), sort_keys=True, default=str)
    except (TypeError, ValueError):
        args = repr(call.arguments)
    return f"{call.tool_name}\x00{args}"


@dataclass(slots=True)
class LoopGuardrailController:
    """Per-turn guard against degenerate tool-call loops.

    * identical failing call streak: the ``threshold``-th identical call whose previous
      attempts all failed is blocked;
    * multi-call cycles: a batch sequence repeating with period 2..4 (A→B→A→B) is blocked;
    * a *successful* mutation (``PROGRESS_RESET_TOOLS``) resets failure streaks.
    """

    threshold: int = 3
    min_period: int = 2
    max_period: int = 4
    failure_streaks: dict[str, int] = field(default_factory=dict)
    history: list[tuple[str, ...]] = field(default_factory=list)

    def evaluate(self, calls: Sequence[ToolCallRecord]) -> dict[str, str]:
        """Return ``{tool_call_id: reason}`` for calls that must NOT be executed."""
        blocked: dict[str, str] = {}
        for call in calls:
            fails = self.failure_streaks.get(_signature(call), 0)
            if fails >= self.threshold - 1:
                blocked[call.tool_call_id] = (
                    f"LOOP GUARDRAIL: `{call.tool_name}` was already called {fails} times with "
                    "identical arguments and failed every time. Stop retrying this exact call; "
                    "change the arguments, use a different approach, or explain the blocker "
                    "to the user."
                )
        batch = tuple(sorted(_signature(c) for c in calls))
        period = self._cycle_period([*self.history, batch])
        if period:
            for call in calls:
                blocked.setdefault(
                    call.tool_call_id,
                    f"LOOP GUARDRAIL: the last {period * 2} tool-call rounds repeat the same "
                    f"cycle of {period} steps without progress. Stop retrying this cycle; "
                    "change strategy or report what is blocking you.",
                )
        return blocked

    def record(self, call: ToolCallRecord, *, is_error: bool) -> None:
        sig = _signature(call)
        if is_error:
            self.failure_streaks[sig] = self.failure_streaks.get(sig, 0) + 1
            return
        self.failure_streaks.pop(sig, None)
        if call.tool_name in PROGRESS_RESET_TOOLS:
            self.failure_streaks.clear()

    def record_batch(self, calls: Sequence[ToolCallRecord]) -> None:
        if calls:
            self.history.append(tuple(sorted(_signature(c) for c in calls)))
            del self.history[: -self.max_period * 2]

    def _cycle_period(self, seq: Sequence[tuple[str, ...]]) -> int:
        for p in range(self.min_period, self.max_period + 1):
            if len(seq) < 2 * p:
                continue
            tail = seq[-2 * p :]
            first, second = tail[:p], tail[p:]
            if first == second and len(set(first)) > 1:
                return p
        return 0


# =============================================================================================
# Wire hygiene
# =============================================================================================

_SURROGATES = re.compile("[\ud800-\udfff]")


def sanitize_surrogates(text: str) -> str:
    """Strip lone UTF-16 surrogates (they make JSON encoders / providers reject the request)."""
    if not text or text.isascii():
        return text
    return _SURROGATES.sub("", text)


_THINK_BLOCK = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.I | re.S)
_THINK_OPEN_UNCLOSED = re.compile(r"<think(?:ing)?>.*\Z", re.I | re.S)
_THINK_CLOSE_EDGE = re.compile(r"\A.*?</think(?:ing)?>", re.I | re.S)


def strip_think(text: str) -> str:
    """Remove ``<think>…</think>`` reasoning that leaked into visible content.

    Handles closed blocks, an unclosed trailing ``<think>``, and a leading orphan
    ``</think>`` (opening tag was part of the prompt template). Works on any script
    (no ``\\b`` word boundaries, so CJK text adjacent to tags is preserved).
    """
    if not text or "think" not in text.lower():
        return text
    out = _THINK_BLOCK.sub("", text)
    if re.search(r"</think(?:ing)?>", out, re.I):
        out = _THINK_CLOSE_EDGE.sub("", out, count=1)
    out = _THINK_OPEN_UNCLOSED.sub("", out)
    return out.strip() if out != text else out


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"sk-or-(?:v\d+-)?[A-Za-z0-9_-]{8,}"), "sk-or-[REDACTED]"),
    (re.compile(r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}"), "sk-[REDACTED]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "AIza[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "gh_[REDACTED]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (
        re.compile(
            r"(?i)([?&](?:api[_-]?key|key|token|access[_-]?token|secret|client[_-]?secret"
            r"|password|passwd|sig|signature|auth)=)[^&\s#\"']+"
        ),
        r"\1[REDACTED]",
    ),
)


def redact_secrets(text: str) -> str:
    """Mask credentials (bearer tokens, provider keys, URL userinfo, query secrets)."""
    if not text:
        return text
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


_TOOL_ID_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EMPTY_CONTENT_PLACEHOLDER = "(empty)"


def normalize_tool_call_id(call_id: str) -> str:
    """Cross-provider safe id (``^[A-Za-z0-9_-]{1,64}$``), stable for a given input."""
    if call_id and _TOOL_ID_OK.match(call_id):
        return call_id
    return (
        "call_" + hashlib.sha256((call_id or "").encode("utf-8", "surrogatepass")).hexdigest()[:40]
    )


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_surrogates(value)
    if isinstance(value, Mapping):
        return {sanitize_surrogates(str(k)): _scrub(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(v) for v in value]
    return value


def sanitize_wire_messages(messages: Iterable[LLMMessage]) -> tuple[LLMMessage, ...]:
    """Make a message list acceptable to every OpenAI-compatible provider.

    * strips lone surrogates from content, names and tool arguments;
    * normalizes empty content (drops empty plain assistant turns, placeholders elsewhere);
    * merges consecutive same-role user / system / assistant messages;
    * strips a trailing assistant "prefill" (no tool calls);
    * normalizes ``tool_call_id`` values consistently across calls and results.
    """
    id_map: dict[str, str] = {}

    def nid(raw: str | None) -> str | None:
        if raw is None:
            return None
        if raw not in id_map:
            id_map[raw] = normalize_tool_call_id(raw)
        return id_map[raw]

    cleaned: list[LLMMessage] = []
    for msg in messages:
        content = sanitize_surrogates(msg.content or "")
        calls = tuple(
            ToolCallRecord(
                nid(c.tool_call_id) or "",
                sanitize_surrogates(c.tool_name),
                _scrub(dict(c.arguments)),
            )
            for c in msg.tool_calls
        )
        if msg.role is MessageRole.ASSISTANT:
            if not content.strip() and not calls:
                continue
        elif msg.role is MessageRole.TOOL:
            content = content if content.strip() else "(no output)"
        elif not content.strip():
            content = EMPTY_CONTENT_PLACEHOLDER
        name = sanitize_surrogates(msg.name) if msg.name else msg.name
        cleaned.append(
            replace(
                msg,
                content=content,
                tool_calls=calls,
                tool_call_id=nid(msg.tool_call_id),
                name=name,
            )
        )

    merged: list[LLMMessage] = []
    for msg in cleaned:
        prev = merged[-1] if merged else None
        if (
            prev is not None
            and prev.role is msg.role
            and msg.role is not MessageRole.TOOL
            and not (msg.role is MessageRole.ASSISTANT and prev.tool_calls)
        ):
            parts = [p for p in (prev.content, msg.content) if p and p != EMPTY_CONTENT_PLACEHOLDER]
            merged[-1] = replace(
                prev,
                content="\n\n".join(parts) or prev.content,
                tool_calls=prev.tool_calls + msg.tool_calls,
                images=prev.images + msg.images,
            )
            continue
        merged.append(msg)

    while merged and merged[-1].role is MessageRole.ASSISTANT and not merged[-1].tool_calls:
        merged.pop()
    return tuple(merged)
