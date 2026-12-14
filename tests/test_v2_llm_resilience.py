"""Harness v0.2.0 Part A: LLM stability & resilience shields.

Covers ``application/resilience.py`` (ErrorClassifier, Retry-After, RunawayStreamWatch,
LoopGuardrailController, wire hygiene), the PydanticAI / OpenRouter / LiteLLM adapter
safeguards, and the orchestrator integration (length-truncated tool calls, malformed
arguments, reactive overflow recovery, continuation, soft landing, usage persistence,
secret redaction, 3-way HITL). No network access is required.
"""

from __future__ import annotations

import ast
import asyncio
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_m2_application_and_tools import (
    ALICE,
    BOB,
    FakeCompaction,
    calls,
    make_world,
    register,
    say,
)

import agent_harness
from agent_harness.adapters.outbound.pydantic_ai_llm import (
    OPENROUTER_BASE_URL,
    MockLLMAdapter,
    MockTurn,
    PydanticAIModelAdapter,
    repair_json_arguments,
    to_pydantic_ai_messages,
)
from agent_harness.application.orchestrator import (
    CONTINUE_PROMPT,
    HITL_CANCELLED_ANSWER,
    LENGTH_NOTICE,
    TRUNCATED_TOOL_CALL_MESSAGE,
    WRAP_UP_PROMPT,
    HitlDecision,
    TurnOutcome,
    _public_message,
)
from agent_harness.application.resilience import (
    MAX_RETRY_AFTER_SECONDS,
    PROGRESS_RESET_TOOLS,
    REPETITION_LOOP_INTERRUPTED,
    ClassifiedError,
    ErrorClassifier,
    FailoverReason,
    LLMStreamIdleTimeout,
    LoopGuardrailController,
    RunawayStreamWatch,
    normalize_tool_call_id,
    parse_duration,
    parse_retry_after,
    redact_secrets,
    sanitize_surrogates,
    sanitize_wire_messages,
    strip_think,
)
from agent_harness.domain import (
    NodeType,
    NotFoundError,
    StreamEventType,
    ToolCallRecord,
    TurnStatus,
    ValidationError,
)
from agent_harness.domain.llm import (
    MALFORMED_ARGS_KEY,
    FinishReason,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamDelta,
    LLMUsage,
    MessageRole,
    is_malformed_arguments,
    malformed_arguments,
)

PKG_ROOT = Path(agent_harness.__file__).parent
CLS = ErrorClassifier()


class HTTPStatusError(Exception):
    """Mimics openai/httpx-style errors: status_code, body, response.headers."""

    def __init__(
        self,
        status: int,
        message: str = "",
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message or f"HTTP {status}")
        self.status_code = status
        self.body = body
        self.response = type("Resp", (), {"headers": headers or {}, "status_code": status})()


# =============================================================================== purity


def test_resilience_module_is_pure_stdlib_plus_domain() -> None:
    path = PKG_ROOT / "application" / "resilience.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods.append(node.module or "")
    for mod in mods:
        top = mod.split(".")[0]
        if top == "agent_harness":
            assert mod.startswith("agent_harness.domain"), mod
        else:
            assert top in sys.stdlib_module_names or top == "__future__", mod


def test_domain_llm_new_fields_are_backwards_compatible() -> None:
    req = LLMRequest(messages=())
    assert req.tool_choice is None and req.reasoning_effort is None
    assert LLMStreamDelta().usage is None
    resp = LLMResponse("x", FinishReason.STOP)
    assert resp.truncated_by_length is False and resp.usage == LLMUsage()
    marked = malformed_arguments('{"a": 1', "invalid JSON")
    assert is_malformed_arguments(marked) and not is_malformed_arguments({"a": 1})


# =============================================================================== ErrorClassifier


@pytest.mark.parametrize(
    "exc",
    [
        HTTPStatusError(400, "prompt is too long: 210000 tokens > 200000 maximum"),
        HTTPStatusError(400, "Error code: 400 - {'code': 'context_length_exceeded'}"),
        HTTPStatusError(400, "This request exceeds the context window of this model"),
        HTTPStatusError(413, "payload"),
        HTTPStatusError(400, "request_too_large"),
        HTTPStatusError(
            400, "This model's maximum context length is 32768 tokens. However you requested 40000"
        ),
        RuntimeError("Input length 40000 exceeds max_model_len 32768"),
    ],
)
def test_classifier_context_overflow(exc: Exception) -> None:
    c = CLS.classify(exc)
    assert c.reason is FailoverReason.CONTEXT_OVERFLOW
    assert c.should_compress is True and c.retryable is False


def test_classifier_bedrock_throttling_is_not_overflow() -> None:
    c = CLS.classify(
        RuntimeError("ThrottlingException: Too many tokens, please wait before trying again.")
    )
    assert c.reason is FailoverReason.TRANSIENT
    assert c.retryable is True and c.should_compress is False


@pytest.mark.parametrize(
    "exc",
    [
        HTTPStatusError(500, "CUDA out of memory. Tried to allocate 2.00 GiB during prefill"),
        HTTPStatusError(400, "prefill OOM: the prompt is too long for available KV memory"),
        RuntimeError("llama_decode: failed to find free space in the KV cache"),
        HTTPStatusError(503, "insufficient GPU memory for context length 120000"),
    ],
)
def test_classifier_memory_ceiling_never_compresses(exc: Exception) -> None:
    c = CLS.classify(exc)
    assert c.reason is FailoverReason.MEMORY_CEILING
    assert c.should_compress is False and c.retryable is False


