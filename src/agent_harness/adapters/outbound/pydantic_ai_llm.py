"""``LLMEnginePort`` adapters.

* :class:`PydanticAIModelAdapter` wraps any PydanticAI ``Model`` (an OpenAI-compatible
  LiteLLM proxy in front of vLLM, or OpenRouter) through PydanticAI's *direct*
  model-request API, so the harness keeps full control of the agent loop. Failures are
  classified by :class:`~agent_harness.application.resilience.ErrorClassifier`: transient
  errors (408/429/5xx/52x, transport) are retried with exponential backoff + jitter and
  honour ``Retry-After``; quota, context-overflow and OOM errors are never blindly
  retried (spec §11). Streams are guarded by a per-chunk idle timeout.

  Multimodal (v0.3.0): image *references* on messages are hydrated at wire time from the
  ``ArtifactStorePort`` (display rendition first), user images are sent image-first,
  tool images are hoisted into a following user part (OpenAI Chat Completions / LiteLLM
  / vLLM reject images on ``role: "tool"``), and ``supports_vision=False`` degrades
  images to explicit text placeholders without touching the stored history.
* :class:`MockLLMAdapter` is a deterministic, rule/script-driven streaming LLM for
  CI and the 1,000-concurrent-user load test (no network, no shared mutable state
  unless a script is supplied).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import random
import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from agent_harness.adapters.outbound._common import (
    estimate_tokens_for_text,
    require_auth,
)
from agent_harness.application.resilience import (
    MAX_RETRY_AFTER_SECONDS,
    ErrorClassifier,
    LLMStreamIdleTimeout,
    sanitize_wire_messages,
    strip_think,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.llm import (
    MALFORMED_ARGS_KEY,
    FinishReason,
    ImagePart,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamDelta,
    LLMUsage,
    MessageRole,
    malformed_arguments,
)
from agent_harness.domain.session import ToolCallRecord
from agent_harness.domain.turn_plan import DIRECTIVES_OPEN, strip_directives
from agent_harness.ports.storage import ArtifactStorePort

__all__ = [
    "OPENROUTER_BASE_URL",
    "MockLLMAdapter",
    "MockTurn",
    "PydanticAIModelAdapter",
    "estimate_request_tokens",
    "hydrate_images",
    "prepare_wire_images",
    "repair_json_arguments",
]

#: kept for backwards compatibility; the classifier now decides (see ``_should_retry``).
RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504, 520, 524, 525})
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_STREAM_IDLE_TIMEOUT = 90.0
#: Golden Rule 3: a fixed per-image estimate (never the base64 length)
IMAGE_TOKEN_ESTIMATE = 1_500
SEE_ATTACHED_IMAGE = "(see attached image)"
TOOL_IMAGES_HEADER = "Attached image(s) from tool result:"
TEXT_ONLY_HISTORY_NOTE = "[Previous image omitted: current model is text-only]"
TEXT_ONLY_TOOL_NOTE = "[Tool image omitted: current model is text-only]"


def text_only_current_note(image: ImagePart) -> str:
    dims = (
        f" ({image.orig_width}x{image.orig_height})"
        if image.orig_width and image.orig_height
        else ""
    )
    name = image.filename or image.label
    return (
        f'[User attached image "{name}"{dims}, but the current model does not support '
        "vision. Inform the user clearly that you cannot view images with this model.]"
    )


def estimate_request_tokens(request: LLMRequest) -> int:
    total = 0
    for msg in request.messages:
        total += 4 + estimate_tokens_for_text(msg.content) + len(msg.images) * IMAGE_TOKEN_ESTIMATE
        for call in msg.tool_calls:
            total += estimate_tokens_for_text(call.tool_name)
            total += estimate_tokens_for_text(json.dumps(dict(call.arguments), default=str))
    for tool in request.tools:
        total += estimate_tokens_for_text(json.dumps(dict(tool), default=str))
    return total


def _tool_spec(tool: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Accept OpenAI-style ``{"type":"function","function":{...}}`` or flat tool dicts."""
    spec = tool.get("function", tool) if tool.get("type") == "function" else tool
    name = spec.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("tool definition requires a name")
    params = (
        spec.get("parameters") or spec.get("parameters_schema") or spec.get("input_schema") or {}
    )
    params = dict(params) or {"type": "object", "properties": {}}
    return name, str(spec.get("description") or ""), params


def _parse_args(args: Any) -> dict[str, Any]:
    """Parse model-emitted tool arguments strictly.

    Unparseable / non-object JSON is *marked* malformed (never silently wrapped) so the
    orchestrator rejects the call with a corrective error instead of executing it with
    arguments that bypassed schema validation.
    """
    if args is None or args == "":
        return {}
    if isinstance(args, Mapping):
        return dict(args)
    raw = str(args)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return malformed_arguments(raw, f"invalid JSON: {exc}")
    if not isinstance(parsed, dict):
        return malformed_arguments(raw, f"expected a JSON object, got {type(parsed).__name__}")
    return parsed


