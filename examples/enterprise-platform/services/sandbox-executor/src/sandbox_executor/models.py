"""Pydantic v2 request/response contracts for the Sandbox Executor HTTP API.

The sandbox is a stateless, per-request execution pool (see architecture spec §2.1 #4,
§7.1 ``exec`` / ``grep`` tools and §9 defence line 6). Callers (the harness ``SandboxPort``
adapter) ship every input file inline as base64 and receive every created/modified file back
inline, so the sandbox never holds storage credentials or persistent user data.

Note: there is deliberately **no** ``user_id`` field anywhere in these models. Tenant identity
lives in the harness ``AuthContext``; the sandbox only ever sees one job's bytes.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_OUTPUT_BYTES = 51_200  # 50 KB (spec §7.1 dual-limit truncation)
DEFAULT_MAX_OUTPUT_LINES = 2_000
DEFAULT_MAX_GREP_MATCHES = 100
MAX_GREP_MATCHES = 10_000


class IsolationMode(StrEnum):
    """How the job process was confined."""

    LANDLOCK = "landlock"
    EPHEMERAL_SUBPROCESS = "ephemeral_subprocess"


class GrepEngine(StrEnum):
    RIPGREP = "ripgrep"
    PYTHON = "python"


class _StrictModel(BaseModel):
    # Unknown fields are rejected so callers cannot smuggle e.g. ``user_id`` or env overrides.
    model_config = ConfigDict(extra="forbid")


class ExecRequest(_StrictModel):
    command: str = Field(
        min_length=1,
        max_length=100_000,
        description="Shell command executed with bash -c inside the ephemeral workspace.",
    )
    files: dict[str, str] = Field(
        default_factory=dict,
        description="Relative virtual path -> base64-encoded file bytes, materialised before run.",
    )
    timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, gt=0, le=MAX_TIMEOUT_SECONDS)
    max_output_bytes: int = Field(default=DEFAULT_MAX_OUTPUT_BYTES, ge=1, le=10 * 1024 * 1024)
    max_output_lines: int = Field(default=DEFAULT_MAX_OUTPUT_LINES, ge=1, le=1_000_000)


class ExecResponse(_StrictModel):
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool = Field(
        description="True when stdout or stderr was tail-truncated by the dual line/byte limit."
    )
    full_output_artifact_bytes_b64: str | None = Field(
        default=None,
        description="Base64 of the complete (hard-capped) output when truncated, so the harness "
        "can spill it to a session artifact.",
    )
    created_files: dict[str, str] = Field(
        default_factory=dict,
        description="Relative path -> base64 bytes for files created or modified by the command.",
    )
    skipped_files: list[str] = Field(
        default_factory=list,
        description="Created/modified files not returned because a collection limit was hit.",
    )
    timed_out: bool = False
    duration_ms: int
    isolation_mode: IsolationMode


class GrepRequest(_StrictModel):
    pattern: str = Field(min_length=1, max_length=4_096)
    files: dict[str, str] = Field(
        default_factory=dict, description="Relative virtual path -> base64-encoded file bytes."
    )
    path_glob: str | None = Field(
        default=None,
        max_length=1_024,
        description="Optional glob; without '/' it matches the basename (ripgrep -g semantics).",
    )
    max_matches: int = Field(default=DEFAULT_MAX_GREP_MATCHES, ge=1, le=MAX_GREP_MATCHES)
    ignore_case: bool = False


class GrepMatch(_StrictModel):
    path: str
    line_number: int = Field(ge=1)
    line: str


class GrepResponse(_StrictModel):
    matches: list[GrepMatch]
    truncated: bool
    engine: GrepEngine


class HealthResponse(_StrictModel):
    status: str
    isolation_mode: IsolationMode
    landlock_abi: int
    ripgrep_available: bool