@pytest.mark.parametrize(
    "exc",
    [
        HTTPStatusError(
            429, "You exceeded your current quota", body={"code": "insufficient_quota"}
        ),
        HTTPStatusError(402, "Payment Required"),
        HTTPStatusError(429, "Budget has been exceeded! Current cost: 10.2, Max budget: 10.0"),
        HTTPStatusError(400, "LiteLLM: key is out of budget"),
        HTTPStatusError(403, "billing hard limit reached"),
    ],
)
def test_classifier_quota_is_not_retryable(exc: Exception) -> None:
    c = CLS.classify(exc)
    assert c.reason is FailoverReason.QUOTA_EXHAUSTED and c.retryable is False


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 520, 524, 525])
def test_classifier_transient_status(status: int) -> None:
    c = CLS.classify(HTTPStatusError(status, "upstream hiccup"))
    assert c.reason is FailoverReason.TRANSIENT and c.retryable and not c.should_compress


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        httpx.ReadTimeout("read timed out"),
        ConnectionResetError("[Errno 54] ECONNRESET"),
        TimeoutError(),
        LLMStreamIdleTimeout("stalled"),
    ],
)
def test_classifier_transport_errors_are_transient(exc: Exception) -> None:
    assert CLS.classify(exc).retryable is True


def test_classifier_other_categories_and_chain() -> None:
    assert CLS.classify(HTTPStatusError(401, "bad key")).reason is FailoverReason.AUTH
    assert CLS.classify(HTTPStatusError(400, "bad schema")).reason is FailoverReason.BAD_REQUEST
    assert CLS.classify(ValueError("weird")).reason is FailoverReason.UNKNOWN
    try:
        try:
            raise HTTPStatusError(413, "too big")
        except HTTPStatusError as inner:
            raise RuntimeError("wrapped by proxy") from inner
    except RuntimeError as outer:
        assert CLS.classify(outer).reason is FailoverReason.CONTEXT_OVERFLOW
    already = ClassifiedError(FailoverReason.TRANSIENT, retryable=True)
    assert CLS.classify(already) is already
    assert "transient" in repr(already)


def test_classifier_pydantic_ai_model_http_error() -> None:
    from pydantic_ai.exceptions import ModelHTTPError

    c = CLS.classify(ModelHTTPError(400, "m", body={"error": {"code": "context_length_exceeded"}}))
    assert c.reason is FailoverReason.CONTEXT_OVERFLOW and c.status_code == 400


# ------------------------------------------------------------------------------ Retry-After


def test_parse_duration_variants() -> None:
    assert parse_duration("12") == 12.0
    assert parse_duration("2.5") == 2.5
    assert parse_duration("1m30s") == 90.0
    assert parse_duration("250ms") == 0.25
    assert parse_duration("1h") == 3600.0
    assert parse_duration("soon") is None and parse_duration("") is None


def test_parse_retry_after_headers_and_body() -> None:
    assert parse_retry_after({"Retry-After-Ms": "1500"}) == 1.5
    assert parse_retry_after({"retry-after": "30"}) == 30.0
    assert parse_retry_after({"retry-after": "1m30s"}) == 90.0
    now = datetime(2026, 1, 1, tzinfo=UTC)
    date = format_datetime(now + timedelta(seconds=45), usegmt=True)
    assert parse_retry_after({"Retry-After": date}, now=now) == pytest.approx(45.0)
    assert parse_retry_after({"x-ratelimit-reset-requests": "6m0s"}) == 360.0
    assert parse_retry_after(None, "Rate limit reached. Please try again in 20s.") == 20.0
    assert parse_retry_after(None, '{"retryDelay": "1m5s"}') == 65.0
    assert parse_retry_after({"retry-after": "86400"}) == MAX_RETRY_AFTER_SECONDS == 900.0
    assert parse_retry_after({}, "no hint here") is None


def test_classifier_carries_retry_after_only_when_retryable() -> None:
    c = CLS.classify(HTTPStatusError(429, "slow down", headers={"retry-after": "7"}))
    assert c.retryable and c.retry_after_seconds == 7.0
    q = CLS.classify(HTTPStatusError(429, "insufficient_quota", headers={"retry-after": "7"}))
    assert q.retry_after_seconds is None


# =============================================================================== wire hygiene


def test_sanitize_surrogates() -> None:
    ascii_text = "plain ascii"
    assert sanitize_surrogates(ascii_text) is ascii_text  # O(1) fast path
    assert sanitize_surrogates("a\ud800b\udfffc") == "abc"
    assert sanitize_surrogates("營收成長 😀") == "營收成長 😀"
    assert sanitize_surrogates("") == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>plan it</think>Answer", "Answer"),
        ("<think>想一想</think>你好，營收是10M", "你好，營收是10M"),
        ("前言<THINK>x</THINK>結論", "前言結論"),
        ("Answer<think>unfinished reasoning", "Answer"),
        ("orphan reasoning</think>Final", "Final"),
        ("<thinking>a</thinking>b", "b"),
        ("no tags at all", "no tags at all"),
        ("I think therefore I am", "I think therefore I am"),
    ],
)
def test_strip_think(raw: str, expected: str) -> None:
    assert strip_think(raw) == expected


def test_redact_secrets() -> None:
    text = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def key=sk-proj-ABCDEFGHIJKLMNOPQRSTUV "
        "or sk-or-v1-0123456789abcdef0123 google AIzaSyA1234567890abcdefghijklmno "
        "gh ghp_abcdefghijklmnopqrstuvwxyz0123 "
        "db postgres://admin:hunter2@db:5432/x url https://h/x?api_key=SECRET123&ok=1"
    )
    out = redact_secrets(text)
    for secret in (
        "eyJhbGciOiJIUzI1NiJ9",
        "ABCDEFGHIJKLMNOPQRSTUV",
        "0123456789abcdef0123",
        "AIzaSyA1234567890",
        "ghp_abcdefghijklmnopqrstuvwxyz0123",
        "hunter2",
        "SECRET123",
    ):
        assert secret not in out, secret
    assert "ok=1" in out and "Bearer [REDACTED]" in out and "postgres://[REDACTED]@db" in out
    assert redact_secrets("") == "" and redact_secrets("nothing secret") == "nothing secret"


