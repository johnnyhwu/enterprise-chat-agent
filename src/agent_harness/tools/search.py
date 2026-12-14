"""grep: regex search over this session's files inside the sandbox (spec §7.1).

``SandboxPort`` has no grep method, so we duck-type an optional adapter method::

    async def grep(auth, *, session_id, branch_id, pattern, input_tickets,
                   path_glob=None, max_matches=100, ignore_case=False) -> dict
    # → {"matches": [{"path", "line_number", "line"}], "truncated": bool}

If the adapter lacks it we fall back to a small Python scanner run through
``SandboxPort.execute`` — still offline and isolated; the parameters are embedded
as a JSON string literal, never interpolated as code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from agent_harness.domain.artifact import normalize_virtual_path
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.execution import SandboxRequest
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.execution import SandboxPort
from agent_harness.ports.storage import ArtifactStorePort
from agent_harness.tools.base import (
    BuiltinTool,
    ToolContext,
    ToolOutput,
    error,
    opt_bool,
    opt_int,
    opt_str,
    req_str,
    schema,
)
from agent_harness.tools.sandbox import input_tickets, select_inputs

MAX_LINE_CHARS = 300

_FALLBACK_SCRIPT = """\
import fnmatch, json, re
P = json.loads({params})
rx = re.compile(P["pattern"], re.IGNORECASE if P["ignore_case"] else 0)
out, truncated = [], False
for rel in P["files"]:
    name = rel.rsplit("/", 1)[-1]
    if P["glob"] and not fnmatch.fnmatch(rel if "/" in P["glob"] else name, P["glob"]):
        continue
    try:
        with open(rel, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        continue
    for i, line in enumerate(lines, 1):
        if rx.search(line):
            if len(out) >= P["max"]:
                truncated = True
                break
            out.append({{"path": "/" + rel, "line_number": i, "line": line[:{max_line}]}})
    if truncated:
        break
print(json.dumps({{"matches": out, "truncated": truncated}}))
"""


class SearchTools:
    def __init__(self, sandbox: SandboxPort, artifacts: ArtifactStorePort) -> None:
        self._sandbox = sandbox
        self._artifacts = artifacts

    async def grep(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        pattern = req_str(args, "pattern", max_len=4_096)
        raw_path = opt_str(args, "path", "/") or "/"
        prefix = "/" if raw_path.strip() in ("", "/") else normalize_virtual_path(raw_path)
        glob = opt_str(args, "glob")
        if glob is not None and (len(glob) > 1_024 or ".." in glob):
            raise ValidationError("invalid 'glob'")
        ignore_case = opt_bool(args, "ignore_case")
        max_matches = opt_int(args, "max_matches", 100, lo=1, hi=1_000) or 100

        refs = await select_inputs(self._artifacts, ctx, [], prefix=prefix)
        if isinstance(refs, str):
            return error(refs)
        refs = [r for r in refs if not r.content_type.startswith("image/")]
        if not refs:
            return ToolOutput(content=f"(no searchable files under {prefix})")
        tickets = await input_tickets(self._artifacts, ctx, refs)

        adapter_grep = getattr(self._sandbox, "grep", None)
        if callable(adapter_grep):
            result = await adapter_grep(
                ctx.auth,
                session_id=ctx.session_id,
                branch_id=ctx.branch_id,
                pattern=pattern,
                input_tickets=tickets,
                path_glob=glob,
                max_matches=max_matches,
                ignore_case=ignore_case,
            )
        else:
            result = await self._fallback(
                ctx, pattern, tickets, refs, glob, max_matches, ignore_case
            )
            if isinstance(result, str):
                return error(result)

        matches = result.get("matches") or []
        if not matches:
            return ToolOutput(content=f"(no matches for {pattern!r} under {prefix})")
        lines = [
            f"{m['path']}:{m['line_number']}: {str(m['line'])[:MAX_LINE_CHARS]}" for m in matches
        ]
        if result.get("truncated"):
            lines.append(f"[stopped after {len(matches)} matches; refine the pattern or path]")
        return ToolOutput(
            content="\n".join(lines),
            metadata={
                "match_count": len(matches),
                "truncated_matches": bool(result.get("truncated")),
            },
        )

    async def _fallback(
        self,
        ctx: ToolContext,
        pattern: str,
        tickets: Any,
        refs: list[Any],
        glob: str | None,
        max_matches: int,
        ignore_case: bool,
    ) -> dict[str, Any] | str:
        params = json.dumps(
            {
                "pattern": pattern,
                "ignore_case": ignore_case,
                "glob": glob,
                "max": max_matches,
                "files": [r.virtual_path.lstrip("/") for r in refs],
            }
        )
        code = _FALLBACK_SCRIPT.format(params=repr(params), max_line=MAX_LINE_CHARS)
        res = await self._sandbox.execute(
            ctx.auth,
            SandboxRequest(
                session_id=ctx.session_id,
                branch_id=ctx.branch_id,
                code=code,
                language="python",
                input_tickets=tickets,
                timeout_seconds=60.0,
            ),
        )
        if res.exit_code != 0:
            reason = (
                res.stderr.strip().splitlines()[-1]
                if res.stderr.strip()
                else f"exit {res.exit_code}"
            )
            return f"grep failed: {reason}"
        try:
            parsed = json.loads(res.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            return "grep failed: unreadable sandbox output"
        return parsed if isinstance(parsed, dict) else "grep failed: unexpected output"

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "grep",
                    "Regex search across this session's files (e.g. search results, parsed "
                    "document pages). Returns path:line: text for each match.",
                    schema(
                        {
                            "pattern": {"type": "string"},
                            "path": {
                                "type": "string",
                                "description": "directory prefix, default /",
                            },
                            "glob": {"type": "string"},
                            "ignore_case": {"type": "boolean"},
                            "max_matches": {"type": "integer", "minimum": 1, "maximum": 1000},
                        },
                        ["pattern"],
                    ),
                ),
                self.grep,
                parallel_safe=True,
            )
        ]