_TRAILING_COMMA = re.compile(r",\s*([}\]])")


def repair_json_arguments(raw: str) -> dict[str, Any]:
    """Best-effort repair — ONLY for replaying history (never for executing a call)."""
    text = raw.strip()
    for candidate in (text, text.rstrip(", \n\t")):
        fixed = candidate
        if fixed.count('"') % 2:
            fixed += '"'
        fixed += "]" * max(0, fixed.count("[") - fixed.count("]"))
        fixed += "}" * max(0, fixed.count("{") - fixed.count("}"))
        fixed = _TRAILING_COMMA.sub(r"\1", fixed)
        try:
            parsed = json.loads(fixed)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _replay_args(arguments: Mapping[str, Any]) -> dict[str, Any]:
    if MALFORMED_ARGS_KEY in arguments:
        return repair_json_arguments(str(arguments[MALFORMED_ARGS_KEY]))
    return dict(arguments)


class _ThinkSplitter:
    """Routes ``<think>…</think>`` text that leaks into streamed content to reasoning.

    Tags are matched case-insensitively *on the original buffer* (``re.IGNORECASE``),
    never via ``buf.lower()``: ``str.lower()`` may change the string length (``'İ'`` ->
    2 code points), which would misalign every index and leak hidden reasoning.
    """

    _OPEN = ("<think>", "<thinking>")
    _CLOSE = ("</think>", "</thinking>")
    _OPEN_RE = re.compile(r"<think(?:ing)?>", re.IGNORECASE)
    _CLOSE_RE = re.compile(r"</think(?:ing)?>", re.IGNORECASE)

    def __init__(self) -> None:
        self._buf = ""
        self._in_think = False

    @staticmethod
    def _partial_tag_len(buf: str, tags: tuple[str, ...]) -> int:
        """Length of the longest suffix of ``buf`` that may start a tag split across chunks."""
        keep = 0
        for t in tags:
            for k in range(min(len(t) - 1, len(buf)), 0, -1):
                if re.fullmatch(re.escape(t[:k]), buf[-k:], re.IGNORECASE):
                    keep = max(keep, k)
                    break
        return keep

    def feed(self, text: str) -> tuple[str, str]:
        self._buf += text
        visible: list[str] = []
        reasoning: list[str] = []
        while self._buf:
            pattern = self._CLOSE_RE if self._in_think else self._OPEN_RE
            match = pattern.search(self._buf)
            if match is not None:
                (reasoning if self._in_think else visible).append(self._buf[: match.start()])
                self._buf = self._buf[match.end() :]
                self._in_think = not self._in_think
                continue
            keep = self._partial_tag_len(self._buf, self._CLOSE if self._in_think else self._OPEN)
            emit, self._buf = self._buf[: len(self._buf) - keep], self._buf[len(self._buf) - keep :]
            (reasoning if self._in_think else visible).append(emit)
            break
        return "".join(visible), "".join(reasoning)

    def flush(self) -> tuple[str, str]:
        rest, self._buf = self._buf, ""
        return ("", rest) if self._in_think else (rest, "")


# =============================================================================================
# Wire-time images
# =============================================================================================


def _append_notes(
    msg: LLMMessage, notes: Sequence[str], images: tuple[ImagePart, ...]
) -> LLMMessage:
    if not notes:
        return replace(msg, images=images)
    body = "\n".join(notes)
    return replace(msg, content=f"{msg.content}\n{body}" if msg.content else body, images=images)


async def hydrate_images(
    store: ArtifactStorePort | None, auth: AuthContext, images: Sequence[ImagePart]
) -> tuple[tuple[ImagePart, ...], list[str]]:
    """Fill ``data`` from the ArtifactStore (display rendition first).

    Returns ``(usable images, notes for unavailable ones)``; never raises for a missing
    artifact or an absent store. The store is tenant-scoped by ``auth``.
    """
    ready: list[ImagePart] = []
    notes: list[str] = []
    for img in images:
        if img.data is not None:
            ready.append(img)
            continue
        data: bytes | None = None
        if store is not None:
            for aid in dict.fromkeys(a for a in (img.display_artifact_id, img.artifact_id) if a):
                try:
                    data = await store.get_bytes(auth, aid)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
                break
        if data:
            ready.append(replace(img, data=data))
        else:
            notes.append(f"[Image unavailable: {img.label}]")
    return tuple(ready), notes