def test_normalize_tool_call_id() -> None:
    assert normalize_tool_call_id("call_abc-1") == "call_abc-1"
    long_id = "toolu_" + "x" * 100
    weird = "functions.grep:0"
    for raw in (long_id, weird, ""):
        out = normalize_tool_call_id(raw)
        assert len(out) <= 64 and out.replace("_", "").replace("-", "").isalnum()
        assert normalize_tool_call_id(raw) == out  # stable


def test_sanitize_wire_messages() -> None:
    weird_id = "functions.read_file:0"
    msgs = [
        LLMMessage(MessageRole.SYSTEM, "sys"),
        LLMMessage(MessageRole.USER, "first\ud800"),
        LLMMessage(MessageRole.USER, "second"),
        LLMMessage(MessageRole.ASSISTANT, ""),  # degenerate: dropped
        LLMMessage(
            MessageRole.ASSISTANT,
            "",
            tool_calls=(ToolCallRecord(weird_id, "read_file", {"path": "/a\udfff"}),),
        ),
        LLMMessage(MessageRole.TOOL, "", tool_call_id=weird_id, name="read_file"),
        LLMMessage(MessageRole.USER, ""),
        LLMMessage(MessageRole.ASSISTANT, "prefill that must go"),
    ]
    out = sanitize_wire_messages(msgs)
    roles = [m.role for m in out]
    assert roles == [
        MessageRole.SYSTEM,
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.USER,
    ]
    assert out[1].content == "first\n\nsecond"
    call = out[2].tool_calls[0]
    assert call.arguments == {"path": "/a"}
    assert call.tool_call_id == out[3].tool_call_id != weird_id
    assert len(call.tool_call_id) <= 64
    assert out[3].content == "(no output)" and out[4].content == "(empty)"


# =============================================================================== RunawayStreamWatch


def _feed(watch: RunawayStreamWatch, text: str, chunk: int = 7) -> bool:
    return any(watch.feed(text[i : i + chunk]) for i in range(0, len(text), chunk))


def test_runaway_watch_detects_verbatim_loop() -> None:
    intro = "Here is the quarterly analysis you asked for, with the details below. "
    unit = "The revenue increased because the revenue increased in the quarter. "
    watch = RunawayStreamWatch()
    assert _feed(watch, intro + unit * 40)
    assert watch.triggered and watch.keep_chars is not None
    assert watch.keep_chars <= len(intro) + 2 * len(unit)


def test_runaway_watch_ignores_normal_prose_tables_and_sql() -> None:
    prose = " ".join(
        f"Sentence {i} discusses a distinct point about topic {i * 7}." for i in range(400)
    )
    assert not _feed(RunawayStreamWatch(), prose)
    table = "| quarter | revenue | cost |\n|---|---|---|\n" + "".join(
        f"| Q{i % 4 + 1}-{2000 + i} | {i * 13} | {i * 7} |\n" for i in range(400)
    )
    assert not _feed(RunawayStreamWatch(), table)
    sql = "".join(
        f"INSERT INTO sales (id, region, amount) VALUES ({i}, 'region_{i % 9}', {i * 3});\n"
        for i in range(400)
    )
    assert not _feed(RunawayStreamWatch(), sql)


def test_runaway_watch_short_repetition_below_threshold_and_bounded_window() -> None:
    watch = RunawayStreamWatch()
    assert not _feed(watch, "ok ok ok ok")  # too short to judge
    big = RunawayStreamWatch(window_chars=1024)
    _feed(big, "".join(f"line {i} unique\n" for i in range(5000)), chunk=500)
    assert len(big._tail) <= 1024 and not big.triggered


# =============================================================================== LoopGuardrailController


def _c(name: str, cid: str, **args: Any) -> ToolCallRecord:
    return ToolCallRecord(cid, name, args)


def test_guard_blocks_third_identical_failing_call() -> None:
    g = LoopGuardrailController()
    for i in range(2):
        call = _c("exec", f"c{i}", code="boom()")
        assert g.evaluate([call]) == {}
        g.record_batch([call])
        g.record(call, is_error=True)
    third = _c("exec", "c2", code="boom()")
    blocked = g.evaluate([third])
    assert "LOOP GUARDRAIL" in blocked["c2"] and "Stop retrying" in blocked["c2"]
    # a different argument set is not blocked
    assert g.evaluate([_c("exec", "c3", code="fixed()")]) == {}


def test_guard_success_and_progress_tools_reset_streaks() -> None:
    assert {"write_file", "apply_patch", "exec"} == PROGRESS_RESET_TOOLS
    g = LoopGuardrailController()
    bad = _c("read_file", "r", path="/missing")
    g.record(bad, is_error=True)
    g.record(bad, is_error=True)
    assert g.evaluate([bad])
    g.record(_c("write_file", "w", path="/missing", content="x"), is_error=False)
    assert g.evaluate([bad]) == {}
    g.record(bad, is_error=True)
    g.record(bad, is_error=True)
    g.record(bad, is_error=False)  # the call itself succeeded: its streak is cleared
    assert g.evaluate([bad]) == {}


