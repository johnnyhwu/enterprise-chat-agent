"""Value objects for sandbox, A2A, ingestion, guardrail and task-runtime ports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from agent_harness.domain.artifact import EvidenceItem, PresignedTicket


@dataclass(frozen=True, slots=True)
class SandboxRequest:
    session_id: str
    branch_id: str
    code: str
    language: str = "python"
    input_tickets: tuple[PresignedTicket, ...] = ()  # short-lived GET URLs only
    output_tickets: tuple[PresignedTicket, ...] = ()  # short-lived PUT URLs only
    timeout_seconds: float = 60.0
    node_id: str | None = None


@dataclass(frozen=True, slots=True)
class SandboxResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    produced_object_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class A2ARequest:
    agent_name: str
    query: str
    session_id: str
    turn_id: str
    request_id: str
    upload_ticket: PresignedTicket | None = None
    #: per-agent scoped pass-through metadata (``TurnPlan.a2a_metadata[agent_name]``)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class A2AResult:
    agent_name: str
    request_id: str
    content: str
    evidences: tuple[EvidenceItem, ...] = ()
    artifact_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class IngestionJob:
    job_id: str
    artifact_id: str
    session_id: str
    branch_id: str
    source_ticket: PresignedTicket
    output_tickets: tuple[PresignedTicket, ...] = ()


class GuardrailAction(StrEnum):
    ALLOW = "allow"
    BLOCK = "block"
    REDACT = "redact"


@dataclass(frozen=True, slots=True)
class GuardrailVerdict:
    action: GuardrailAction
    reason: str = ""
    redacted_text: str | None = None

    @property
    def blocked(self) -> bool:
        return self.action is GuardrailAction.BLOCK


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class TaskHandle:
    task_id: str
    task_name: str
    status: TaskStatus = TaskStatus.PENDING
    payload: Mapping[str, Any] = field(default_factory=dict)