def _current_user_index(messages: Sequence[LLMMessage]) -> int:
    """Index of the last real user message (a directives-only tail is skipped)."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.role is MessageRole.USER and not (
            m.content.lstrip().startswith(DIRECTIVES_OPEN) and not m.images
        ):
            return i
    return -1


async def prepare_wire_images(
    messages: Sequence[LLMMessage],
    *,
    auth: AuthContext,
    store: ArtifactStorePort | None,
    supports_vision: bool,
) -> tuple[LLMMessage, ...]:
    """Per-request image handling; the stored history is never mutated."""
    if not any(m.images for m in messages):
        return tuple(messages)
    current = _current_user_index(messages)
    out: list[LLMMessage] = []
    for i, msg in enumerate(messages):
        if not msg.images:
            out.append(msg)
            continue
        if not supports_vision:
            if msg.role is MessageRole.USER and i == current:
                notes = [text_only_current_note(img) for img in msg.images]
            elif msg.role is MessageRole.TOOL and i > current:
                notes = [TEXT_ONLY_TOOL_NOTE for _ in msg.images]
            else:
                notes = [TEXT_ONLY_HISTORY_NOTE for _ in msg.images]
            out.append(_append_notes(msg, notes, ()))
            continue
        if msg.role not in (MessageRole.USER, MessageRole.TOOL):
            out.append(replace(msg, images=()))  # images only travel on user / tool turns
            continue
        ready, notes = await hydrate_images(store, auth, msg.images)
        out.append(_append_notes(msg, notes, ready))
    return tuple(out)


def _with_messages(request: LLMRequest, messages: tuple[LLMMessage, ...]) -> LLMRequest:
    # identity, not ==: ``ImagePart.data`` is excluded from equality, so a hydrated
    # message compares equal to its byte-free original
    same = len(messages) == len(request.messages) and all(
        a is b for a, b in zip(messages, request.messages, strict=True)
    )
    return request if same else replace(request, messages=messages)


def _binary_parts(images: Sequence[ImagePart]) -> list[Any]:
    from pydantic_ai.messages import BinaryContent

    return [
        BinaryContent(data=img.data, media_type=img.media_type or "image/jpeg")
        for img in images
        if img.data
    ]


# =============================================================================================
# PydanticAI adapter
# =============================================================================================


class PydanticAIModelAdapter:
    """``LLMEnginePort`` over a PydanticAI ``Model`` (OpenAI-compatible LiteLLM/vLLM/OpenRouter)."""

    def __init__(
        self,
        model: Any,
        *,
        context_window: int = 128_000,
        model_settings: Mapping[str, Any] | None = None,
        model_factory: Callable[[str], Any] | None = None,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        backoff_max_seconds: float = 8.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        stream_idle_timeout_seconds: float | None = DEFAULT_STREAM_IDLE_TIMEOUT,
        classifier: ErrorClassifier | None = None,
        artifact_store: ArtifactStorePort | None = None,
        supports_vision: bool = True,
    ) -> None:
        if context_window <= 0:
            raise ValueError("context_window must be > 0")
        if stream_idle_timeout_seconds is not None and stream_idle_timeout_seconds <= 0:
            raise ValueError("stream_idle_timeout_seconds must be > 0")
        self._model = model
        self._context_window = context_window
        self._settings = dict(model_settings or {})
        self._model_factory = model_factory
        self._max_retries = max_retries
        self._backoff_base = backoff_base_seconds
        self._backoff_max = backoff_max_seconds
        self._sleep = sleep
        self._idle_timeout = stream_idle_timeout_seconds
        self._classifier = classifier or ErrorClassifier()
        self._artifacts = artifact_store
        self.supports_vision = supports_vision

    @classmethod
    def openai_compatible(
        cls,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        context_window: int = 128_000,
        http_client: Any = None,
        **kwargs: Any,
    ) -> PydanticAIModelAdapter:
        """Build an adapter for a LiteLLM proxy / vLLM OpenAI-compatible endpoint.

        Requires the optional ``openai`` dependency (``pydantic-ai-slim[openai]``).
        """
        try:
            from pydantic_ai.models.openai import OpenAIChatModel
            from pydantic_ai.providers.openai import OpenAIProvider
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise RuntimeError(
                "openai_compatible() needs pydantic-ai-slim[openai] installed"
            ) from exc
        if http_client is not None:
            provider = OpenAIProvider(base_url=base_url, api_key=api_key, http_client=http_client)
        else:
            provider = OpenAIProvider(base_url=base_url, api_key=api_key)

        def factory(name: str) -> Any:
            return OpenAIChatModel(name, provider=provider)

        adapter = cls(
            factory(model_name), context_window=context_window, model_factory=factory, **kwargs
        )
        adapter.base_url = base_url
        adapter.model_name = model_name
        return adapter

    @classmethod
    def openrouter(
        cls,
        api_key: str,
        model_name: str,
        app_name: str = "Enterprise Agent",
        site_url: str = "",
        *,
        context_window: int = 128_000,
        base_url: str = OPENROUTER_BASE_URL,
        **kwargs: Any,
    ) -> PydanticAIModelAdapter:
        """Build an adapter for OpenRouter (OpenAI-compatible API with attribution headers)."""
        try:  # PydanticAI >= 2.x prefers httpx2; legacy httpx is deprecated but still works
            import httpx2 as httpx_mod
        except ImportError:  # pragma: no cover - depends on the installed openai SDK
            import httpx as httpx_mod

        headers = {"X-Title": app_name}
        if site_url:
            headers["HTTP-Referer"] = site_url
        client = httpx_mod.AsyncClient(
            headers=headers, timeout=httpx_mod.Timeout(600.0, connect=10.0)
        )
        adapter = cls.openai_compatible(
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            context_window=context_window,
            http_client=client,
            **kwargs,
        )
        adapter.http_headers = dict(headers)
        return adapter

    # -- LLMEnginePort -------------------------------------------------------------------

    @property
    def context_window(self) -> int:
        return self._context_window

    def count_tokens(self, request: LLMRequest) -> int:
        return estimate_request_tokens(request)

    async def complete(self, auth: AuthContext, request: LLMRequest) -> LLMResponse:
        require_auth(auth)
        from pydantic_ai import direct

        request = await self._wire_request(auth, request)
        model, messages, settings, params = self._prepare(request)
        attempt = 0
        while True:
            try:
                response = await direct.model_request(
                    model, messages, model_settings=settings, model_request_parameters=params
                )
                break
            except Exception as exc:
                if not self._should_retry(exc, attempt):
                    raise
                await self._sleep(self._backoff(attempt, exc))
                attempt += 1
        return self._to_llm_response(response)

    async def stream(self, auth: AuthContext, request: LLMRequest) -> AsyncIterator[LLMStreamDelta]:
        require_auth(auth)
        from pydantic_ai import direct
        from pydantic_ai.messages import (
            PartDeltaEvent,
            PartStartEvent,
            TextPart,
            TextPartDelta,
            ThinkingPart,
            ThinkingPartDelta,
        )

        request = await self._wire_request(auth, request)
        model, messages, settings, params = self._prepare(request)
        attempt = 0
        while True:
            emitted = False
            splitter = _ThinkSplitter()
            try:
                async with contextlib.AsyncExitStack() as stack:
                    # opening the stream may already wait for the first chunk: guard it too
                    stream = await self._idle(
                        stack.enter_async_context(
                            direct.model_request_stream(
                                model,
                                messages,
                                model_settings=settings,
                                model_request_parameters=params,
                            )
                        )
                    )
                    iterator = stream.__aiter__()
                    while True:
                        try:
                            event = await self._idle(anext(iterator))
                        except StopAsyncIteration:
                            break
                        text = reasoning = ""
                        if isinstance(event, PartStartEvent):
                            if isinstance(event.part, TextPart):
                                text = event.part.content
                            elif isinstance(event.part, ThinkingPart):
                                reasoning = event.part.content
                        elif isinstance(event, PartDeltaEvent):
                            if isinstance(event.delta, TextPartDelta):
                                text = event.delta.content_delta or ""
                            elif isinstance(event.delta, ThinkingPartDelta):
                                reasoning = event.delta.content_delta or ""
                        if text:
                            visible, leaked = splitter.feed(text)
                            reasoning += leaked
                            text = visible
                        if text or reasoning:
                            emitted = True
                            yield LLMStreamDelta(text=text, reasoning=reasoning)
                    final = self._to_llm_response(stream.get())
                tail_text, tail_reasoning = splitter.flush()
                if tail_text or tail_reasoning:
                    yield LLMStreamDelta(text=tail_text, reasoning=tail_reasoning)
                break
            except Exception as exc:
                # Never retry after partial output: the consumer already saw tokens.
                if emitted or not self._should_retry(exc, attempt):
                    raise
                await self._sleep(self._backoff(attempt, exc))
                attempt += 1
        for call in final.tool_calls:
            yield LLMStreamDelta(tool_call=call)
        yield LLMStreamDelta(finish_reason=final.finish_reason, usage=final.usage)

    # -- internals -----------------------------------------------------------------------

    async def _hydrate_images(
        self, auth: AuthContext, images: Sequence[ImagePart]
    ) -> tuple[tuple[ImagePart, ...], list[str]]:
        return await hydrate_images(self._artifacts, auth, images)

    async def _wire_request(self, auth: AuthContext, request: LLMRequest) -> LLMRequest:
        messages = await prepare_wire_images(
            request.messages,
            auth=auth,
            store=self._artifacts,
            supports_vision=self.supports_vision,
        )
        return _with_messages(request, messages)

    async def _idle(self, awaitable: Awaitable[Any]) -> Any:
        """Await one stream step, failing if the provider sends nothing for too long."""
        if self._idle_timeout is None:
            return await awaitable
        try:
            async with asyncio.timeout(self._idle_timeout):
                return await awaitable
        except TimeoutError as exc:
            raise LLMStreamIdleTimeout(
                f"no data from the model for {self._idle_timeout:g}s (stream stalled)"
            ) from exc

    def _should_retry(self, exc: Exception, attempt: int) -> bool:
        if attempt >= self._max_retries:
            return False
        return self._classifier.classify(exc).retryable

    def _backoff(self, attempt: int, exc: BaseException | None = None) -> float:
        if exc is not None:
            hint = self._classifier.classify(exc).retry_after_seconds
            if hint is not None:
                return min(hint, MAX_RETRY_AFTER_SECONDS)
        base = min(self._backoff_max, self._backoff_base * (2**attempt))
        return base * (0.5 + random.random() / 2)  # full jitter in [base/2, base]

    def _prepare(self, request: LLMRequest) -> tuple[Any, list[Any], dict[str, Any], Any]:
        from pydantic_ai.models import ModelRequestParameters
        from pydantic_ai.tools import ToolDefinition as PaiToolDefinition

        model = self._model
        if request.model and self._model_factory is not None:
            model = self._model_factory(request.model)
        settings = dict(self._settings)
        if request.temperature is not None:
            settings["temperature"] = request.temperature
        if request.max_tokens is not None:
            settings["max_tokens"] = request.max_tokens
        if request.reasoning_effort is not None:
            # unified setting (mapped per provider by PydanticAI) + the explicit
            # OpenAI-compatible ``reasoning_effort`` body field LiteLLM / vLLM / OpenRouter read
            settings["thinking"] = request.reasoning_effort
            settings["openai_reasoning_effort"] = request.reasoning_effort
        tools = []
        if request.allow_tool_calls:
            for tool in request.tools:
                name, description, schema = _tool_spec(tool)
                tools.append(
                    PaiToolDefinition(
                        name=name, description=description, parameters_json_schema=schema
                    )
                )
        # PydanticAI raises ``UserError`` for ``tool_choice="required"`` (or a forced tool)
        # without any function tools, so only "auto"/"none" survive an empty tool list.
        if request.tool_choice is not None and (tools or request.tool_choice in ("auto", "none")):
            settings["tool_choice"] = request.tool_choice
        params = ModelRequestParameters(function_tools=tools, allow_text_output=True)
        return model, to_pydantic_ai_messages(request.messages), settings, params

    @staticmethod
    def _to_llm_response(response: Any) -> LLMResponse:
        from pydantic_ai.messages import TextPart, ThinkingPart, ToolCallPart

        text: list[str] = []
        reasoning: list[str] = []
        calls: list[ToolCallRecord] = []
        for part in response.parts:
            if isinstance(part, TextPart):
                text.append(part.content)
            elif isinstance(part, ThinkingPart):
                reasoning.append(part.content)
            elif isinstance(part, ToolCallPart):
                calls.append(
                    ToolCallRecord(
                        tool_call_id=part.tool_call_id,
                        tool_name=part.tool_name,
                        arguments=_parse_args(part.args),
                    )
                )
        raw_finish = str(response.finish_reason)
        truncated = raw_finish == "length"
        if truncated:
            # NEVER mask truncation as TOOL_CALLS: the arguments may be cut off mid-JSON.
            finish = FinishReason.LENGTH
        elif calls:
            finish = FinishReason.TOOL_CALLS
        else:
            finish = {
                "error": FinishReason.ERROR,
                "content_filter": FinishReason.ERROR,
            }.get(raw_finish, FinishReason.STOP)
        usage = response.usage
        return LLMResponse(
            content=strip_think("".join(text)),
            finish_reason=finish,
            tool_calls=tuple(calls),
            reasoning="".join(reasoning),
            usage=LLMUsage(
                prompt_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                completion_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                cached_prompt_tokens=int(getattr(usage, "cache_read_tokens", 0) or 0),
            ),
            truncated_by_length=truncated,
        )


def to_pydantic_ai_messages(messages: Sequence[LLMMessage]) -> list[Any]:
    """Convert provider-neutral messages into PydanticAI ``ModelMessage`` objects.

    Messages are first sanitized for the wire (surrogates, role alternation, trailing
    prefill, tool-call ids) and leaked ``<think>`` blocks are stripped from assistant
    history. Consecutive system/user/tool messages are grouped into one
    ``ModelRequest``; each assistant message becomes a ``ModelResponse``.

    Images (already hydrated: ``data`` set) are emitted image-first on user prompts, and
    tool-result images are hoisted into a ``UserPromptPart`` placed right after the run of
    tool returns, so no provider ever sees an image on ``role: "tool"``.
    """
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        SystemPromptPart,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )

    from agent_harness.application.resilience import EMPTY_CONTENT_PLACEHOLDER

    cleaned = sanitize_wire_messages(
        LLMMessage(m.role, strip_think(m.content), m.tool_calls, m.tool_call_id, m.name)
        if m.role is MessageRole.ASSISTANT
        else m
        for m in messages
    )
    out: list[Any] = []
    pending: list[Any] = []
    names: dict[str, str] = {}
    hoisted: list[Any] = []

    def release_hoisted() -> None:
        if hoisted:
            pending.append(UserPromptPart(content=[TOOL_IMAGES_HEADER, *hoisted]))
            hoisted.clear()

    def flush() -> None:
        release_hoisted()
        if pending:
            out.append(ModelRequest(parts=list(pending)))
            pending.clear()

    for msg in cleaned:
        if msg.role is not MessageRole.TOOL:
            release_hoisted()
        if msg.role is MessageRole.SYSTEM:
            pending.append(SystemPromptPart(content=msg.content))
        elif msg.role is MessageRole.USER:
            binaries = _binary_parts(msg.images)
            if not binaries:
                pending.append(UserPromptPart(content=msg.content))
                continue
            text = "" if msg.content == EMPTY_CONTENT_PLACEHOLDER else msg.content
            notes = [n for n in (img.scale_note() for img in msg.images if img.data) if n]
            body = "\n".join([*notes, text.strip() or SEE_ATTACHED_IMAGE])
            pending.append(UserPromptPart(content=[*binaries, body]))
        elif msg.role is MessageRole.TOOL:
            call_id = msg.tool_call_id or ""
            pending.append(
                ToolReturnPart(
                    tool_name=msg.name or names.get(call_id, "tool"),
                    content=msg.content,
                    tool_call_id=call_id,
                )
            )
            for img in msg.images:
                if not img.data:
                    continue
                hoisted.extend(_binary_parts([img]))
                if note := img.scale_note():
                    hoisted.append(note)
        else:
            flush()
            parts: list[Any] = []
            if msg.content:
                parts.append(TextPart(content=msg.content))
            for call in msg.tool_calls:
                names[call.tool_call_id] = call.tool_name
                parts.append(
                    ToolCallPart(
                        tool_name=call.tool_name,
                        args=_replay_args(call.arguments),
                        tool_call_id=call.tool_call_id,
                    )
                )
            out.append(ModelResponse(parts=parts or [TextPart(content="")]))
    flush()
    return out


# =============================================================================================
# Mock LLM
# =============================================================================================


@dataclass(frozen=True, slots=True)
class MockTurn:
    """One scripted model response."""

    text: str = ""
    reasoning: str = ""
    tool_calls: tuple[ToolCallRecord, ...] = ()
    finish_reason: FinishReason | None = None

    def resolved_finish(self) -> FinishReason:
        if self.finish_reason is not None:
            return self.finish_reason
        return FinishReason.TOOL_CALLS if self.tool_calls else FinishReason.STOP


MockRule = Callable[[LLMRequest], MockTurn | None]

COMPACTION_SECTIONS = (
    "Goal",
    "Constraints",
    "Progress",
    "Key Decisions",
    "Active Artifacts",
    "Next Steps",
)

_CHART_WORDS = ("chart", "plot", "graph", "圖表", "圖")
_SEARCH_WORDS = ("search", "policy", "tkms", "knowledge", "搜尋", "查詢")
_AGENT_KEYWORDS = {
    "finance_agent": ("finance", "revenue", "budget", "財務", "營收"),
    "hr_agent": ("hr", "headcount", "leave", "人資", "人力"),
    "ops_agent": ("ops", "incident", "uptime", "維運"),
}
_MEMORY_WORDS = ("remember", "記住")


def _tool_names(request: LLMRequest) -> set[str]:
    names: set[str] = set()
    for tool in request.tools:
        try:
            names.add(_tool_spec(tool)[0])
        except ValueError:
            continue
    return names


def _without_directives(request: LLMRequest) -> LLMRequest:
    """The request minus the tail-only ``TurnPlan.turn_directives`` block."""
    if not any(DIRECTIVES_OPEN in m.content for m in request.messages):
        return request
    messages: list[LLMMessage] = []
    for m in request.messages:
        if m.role is MessageRole.USER and DIRECTIVES_OPEN in m.content:
            stripped = strip_directives(m.content)
            if not stripped:
                continue
            m = replace(m, content=stripped)
        messages.append(m)
    return replace(request, messages=tuple(messages))


def _describe_images(images: Sequence[ImagePart], source: str) -> str:
    items = []
    for img in images:
        dims = f" {img.orig_width}x{img.orig_height}" if img.orig_width else ""
        loaded = f", {len(img.data)} bytes loaded" if img.data else ""
        items.append(f"{img.filename or img.label}{dims} ({img.media_type}{loaded})")
    return f"Mock vision: I can see {len(images)} {source} image(s): " + "; ".join(items)


def _last(request: LLMRequest, role: MessageRole) -> LLMMessage | None:
    return next((m for m in reversed(request.messages) if m.role is role), None)


def _sample_chart(title: str) -> dict[str, Any]:
    return {
        "title": {"text": title},
        "data": [
            {"quarter": "Q1", "revenue": 120},
            {"quarter": "Q2", "revenue": 135},
            {"quarter": "Q3", "revenue": 150},
            {"quarter": "Q4", "revenue": 171},
        ],
        "series": [{"type": "bar", "xKey": "quarter", "yKey": "revenue"}],
    }


class MockLLMAdapter:
    """Deterministic ``LLMEnginePort`` for CI and load tests.

    Resolution order per call: (1) the next scripted :class:`MockTurn`, if any;
    (2) user ``rules`` (first non-``None`` wins); (3) built-in rules:

    * the request disallows tools (compaction) -> structured summary sections;
    * the last message is a tool result -> final answer summarising it (and an
      ``ag-chart`` block when the tool output contains chart JSON);
    * "chart" + ``exec`` tool -> ``exec`` call producing ag-chart JSON; without
      ``exec`` -> an inline fenced ``ag-chart`` JSON answer;
    * domain keywords + ``call_agent`` tool -> ``call_agent`` call;
    * "remember" + ``update_memory`` -> memory update; search words +
      ``search_tkms`` -> KB search;
    * the last user message carries images -> a deterministic "mock vision" answer
      listing them (names, sizes and — with an ``artifact_store`` — the hydrated byte
      counts), so multimodal flows are verifiable in ``LLM_MODE=mock``;
    * otherwise an echo answer.

    Built-in behaviour is a pure function of the request (ids are content hashes),
    so it is safe and reproducible under heavy concurrency.
    """

    def __init__(
        self,
        *,
        script: Sequence[MockTurn] = (),
        rules: Sequence[MockRule] = (),
        context_window: int = 32_000,
        chunk_chars: int = 16,
        delay_seconds: float = 0.0,
        record_requests: bool = False,
        artifact_store: ArtifactStorePort | None = None,
        supports_vision: bool = True,
    ) -> None:
        if chunk_chars <= 0:
            raise ValueError("chunk_chars must be > 0")
        self._artifacts = artifact_store
        self.supports_vision = supports_vision
        self._script: deque[MockTurn] = deque(script)
        self._rules = tuple(rules)
        self._context_window = context_window
        self._chunk = chunk_chars
        self._delay = delay_seconds
        self._record = record_requests
        self.requests: list[LLMRequest] = []
        self.call_count = 0

    # -- LLMEnginePort -------------------------------------------------------------------

    @property
    def context_window(self) -> int:
        return self._context_window

    def count_tokens(self, request: LLMRequest) -> int:
        return estimate_request_tokens(request)

    def enqueue(self, *turns: MockTurn) -> None:
        self._script.extend(turns)

    async def complete(self, auth: AuthContext, request: LLMRequest) -> LLMResponse:
        require_auth(auth)
        request = await self._wire_request(auth, request)
        turn = self._next_turn(request)
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._response(request, turn)

    async def stream(self, auth: AuthContext, request: LLMRequest) -> AsyncIterator[LLMStreamDelta]:
        require_auth(auth)
        request = await self._wire_request(auth, request)
        turn = self._next_turn(request)
        for chunk in self._chunks(turn.reasoning):
            await self._pause()
            yield LLMStreamDelta(reasoning=chunk)
        for chunk in self._chunks(turn.text):
            await self._pause()
            yield LLMStreamDelta(text=chunk)
        for call in turn.tool_calls:
            yield LLMStreamDelta(tool_call=call)
        yield LLMStreamDelta(
            finish_reason=turn.resolved_finish(), usage=self._response(request, turn).usage
        )

    # -- internals -----------------------------------------------------------------------

    async def _wire_request(self, auth: AuthContext, request: LLMRequest) -> LLMRequest:
        """Same wire-time image handling as the real adapter (only when configured)."""
        if self._artifacts is None and self.supports_vision:
            return request
        messages = await prepare_wire_images(
            request.messages,
            auth=auth,
            store=self._artifacts,
            supports_vision=self.supports_vision,
        )
        return _with_messages(request, messages)

    async def _pause(self) -> None:
        if self._delay:
            await asyncio.sleep(self._delay)

    def _chunks(self, text: str) -> list[str]:
        return [text[i : i + self._chunk] for i in range(0, len(text), self._chunk)]

    def _response(self, request: LLMRequest, turn: MockTurn) -> LLMResponse:
        return LLMResponse(
            content=turn.text,
            finish_reason=turn.resolved_finish(),
            tool_calls=turn.tool_calls,
            reasoning=turn.reasoning,
            usage=LLMUsage(
                prompt_tokens=estimate_request_tokens(request),
                completion_tokens=estimate_tokens_for_text(turn.text + turn.reasoning),
            ),
        )

    def _next_turn(self, request: LLMRequest) -> MockTurn:
        self.call_count += 1
        if self._record:
            self.requests.append(request)
        no_tools = request.tool_choice == "none"
        if self._script:
            turn = self._script.popleft()
            if (not request.allow_tool_calls or no_tools) and turn.tool_calls:
                turn = MockTurn(text=turn.text, reasoning=turn.reasoning)
            return turn
        view = _without_directives(request)  # rules see the conversation, not the tail hints
        for rule in self._rules:
            turn = rule(view)
            if turn is not None:
                return self._honour_tool_choice(view, turn)
        return self._honour_tool_choice(view, self._builtin(view))

    @staticmethod
    def _honour_tool_choice(request: LLMRequest, turn: MockTurn) -> MockTurn:
        """Like a real provider: ``tool_choice="none"`` yields text, never tool calls."""
        if request.tool_choice != "none" or not turn.tool_calls:
            return turn
        if turn.text.strip():
            return MockTurn(text=turn.text, reasoning=turn.reasoning)
        user = _last(request, MessageRole.USER)
        question = user.content if user else ""
        return MockTurn(
            text=f"Mock answer: {question}" if question else "Hello! How can I help?",
            reasoning="Answering directly (tools disabled for this step).",
        )

    @staticmethod
    def _call_id(request: LLMRequest, name: str) -> str:
        digest = hashlib.sha256()
        for msg in request.messages:
            digest.update(msg.role.value.encode())
            digest.update(msg.content.encode())
        digest.update(name.encode())
        return f"call_{digest.hexdigest()[:16]}"

    def _builtin(self, request: LLMRequest) -> MockTurn:
        user = _last(request, MessageRole.USER)
        question = user.content if user else ""
        lowered = question.lower()
        last = request.messages[-1] if request.messages else None

        if not request.allow_tool_calls:
            body = "\n".join(f"## {s}\n- {question[:200] or 'n/a'}" for s in COMPACTION_SECTIONS)
            return MockTurn(text=body, reasoning="Summarising the conversation.")

        if last is not None and last.role is MessageRole.TOOL:
            text = f"Based on the {last.name or 'tool'} result: {last.content[:300]}"
            if "series" in last.content and "{" in last.content:
                text += f"\n\n```ag-chart\n{last.content.strip()}\n```"
            if last.images:
                text += f"\n\n{_describe_images(last.images, 'tool')}"
            return MockTurn(text=text, reasoning="The tool returned; composing the answer.")

        tools = _tool_names(request)

        def call(name: str, **arguments: Any) -> MockTurn:
            record = ToolCallRecord(self._call_id(request, name), name, arguments)
            return MockTurn(reasoning=f"I should call {name}.", tool_calls=(record,))

        if any(w in lowered for w in _CHART_WORDS):
            chart = _sample_chart(question[:60] or "Chart")
            if "exec" in tools:
                code = f"import json\nprint(json.dumps({chart!r}))\n"
                return call("exec", code=code, language="python")
            return MockTurn(
                text=f"Here is the chart:\n\n```ag-chart\n{json.dumps(chart)}\n```",
                reasoning="Rendering an ag-chart specification.",
            )
        if "call_agent" in tools:
            for agent, words in _AGENT_KEYWORDS.items():
                if any(w in lowered for w in words):
                    return call("call_agent", agent_name=agent, query=question)
        if "update_memory" in tools and any(w in lowered for w in _MEMORY_WORDS):
            return call("update_memory", action="add", content=question[:500])
        if "search_tkms" in tools and any(w in lowered for w in _SEARCH_WORDS):
            return call("search_tkms", query=question[:500])
        if user is not None and user.images:
            return MockTurn(
                text=_describe_images(user.images, "user"),
                reasoning="Looking at the attached image(s).",
            )
        return MockTurn(
            text=f"Mock answer: {question}" if question else "Hello! How can I help?",
            reasoning="Answering directly.",
        )