def test_guard_catches_abab_and_abcabc_cycles() -> None:
    g = LoopGuardrailController()
    a, b = _c("grep", "1", pattern="x"), _c("read_file", "2", path="/a")
    for call in (a, b, a):
        assert g.evaluate([call]) == {}
        g.record_batch([call])
    blocked = g.evaluate([b])
    assert "cycle of 2 steps" in blocked["2"]

    g3 = LoopGuardrailController()
    seq = [_c("t1", "x"), _c("t2", "y"), _c("t3", "z")]
    for call in seq + seq[:2]:
        assert g3.evaluate([call]) == {}
        g3.record_batch([call])
    assert g3.evaluate([seq[2]])

    # repeating the same successful call is not a "cycle"
    g1 = LoopGuardrailController()
    for i in range(6):
        call = _c("list_files", str(i))
        assert g1.evaluate([call]) == {}
        g1.record_batch([call])
        g1.record(call, is_error=False)


# =============================================================================== PydanticAI adapter


def _model(**kwargs: Any) -> Any:
    from pydantic_ai.models.function import FunctionModel

    return FunctionModel(**kwargs)


def _req(*msgs: LLMMessage, tools: tuple[str, ...] = (), **kw: Any) -> LLMRequest:
    return LLMRequest(
        messages=msgs or (LLMMessage(MessageRole.USER, "hi"),),
        tools=tuple({"name": t, "parameters": {"type": "object"}} for t in tools),
        **kw,
    )


async def _no_sleep(_: float) -> None:
    return None


async def test_adapter_length_finish_never_becomes_tool_calls() -> None:
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    def fn(messages: list[Any], info: Any) -> ModelResponse:
        return ModelResponse(
            parts=[ToolCallPart("write_file", '{"path": "/a", "content": "abc', "c1")],
            finish_reason="length",
        )

    resp = await PydanticAIModelAdapter(_model(function=fn)).complete(
        ALICE, _req(tools=("write_file",))
    )
    assert resp.finish_reason is FinishReason.LENGTH and resp.truncated_by_length is True
    assert resp.tool_calls and is_malformed_arguments(resp.tool_calls[0].arguments)


async def test_adapter_rejects_malformed_json_arguments() -> None:
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    def fn(messages: list[Any], info: Any) -> ModelResponse:
        return ModelResponse(
            parts=[
                ToolCallPart("grep", '{"pattern": "x",', "c1"),
                ToolCallPart("grep", "[1, 2]", "c2"),
                ToolCallPart("grep", '{"pattern": "ok"}', "c3"),
            ]
        )

    resp = await PydanticAIModelAdapter(_model(function=fn)).complete(ALICE, _req())
    bad1, bad2, good = resp.tool_calls
    assert is_malformed_arguments(bad1.arguments) and "_raw" not in bad1.arguments
    assert "invalid JSON" in bad1.arguments["__parse_error__"]
    assert is_malformed_arguments(bad2.arguments)
    assert good.arguments == {"pattern": "ok"}
    assert resp.finish_reason is FinishReason.TOOL_CALLS and not resp.truncated_by_length


def test_history_replay_repairs_malformed_arguments_only_for_replay() -> None:
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    assert repair_json_arguments('{"a": 1,') == {"a": 1}
    assert repair_json_arguments('{"a": "x') == {"a": "x"}
    assert repair_json_arguments("garbage") == {}
    call = ToolCallRecord("c1", "grep", malformed_arguments('{"pattern": "x",', "bad"))
    out = to_pydantic_ai_messages(
        [
            LLMMessage(MessageRole.USER, "q"),
            LLMMessage(MessageRole.ASSISTANT, "", tool_calls=(call,)),
            LLMMessage(MessageRole.TOOL, "err", tool_call_id="c1"),
        ]
    )
    part = next(p for p in out[1].parts if isinstance(p, ToolCallPart))
    assert isinstance(out[1], ModelResponse) and part.args == {"pattern": "x"}
    assert MALFORMED_ARGS_KEY not in part.args


async def test_adapter_stream_yields_real_usage_on_terminal_delta() -> None:
    async def stream_fn(messages: list[Any], info: Any) -> AsyncIterator[str]:
        yield "Hello "
        yield "world"

    deltas = [
        d
        async for d in PydanticAIModelAdapter(_model(stream_function=stream_fn)).stream(
            ALICE, _req()
        )
    ]
    assert deltas[-1].finish_reason is FinishReason.STOP
    usage = deltas[-1].usage
    assert isinstance(usage, LLMUsage) and usage.prompt_tokens > 0 and usage.completion_tokens > 0
    assert all(d.usage is None for d in deltas[:-1])


async def test_adapter_stream_routes_leaked_think_tags_to_reasoning() -> None:
    async def stream_fn(messages: list[Any], info: Any) -> AsyncIterator[str]:
        for piece in ("<thi", "nk>secret plan</th", "ink>營收", "是 10M"):
            yield piece

    deltas = [
        d
        async for d in PydanticAIModelAdapter(_model(stream_function=stream_fn)).stream(
            ALICE, _req()
        )
    ]
    assert "".join(d.text for d in deltas) == "營收是 10M"
    assert "secret plan" in "".join(d.reasoning for d in deltas)


async def test_adapter_stream_idle_timeout_aborts_stalled_stream() -> None:
    calls_made = {"n": 0}

    async def stalled(messages: list[Any], info: Any) -> AsyncIterator[str]:
        calls_made["n"] += 1
        yield "partial"
        await asyncio.sleep(30)
        yield "never"

    adapter = PydanticAIModelAdapter(
        _model(stream_function=stalled), stream_idle_timeout_seconds=0.05, sleep=_no_sleep
    )
    assert PydanticAIModelAdapter(_model(stream_function=stalled))._idle_timeout == 90.0
    got: list[str] = []
    with pytest.raises(LLMStreamIdleTimeout):
        async for d in adapter.stream(ALICE, _req()):
            got.append(d.text)
    assert got == ["partial"] and calls_made["n"] == 1  # never retried after output

    async def dead(messages: list[Any], info: Any) -> AsyncIterator[str]:
        calls_made["n"] += 1
        await asyncio.sleep(30)
        yield "never"

    calls_made["n"] = 0
    adapter = PydanticAIModelAdapter(
        _model(stream_function=dead),
        stream_idle_timeout_seconds=0.02,
        max_retries=2,
        sleep=_no_sleep,
    )
    with pytest.raises(LLMStreamIdleTimeout):
        async for _ in adapter.stream(ALICE, _req()):
            pass
    assert calls_made["n"] == 3  # stall before any output is transient: retried
    with pytest.raises(ValueError):
        PydanticAIModelAdapter(_model(function=lambda m, i: None), stream_idle_timeout_seconds=0)


