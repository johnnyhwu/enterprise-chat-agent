"""exec: run Python or a shell command in the offline Landlock sandbox (spec §7.1).

Contract with the ``SandboxPort`` adapter (adapters/outbound/sandbox_http.py):

* inputs are passed as one short-lived GET ``PresignedTicket`` per visible file
  (``issue_scoped_read_url``); the adapter fetches the bytes tenant-checked and
  materialises each file at its virtual path without the leading ``/``;
* every file the command creates or modifies is persisted by the adapter through
  ``ArtifactStorePort.put_bytes`` on ``request.branch_id`` and reported in
  ``SandboxResult.produced_object_keys`` (an object key, or
  ``artifact://{artifact_id}``) — this tool resolves those back to virtual paths;
* stdout/stderr arrive already tail-truncated and spilled by the adapter, so the
  tool output is marked ``spill=False`` to avoid spilling twice.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from agent_harness.domain.artifact import (
    ArtifactRef,
    AttachmentStatus,
    PresignedTicket,
    normalize_virtual_path,
)
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.execution import SandboxRequest
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.execution import SandboxPort
from agent_harness.ports.storage import ArtifactStorePort
from agent_harness.tools.base import (
    BuiltinTool,
    ToolContext,
    ToolOutput,
    TruncationMode,
    error,
    opt_int,
    opt_str,
    opt_str_list,
    req_str,
    schema,
    visible_artifacts,
)

MAX_INPUT_FILES = 200
LANGUAGES = ("python", "bash")
ARTIFACT_KEY_PREFIX = "artifact://"


async def input_tickets(
    artifacts: ArtifactStorePort, ctx: ToolContext, refs: list[ArtifactRef]
) -> tuple[PresignedTicket, ...]:
    tickets: list[PresignedTicket] = []
    for ref in refs:
        ticket = await artifacts.issue_scoped_read_url(ctx.auth, ref.artifact_id)
        if ticket.artifact_id is None:
            ticket = dataclasses.replace(ticket, artifact_id=ref.artifact_id)
        tickets.append(ticket)
    return tuple(tickets)


async def select_inputs(
    artifacts: ArtifactStorePort, ctx: ToolContext, requested: list[str], *, prefix: str = "/"
) -> list[ArtifactRef] | str:
    """Resolve requested paths (or all ready visible files) → refs; str = error message."""
    visible = await visible_artifacts(artifacts, ctx, prefix=prefix)
    if requested:
        refs = []
        for raw in requested:
            path = normalize_virtual_path(raw)
            ref = visible.get(path)
            if ref is None:
                return f"file not found: {path}"
            refs.append(ref)
    else:
        refs = [r for p, r in sorted(visible.items()) if p.startswith(prefix)]
    refs = [r for r in refs if r.ingest_status is AttachmentStatus.READY]
    if len(refs) > MAX_INPUT_FILES:
        return f"too many input files ({len(refs)} > {MAX_INPUT_FILES}); pass 'files' explicitly"
    return refs


class SandboxTools:
    def __init__(self, sandbox: SandboxPort, artifacts: ArtifactStorePort) -> None:
        self._sandbox = sandbox
        self._artifacts = artifacts

    async def exec(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        code = req_str(args, "code", max_len=100_000)
        language = opt_str(args, "language", "python") or "python"
        if language not in LANGUAGES:
            raise ValidationError(f"'language' must be one of {LANGUAGES}")
        timeout = opt_int(args, "timeout_seconds", 60, lo=1, hi=600) or 60
        refs = await select_inputs(self._artifacts, ctx, opt_str_list(args, "files"))
        if isinstance(refs, str):
            return error(refs)
        request = SandboxRequest(
            session_id=ctx.session_id,
            branch_id=ctx.branch_id,
            code=code,
            language=language,
            input_tickets=await input_tickets(self._artifacts, ctx, refs),
            timeout_seconds=float(timeout),
            node_id=ctx.node_id,
        )
        result = await self._sandbox.execute(ctx.auth, request)
        produced = await self._resolve_outputs(ctx, result.produced_object_keys)

        parts = [f"exit_code: {result.exit_code}" + (" (timed out)" if result.timed_out else "")]
        if result.stdout:
            parts.append("--- stdout ---\n" + result.stdout.rstrip("\n"))
        if result.stderr:
            parts.append("--- stderr ---\n" + result.stderr.rstrip("\n"))
        if produced:
            parts.append("--- files created/modified ---\n" + "\n".join(produced))
        return ToolOutput(
            content="\n".join(parts),
            is_error=result.exit_code != 0,
            metadata={
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "produced_files": produced,
                "input_files": [r.virtual_path for r in refs],
            },
            truncation=TruncationMode.TAIL,  # errors live at the end of the output
            spill=False,  # the sandbox adapter already spilled the full log
        )

    async def _resolve_outputs(self, ctx: ToolContext, keys: tuple[str, ...]) -> list[str]:
        if not keys:
            return []
        visible = await visible_artifacts(self._artifacts, ctx)
        by_key = {r.object_key: p for p, r in visible.items() if r.object_key}
        by_id = {r.artifact_id: p for p, r in visible.items()}
        paths: list[str] = []
        for key in keys:
            if key.startswith(ARTIFACT_KEY_PREFIX):
                path = by_id.get(key[len(ARTIFACT_KEY_PREFIX) :])
            else:
                path = by_key.get(key)
            if path is not None and path not in paths:
                paths.append(path)
        return sorted(paths)

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "exec",
                    "Run Python (default) or a bash command in an offline sandbox. Session "
                    "files are available at their workspace path without the leading '/' "
                    "(e.g. uploads/data.csv). Files you create are saved to the workspace.",
                    schema(
                        {
                            "code": {"type": "string"},
                            "language": {"type": "string", "enum": list(LANGUAGES)},
                            "files": {"type": "array", "items": {"type": "string"}},
                            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
                        },
                        ["code"],
                    ),
                ),
                self.exec,
            )
        ]
