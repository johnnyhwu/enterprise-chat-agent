"""ask_user: pause the turn and push a structured prompt to the UI (spec §7.1)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent_harness.domain.errors import ValidationError
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.tools.base import BuiltinTool, ToolContext, ToolOutput, req_str, schema

MAX_OPTIONS = 10
AWAITING_USER_MESSAGE = "[Waiting for the user's answer]"


class HitlTools:
    def __init__(self, bus: RealtimeBusPort) -> None:
        self._bus = bus

    async def ask_user(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        question = req_str(args, "question", max_len=4_000)
        options = args.get("options", [])
        if not isinstance(options, list) or len(options) > MAX_OPTIONS:
            raise ValidationError(f"'options' must be a list of at most {MAX_OPTIONS} strings")
        if not all(isinstance(o, str) and o.strip() for o in options):
            raise ValidationError("every option must be a non-empty string")
        allow_free_text = args.get("allow_free_text", not options)
        if not isinstance(allow_free_text, bool):
            raise ValidationError("'allow_free_text' must be a boolean")
        prompt = {
            "question": question,
            "options": list(options),
            "allow_free_text": allow_free_text,
            "tool_call_id": ctx.tool_call_id,
        }
        await self._bus.append_stream_event(
            ctx.auth,
            StreamEvent(
                event_type=StreamEventType.HITL_PROMPT,
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                payload=prompt,
            ),
        )
        return ToolOutput(content=AWAITING_USER_MESSAGE, metadata={"hitl": prompt}, suspend=True)

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "ask_user",
                    "Pause and ask the user a question, optionally with clickable options. "
                    "The turn resumes when the user answers.",
                    schema(
                        {
                            "question": {"type": "string"},
                            "options": {"type": "array", "items": {"type": "string"}},
                            "allow_free_text": {"type": "boolean"},
                        },
                        ["question"],
                    ),
                ),
                self.ask_user,
            )
        ]