@pytest.mark.parametrize(
    ("exc", "retry"),
    [
        (HTTPStatusError(500, "boom"), True),
        (HTTPStatusError(408, "timeout"), True),
        (HTTPStatusError(520, "cf"), True),
        (HTTPStatusError(524, "cf"), True),
        (HTTPStatusError(525, "cf"), True),
        (httpx.ConnectError("refused"), True),
        (HTTPStatusError(429, "insufficient_quota"), False),
        (HTTPStatusError(413, "too large"), False),
        (HTTPStatusError(500, "CUDA out of memory"), False),
        (HTTPStatusError(400, "bad"), False),
    ],
)
def test_adapter_should_retry_uses_classifier(exc: Exception, retry: bool) -> None:
    adapter = PydanticAIModelAdapter(_model(function=lambda m, i: None), max_retries=3)
    assert adapter._should_retry(exc, 0) is retry
    assert adapter._should_retry(exc, 3) is False


async def test_adapter_backoff_honours_retry_after_and_skips_quota() -> None:
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import ModelResponse, TextPart

    attempts = {"n": 0}
    sleeps: list[float] = []

    async def record_sleep(s: float) -> None:
        sleeps.append(s)

    def rate_limited(messages: list[Any], info: Any) -> ModelResponse:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ModelHTTPError(429, "m", body={"error": "Rate limit. Please retry after 7s"})
        if attempts["n"] == 2:
            raise ModelHTTPError(500, "m")
        return ModelResponse(parts=[TextPart("ok")])

    adapter = PydanticAIModelAdapter(_model(function=rate_limited), sleep=record_sleep)
    assert (await adapter.complete(ALICE, _req())).content == "ok"
    assert sleeps[0] == 7.0 and 0 < sleeps[1] <= 1.0 and attempts["n"] == 3

    attempts["n"] = 0

    def quota(messages: list[Any], info: Any) -> ModelResponse:
        attempts["n"] += 1
        raise ModelHTTPError(429, "m", body={"error": {"code": "insufficient_quota"}})

    sleeps.clear()
    adapter = PydanticAIModelAdapter(_model(function=quota), sleep=record_sleep)
    with pytest.raises(ModelHTTPError):
        await adapter.complete(ALICE, _req())
    assert attempts["n"] == 1 and sleeps == []


async def test_adapter_passes_tool_choice_and_reasoning_effort() -> None:
    from pydantic_ai.messages import ModelResponse, TextPart

    seen: dict[str, Any] = {}

    def fn(messages: list[Any], info: Any) -> ModelResponse:
        seen["settings"] = dict(info.model_settings or {})
        seen["tools"] = [t.name for t in info.function_tools]
        return ModelResponse(parts=[TextPart("ok")])

    adapter = PydanticAIModelAdapter(_model(function=fn))
    await adapter.complete(
        ALICE, _req(tools=("grep", "exec"), tool_choice="none", reasoning_effort="low")
    )
    assert seen["settings"]["tool_choice"] == "none"
    assert seen["settings"]["openai_reasoning_effort"] == "low"
    _, _, prepared, _ = adapter._prepare(_req(reasoning_effort="high"))
    assert prepared["thinking"] == prepared["openai_reasoning_effort"] == "high"
    assert seen["tools"] == ["grep", "exec"]  # schemas unchanged -> prefix cache preserved
    await adapter.complete(ALICE, _req(tools=("grep",)))
    assert "tool_choice" not in seen["settings"]
    assert "openai_reasoning_effort" not in seen["settings"]


def test_adapter_applies_wire_sanitization_and_strip_think() -> None:
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    out = to_pydantic_ai_messages(
        [
            LLMMessage(MessageRole.USER, "a\ud800"),
            LLMMessage(MessageRole.USER, "b"),
            LLMMessage(MessageRole.ASSISTANT, "<think>hidden</think>visible answer"),
            LLMMessage(MessageRole.USER, "next"),
            LLMMessage(MessageRole.ASSISTANT, "dangling prefill"),
        ]
    )
    assert [type(m) for m in out] == [ModelRequest, ModelResponse, ModelRequest]
    first = out[0].parts
    assert len(first) == 1 and isinstance(first[0], UserPromptPart)
    assert first[0].content == "a\n\nb"
    text = out[1].parts[0]
    assert isinstance(text, TextPart) and text.content == "visible answer"


