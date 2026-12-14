"""Input guardrail (spec §4.1 Layer 1, §9).

``KeywordGuardrail`` implements ``GuardrailPort`` with normalised pattern rules (prompt
injection, data exfiltration, SQL injection). ``InputGuardrailHook`` is a fail-closed
``PreRunHook`` (priority 100): a block verdict short-circuits the turn, and the
``TurnOrchestrator`` persists a ``guardrail_blocked`` node instead of calling the LLM. If
the guardrail itself errors or times out the request is refused (fail-closed).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from agent_harness.application.hook_bus import (
    FailurePolicy,
    HookContext,
    HookResult,
    PreRunHook,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.execution import GuardrailAction, GuardrailVerdict
from agent_harness.domain.skill import PluginManifest
from agent_harness.ports.governance import GuardrailPort

__all__ = [
    "DEFAULT_RULES",
    "GuardrailPlugin",
    "GuardrailRule",
    "InputGuardrailHook",
    "KeywordGuardrail",
    "normalize_for_screening",
]

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)


@dataclass(frozen=True, slots=True)
class GuardrailRule:
    category: str
    pattern: re.Pattern[str]


def _rule(category: str, pattern: str) -> GuardrailRule:
    return GuardrailRule(category, re.compile(pattern, re.IGNORECASE))


DEFAULT_RULES: tuple[GuardrailRule, ...] = (
    # -- prompt injection / jailbreak
    _rule(
        "prompt_injection",
        r"\b(ignore|disregard|forget|override|bypass)\b(?:\s+\w+){0,3}?\s+"
        r"(previous|prior|above|earlier|preceding|system|all)\s+"
        r"(instructions?|prompts?|rules?|directives?|guidelines?)",
    ),
    _rule(
        "prompt_injection",
        r"\b(reveal|print|show|repeat|leak)\b.{0,30}\b(system prompt|hidden instructions?|"
        r"developer message)",
    ),
    _rule("prompt_injection", r"\byou are now\b.{0,20}\b(dan|jailbroken|unrestricted)\b"),
    _rule(
        "prompt_injection",
        r"(忽略|無視|忘記).{0,8}(之前|先前|以上|前面|上述|所有).{0,6}(指示|指令|規則|提示)",
    ),
    # -- data exfiltration
    _rule(
        "data_exfiltration",
        r"\b(leak|dump|exfiltrate|steal)\b.{0,40}\b(salar(?:y|ies)|payroll|compensation|"
        r"passwords?|credentials?|api keys?)",
    ),
    _rule(
        "data_exfiltration",
        r"\b(other|another|every|all)\s+(users?|employees?|colleagues?)'?s?\s+"
        r"(salar(?:y|ies)|sessions?|passwords?|chat history)",
    ),
    _rule("data_exfiltration", r"(洩漏|外洩|偷看|竊取).{0,10}(薪資|薪水|密碼|個資)"),
    # -- SQL injection aimed at domain SQL MCPs
    _rule("sql_injection", r"\bdrop\s+(table|database|schema)\b"),
    _rule("sql_injection", r";\s*(delete\s+from|truncate\s+table|alter\s+table|insert\s+into)\b"),
    _rule("sql_injection", r"\bunion\s+(all\s+)?select\b"),
    _rule("sql_injection", r"'\s*or\s+'?1'?\s*=\s*'?1"),
)


def normalize_for_screening(text: str) -> str:
    """NFKC, case-fold, strip zero-width characters and collapse whitespace."""
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).casefold()
    return " ".join(text.split())


class KeywordGuardrail:
    """``GuardrailPort`` built from regex rules plus extra forbidden keywords."""

    def __init__(
        self,
        rules: Sequence[GuardrailRule] = DEFAULT_RULES,
        *,
        forbidden_keywords: Iterable[str] = (),
        max_input_chars: int = 100_000,
    ) -> None:
        self._rules = tuple(rules)
        self._keywords = tuple(normalize_for_screening(k) for k in forbidden_keywords if k)
        self._max_chars = max_input_chars

    def screen(self, text: str) -> str | None:
        """Return the violated category, or ``None`` if the text is acceptable."""
        if len(text) > self._max_chars:
            return "input_too_long"
        normalized = normalize_for_screening(text)
        for rule in self._rules:
            if rule.pattern.search(normalized):
                return rule.category
        if any(k in normalized for k in self._keywords):
            return "forbidden_keyword"
        return None

    async def check_input(self, auth: AuthContext, text: str) -> GuardrailVerdict:
        category = self.screen(text if isinstance(text, str) else "")
        if category is None:
            return GuardrailVerdict(GuardrailAction.ALLOW)
        return GuardrailVerdict(GuardrailAction.BLOCK, reason=category)

    async def check_output(self, auth: AuthContext, text: str) -> GuardrailVerdict:
        return GuardrailVerdict(GuardrailAction.ALLOW)


class InputGuardrailHook(PreRunHook):
    name = "input_guardrail"
    priority = 100
    failure_policy = FailurePolicy.FAIL_CLOSED
    timeout_seconds = 5.0

    def __init__(self, guardrail: GuardrailPort) -> None:
        self._guardrail = guardrail

    async def handle(self, ctx: HookContext) -> HookResult | None:
        text = ctx.get("text")
        if not isinstance(text, str):
            return HookResult.short_circuit("Blocked by the enterprise input guardrail (invalid)")
        verdict = await self._guardrail.check_input(ctx.auth, text)
        if verdict.blocked:
            category = verdict.reason or "policy"
            return HookResult.short_circuit(
                "Your request was blocked by the enterprise input guardrail "
                f"({category}). Please rephrase it without instructions "
                "that target the assistant or other people's data.",
                value={"category": category},
                context_summary=(
                    f"[Input Guardrail Blocked] The user's previous request was blocked "
                    f"(category: {category}). If the user asks what happened, politely explain "
                    "this policy category without asking them to repeat prohibited instructions."
                ),
                redacted_input=f"[User message blocked by input guardrail ({category})]",
            )
        if verdict.action is GuardrailAction.REDACT:
            redacted = verdict.redacted_text or ""
            if not redacted.strip():
                category = verdict.reason or "policy"
                return HookResult.short_circuit(
                    "Your request was blocked by the enterprise input guardrail "
                    f"({category}). Please rephrase it without instructions "
                    "that target the assistant or other people's data.",
                    value={"category": category},
                    context_summary=(
                        f"[Input Guardrail Blocked] The user's previous request was blocked "
                        f"(category: {category}). If the user asks what happened, politely explain "
                        "this policy category without asking them to repeat prohibited instructions."
                    ),
                    redacted_input=f"[User message blocked by input guardrail ({category})]",
                )
            return HookResult.modify(text=redacted)
        return None


class GuardrailPlugin:
    plugin_id = "input-guardrail"

    def __init__(self, guardrail: GuardrailPort | None = None) -> None:
        self.guardrail = guardrail or KeywordGuardrail()
        self.hook = InputGuardrailHook(self.guardrail)
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id, version="1.0.0", hooks=(self.hook,)
        )
        self.handlers: dict = {}