def test_openrouter_and_litellm_adapter_construction() -> None:
    adapter = PydanticAIModelAdapter.openrouter(
        "sk-or-v1-test",
        "anthropic/claude-sonnet",
        app_name="Enterprise Agent",
        site_url="https://agent.example.com",
        context_window=200_000,
        stream_idle_timeout_seconds=45.0,
    )
    assert adapter.base_url == OPENROUTER_BASE_URL == "https://openrouter.ai/api/v1"
    assert adapter.http_headers == {
        "X-Title": "Enterprise Agent",
        "HTTP-Referer": "https://agent.example.com",
    }
    assert adapter.context_window == 200_000 and adapter._idle_timeout == 45.0
    client = adapter._model.client
    assert str(client.base_url).rstrip("/") == OPENROUTER_BASE_URL
    sent = client._client.headers  # the HTTP client the OpenAI SDK sends through
    assert sent["X-Title"] == "Enterprise Agent"
    assert sent["HTTP-Referer"] == "https://agent.example.com"
    assert adapter._model.model_name == "anthropic/claude-sonnet"
    assert adapter._model_factory is not None
    assert adapter._model_factory("openai/gpt-x").model_name == "openai/gpt-x"

    no_site = PydanticAIModelAdapter.openrouter("k", "m")
    assert "HTTP-Referer" not in no_site.http_headers

    litellm = PydanticAIModelAdapter.openai_compatible(
        base_url="http://litellm:4000/v1", api_key="sk-litellm", model_name="qwen3-32b"
    )
    assert litellm.base_url == "http://litellm:4000/v1"
    assert str(litellm._model.client.base_url).rstrip("/") == "http://litellm:4000/v1"


async def test_mock_adapter_stream_reports_usage() -> None:
    llm = MockLLMAdapter(script=[MockTurn(text="hello")])
    deltas = [d async for d in llm.stream(ALICE, _req())]
    assert deltas[-1].usage is not None and deltas[-1].usage.completion_tokens > 0


# =============================================================================== orchestrator


def _results(w) -> dict[str, dict[str, Any]]:
    return {
        n.payload["tool_call_id"]: dict(n.payload)
        for n in w.store.nodes.values()
        if n.node_type is NodeType.TOOL_RESULT
    }


def _counter(w, name: str, *, fail: bool = False) -> list[dict]:
    seen: list[dict] = []

    async def handler(ctx, args):
        seen.append(dict(args))
        if fail:
            raise RuntimeError("tool failed")
        return f"{name} ok"

    register(w, name, handler)
    return seen


async def test_length_truncated_tool_calls_are_never_executed() -> None:
    w = make_world(
        [
            [
                LLMStreamDelta(tool_call=ToolCallRecord("c1", "danger", {"path": "/a"})),
                LLMStreamDelta(finish_reason=FinishReason.LENGTH),
            ],
            say("reissued properly"),
        ]
    )
    executed = _counter(w, "danger")
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "write it")
    assert r.outcome is TurnOutcome.COMPLETED and executed == []
    res = _results(w)["c1"]
    assert res["is_error"] and res["content"] == TRUNCATED_TOOL_CALL_MESSAGE
    assert res["metadata"]["synthetic"] is True
    second = w.llm.requests[1].messages
    assert any(m.role is MessageRole.TOOL and "NOT executed" in m.content for m in second)
    assistant = next(
        n
        for n in w.store.nodes.values()
        if n.node_type is NodeType.ASSISTANT and "tool_calls" in n.payload
    )
    assert assistant.payload["finish_reason"] == "length"
    assert assistant.payload["truncated_by_length"] is True
    assert any(e.payload.get("status") == "rejected" for e in w.bus.of(StreamEventType.TOOL_STATUS))
    assert w.store.ckpts[r.turn_id].is_terminal


async def test_malformed_tool_arguments_rejected_with_corrective_error() -> None:
    bad = ToolCallRecord("m1", "danger", malformed_arguments('{"path": ', "invalid JSON: EOF"))
    good = ToolCallRecord("g1", "danger", {"path": "/ok"})
    w = make_world(
        [
            [
                LLMStreamDelta(tool_call=bad),
                LLMStreamDelta(tool_call=good),
                LLMStreamDelta(finish_reason=FinishReason.TOOL_CALLS),
            ],
            say("done"),
        ]
    )
    executed = _counter(w, "danger")
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "go")
    assert r.outcome is TurnOutcome.COMPLETED
    assert executed == [{"path": "/ok"}]
    res = _results(w)
    assert res["m1"]["is_error"] and "not a valid JSON" in res["m1"]["content"]
    assert "invalid JSON: EOF" in res["m1"]["content"]
    assert not res["g1"]["is_error"]


async def test_empty_tool_name_calls_are_dropped() -> None:
    w = make_world([calls(("e1", "", {}), ("e2", "   ", {}), ("ok", "list_files", {})), say("fin")])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "list")
    persisted = [c.tool_call_id for c in w.store.ckpts[r.turn_id].pending_tool_calls]
    assert persisted == ["ok"] and set(_results(w)) == {"ok"}
    assert r.outcome is TurnOutcome.COMPLETED


def _overflow(_request):
    raise HTTPStatusError(400, "This model's maximum context length is 8192 tokens")


async def test_reactive_overflow_compacts_once_and_retries() -> None:
    comp = FakeCompaction(cut=lambda path: path[-1].id)
    w = make_world([_overflow, say("recovered answer")], compaction=comp)
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "big question")
    assert r.outcome is TurnOutcome.COMPLETED and r.final_text == "recovered answer"
    assert len(comp.calls) == 1
    assert any(n.node_type is NodeType.COMPACTION for n in w.store.nodes.values())
    assert any(
        e.payload.get("status") == "context_compacted"
        for e in w.bus.of(StreamEventType.TOOL_STATUS)
    )
    retry_msgs = w.llm.requests[1].messages
    assert any("Goal: Q3 report" in m.content for m in retry_msgs)


async def test_reactive_overflow_is_attempted_at_most_once_per_turn() -> None:
    comp = FakeCompaction(cut=lambda path: path[-1].id)
    w = make_world([_overflow, _overflow, say("never")], compaction=comp)
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "big")
    assert r.outcome is TurnOutcome.FAILED and len(comp.calls) == 1
    err = w.bus.of(StreamEventType.ERROR)[0].payload
    assert err["failover_reason"] == "context_overflow"
    assert err["message"] == "the conversation exceeds the model's context window"
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE


async def test_memory_ceiling_never_triggers_compaction() -> None:
    comp = FakeCompaction(cut=lambda path: path[-1].id)

    def oom(_request):
        raise HTTPStatusError(500, "CUDA out of memory while running prefill")

    w = make_world([oom, say("never")], compaction=comp)
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "q")
    assert r.outcome is TurnOutcome.FAILED and comp.calls == []
    assert w.bus.of(StreamEventType.ERROR)[0].payload["failover_reason"] == "memory_ceiling"


async def test_overflow_without_compaction_port_fails_cleanly() -> None:
    w = make_world([_overflow])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "q")
    assert r.outcome is TurnOutcome.FAILED and len(w.llm.requests) == 1


async def test_length_text_continuation_joins_segments() -> None:
    w = make_world([say("Part one ", FinishReason.LENGTH), say("and part two.")])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "long essay")
    assert r.final_text == "Part one and part two."
    follow = w.llm.requests[1]
    assert follow.messages[-2] == LLMMessage(MessageRole.ASSISTANT, "Part one ")
    assert follow.messages[-1] == LLMMessage(MessageRole.USER, CONTINUE_PROMPT)
    assert follow.tool_choice == "none" and follow.tools == w.llm.requests[0].tools
    finals = [n for n in w.store.nodes.values() if n.payload.get("final")]
    assert len(finals) == 1  # partial segments are not persisted separately


async def test_length_continuation_capped_at_two_then_notice() -> None:
    w = make_world([say(f"s{i} ", FinishReason.LENGTH) for i in range(5)])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "endless")
    assert len(w.llm.requests) == 3
    assert r.final_text == "s0 s1 s2 " + LENGTH_NOTICE


async def test_reasoning_exhausted_budget_steps_down_effort() -> None:
    w = make_world(
        [
            [
                LLMStreamDelta(reasoning="very long thinking " * 10),
                LLMStreamDelta(finish_reason=FinishReason.LENGTH),
            ],
            say("concise answer"),
        ]
    )
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "hard question")
    assert r.final_text == "concise answer"
    assert w.llm.requests[1].reasoning_effort == "low"
    assert w.llm.requests[1].messages == w.llm.requests[0].messages


async def test_max_iterations_soft_landing_keeps_tool_schemas() -> None:
    w = make_world(
        [
            calls(("a1", "list_files", {})),
            calls(("a2", "list_files", {"path": "/"})),
            say("Summary: listed files; next step is X."),
        ],
        max_iterations=2,
    )
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "explore")
    assert r.outcome is TurnOutcome.MAX_ITERATIONS
    assert r.final_text == "Summary: listed files; next step is X."
    landing, first = w.llm.requests[-1], w.llm.requests[0]
    assert landing.tool_choice == "none" and landing.allow_tool_calls is True
    assert landing.tools == first.tools and landing.tools  # KV-cache prefix preserved
    assert landing.messages[0] == first.messages[0]
    assert landing.messages[-1] == LLMMessage(MessageRole.USER, WRAP_UP_PROMPT)
    assert w.store.ckpts[r.turn_id].is_terminal
    assert w.bus.events[-1].payload["outcome"] == "max_iterations"


async def test_max_iterations_soft_landing_failure_falls_back_to_hard_stop() -> None:
    w = make_world([calls(("a1", "list_files", {}))], max_iterations=1)
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "explore")
    assert r.outcome is TurnOutcome.MAX_ITERATIONS and "maximum of 1 iterations" in r.final_text


async def test_runaway_stream_is_interrupted_mid_stream() -> None:
    unit = "I will now check the file again to be completely sure about it. "
    consumed = {"n": 0}

    def looping(_request):
        def gen():
            yield LLMStreamDelta(text="Let me verify the data. ")
            for _ in range(2_000):
                consumed["n"] += 1
                yield LLMStreamDelta(text=unit)
            yield LLMStreamDelta(tool_call=ToolCallRecord("x", "list_files", {}))
            yield LLMStreamDelta(finish_reason=FinishReason.TOOL_CALLS)

        return gen()

    w = make_world([looping])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "check")
    assert consumed["n"] < 100  # aborted early, not after 2,000 repetitions
    assert r.outcome is TurnOutcome.COMPLETED
    assert r.final_text.endswith(REPETITION_LOOP_INTERRUPTED)
    assert r.final_text.count(unit) <= 2
    assert _results(w) == {}  # tool calls of a looped stream are discarded
    assert any(e.payload.get("repetition_loop") for e in w.bus.of(StreamEventType.TEXT_DELTA))


async def test_loop_guardrail_blocks_third_identical_failing_call() -> None:
    w = make_world([calls((f"f{i}", "flaky", {"q": 1})) for i in range(3)] + [say("gave up")])
    executed = _counter(w, "flaky", fail=True)
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "try")
    assert len(executed) == 2 and r.final_text == "gave up"
    res = _results(w)
    assert "LOOP GUARDRAIL" in res["f2"]["content"] and res["f2"]["is_error"]


async def test_loop_guardrail_progress_reset_after_successful_write() -> None:
    w = make_world(
        [
            calls(("f0", "flaky", {"q": 1})),
            calls(("f1", "flaky", {"q": 1})),
            calls(("w", "write_file", {"path": "/fix.py", "content": "fixed = True\n"})),
            calls(("f2", "flaky", {"q": 1})),
            say("done"),
        ]
    )
    executed = _counter(w, "flaky", fail=True)
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "fix and retry")
    res = _results(w)
    assert not res["w"]["is_error"], res["w"]
    assert len(executed) == 3 and "LOOP GUARDRAIL" not in res["f2"]["content"]


async def test_loop_guardrail_blocks_abab_cycle_in_orchestrator() -> None:
    w = make_world(
        [
            calls(("1", "ta", {})),
            calls(("2", "tb", {})),
            calls(("3", "ta", {})),
            calls(("4", "tb", {})),
            say("stopped"),
        ]
    )
    ta, tb = _counter(w, "ta"), _counter(w, "tb")
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "spin")
    assert (len(ta), len(tb)) == (2, 1)
    assert "cycle" in _results(w)["4"]["content"] and r.outcome is TurnOutcome.COMPLETED


async def test_real_usage_persisted_on_assistant_nodes_and_done_event() -> None:
    w = make_world(
        [
            [
                LLMStreamDelta(tool_call=ToolCallRecord("u1", "list_files", {})),
                LLMStreamDelta(
                    finish_reason=FinishReason.TOOL_CALLS, usage=LLMUsage(1000, 20, 800)
                ),
            ],
            [
                LLMStreamDelta(text="final"),
                LLMStreamDelta(finish_reason=FinishReason.STOP, usage=LLMUsage(1100, 5, 1000)),
            ],
        ]
    )
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "usage")
    nodes = [n for n in w.store.nodes.values() if n.node_type is NodeType.ASSISTANT]
    tool_node = next(n for n in nodes if "tool_calls" in n.payload)
    final = next(n for n in nodes if n.payload.get("final"))
    assert tool_node.payload["usage"] == {
        "prompt_tokens": 1000,
        "completion_tokens": 20,
        "cached_prompt_tokens": 800,
    }
    assert final.payload["usage"]["prompt_tokens"] == 1100
    done = w.bus.of(StreamEventType.DONE)[-1].payload
    assert done["usage"] == {
        "prompt_tokens": 2100,
        "completion_tokens": 25,
        "cached_prompt_tokens": 1800,
    }
    assert r.outcome is TurnOutcome.COMPLETED


async def test_error_events_redact_secrets() -> None:
    def leaky(_request):
        raise ValidationError(
            "upstream rejected key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX via "
            "https://u:p4ss@proxy/v1?token=abc123"
        )

    w = make_world([leaky])
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "q")
    msg = w.bus.of(StreamEventType.ERROR)[0].payload["message"]
    for secret in ("ABCDEFGHIJKLMNOPQRSTUVWX", "p4ss", "abc123"):
        assert secret not in msg and secret not in (r.error or "")
    assert "[REDACTED]" in msg
    assert (
        _public_message(RuntimeError("Bearer abcdefghijklmnop")) == "internal error (RuntimeError)"
    )
    assert "quota" in _public_message(HTTPStatusError(429, "insufficient_quota"))


async def _hitl_world():
    w = make_world(
        [
            calls(("h1", "ask_user", {"question": "Delete the table?", "options": ["yes", "no"]})),
            say("OK, I will archive it instead."),
        ]
    )
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "clean up")
    assert r.outcome is TurnOutcome.WAITING_HITL
    return w, s, r


async def test_hitl_reject_with_feedback_continues_turn() -> None:
    w, s, r = await _hitl_world()
    done = await w.orch.submit_hitl_response(
        ALICE, s.id, r.turn_id, "archive it, never delete", decision="reject"
    )
    assert done.outcome is TurnOutcome.COMPLETED
    assert done.final_text == "OK, I will archive it instead."
    last_user = w.llm.requests[1].messages[-1]
    assert "REJECTED" in last_user.content and "archive it, never delete" in last_user.content
    hitl = next(n for n in w.store.nodes.values() if n.node_type is NodeType.HITL)
    assert hitl.payload["decision"] == "reject" and hitl.payload["is_error"] is True


async def test_hitl_reject_without_feedback_and_approve_still_works() -> None:
    w, s, r = await _hitl_world()
    done = await w.orch.submit_hitl_response(ALICE, s.id, r.turn_id, decision=HitlDecision.REJECT)
    assert done.outcome is TurnOutcome.COMPLETED
    assert "(no feedback given)" in w.llm.requests[1].messages[-1].content

    w2, s2, r2 = await _hitl_world()
    with pytest.raises(ValidationError):
        await w2.orch.submit_hitl_response(ALICE, s2.id, r2.turn_id, "  ")
    with pytest.raises(ValidationError):
        await w2.orch.submit_hitl_response(ALICE, s2.id, r2.turn_id, "x", decision="maybe")
    ok = await w2.orch.submit_hitl_response(ALICE, s2.id, r2.turn_id, "yes")
    assert ok.outcome is TurnOutcome.COMPLETED


async def test_hitl_cancel_ends_turn_without_llm_call() -> None:
    w, s, r = await _hitl_world()
    done = await w.orch.submit_hitl_response(ALICE, s.id, r.turn_id, decision="cancel")
    assert done.outcome is TurnOutcome.CANCELLED and len(w.llm.requests) == 1
    hitl = next(n for n in w.store.nodes.values() if n.node_type is NodeType.HITL)
    assert hitl.payload["answer"] == HITL_CANCELLED_ANSWER
    assert w.store.ckpts[r.turn_id].is_terminal
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE
    assert w.bus.events[-1].payload == {"outcome": "cancelled"}


async def test_hitl_decisions_are_tenant_isolated() -> None:
    w, s, r = await _hitl_world()
    for decision in ("approve", "reject", "cancel"):
        with pytest.raises(NotFoundError):
            await w.orch.submit_hitl_response(BOB, s.id, r.turn_id, "x", decision=decision)
    sess = await w.store.get_session(ALICE, s.id)
    assert sess.status is TurnStatus.WAITING_HITL and len(w.llm.requests) == 1
