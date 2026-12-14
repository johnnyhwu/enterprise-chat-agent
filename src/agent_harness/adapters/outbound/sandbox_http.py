"""``SandboxPort`` adapters bridging to ``services/sandbox-executor`` (spec §2.1 #4, §7.1).

The sandbox holds no storage credentials and no tenant identity. This adapter (running
inside the Main Agent, which does) therefore:

1. resolves every ``input_ticket`` through ``ArtifactStorePort`` with the caller's
   ``AuthContext``; only artifacts of ``auth.user_id`` *in the request's session* are
   accepted, and each is materialised at its virtual path (leading ``/`` stripped);
2. sends ``{command, files, timeout_seconds}`` to ``/v1/exec`` (never ``user_id``);
3. persists every created/modified file back via ``put_bytes`` on the request's branch
   (``produced_object_keys`` = MinIO key, or ``artifact://{id}`` for PG-blob storage);
4. spills truncated output to ``/outputs/exec_<id>.log`` and notes it in stdout.

Policy rejections (HTTP 400/403: blocked command, bad path) are returned as
``SandboxResult(exit_code=126, stderr="[sandbox] rejected: ...")`` so the model can
react; transport failures / 5xx raise :class:`AdapterUnavailableError`.

``grep`` is an extra (non-port) operation with plain-typed results; tools discover it
with ``getattr(sandbox, "grep", None)``.

:class:`HttpSandboxAdapter` talks HTTP via ``httpx.AsyncClient``;
:class:`LocalSandboxAdapter` calls ``sandbox_executor.executor.SandboxExecutor``
in-process (fast tests, single-node dev).
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
from typing import Any

from agent_harness.adapters.outbound._common import AdapterUnavailableError, require_auth
from agent_harness.adapters.outbound.minio_artifact import guess_content_type
from agent_harness.domain.artifact import (
    PresignedTicket,
    TicketMethod,
    is_read_only_virtual_path,
    normalize_virtual_path,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import ArtifactNotFoundError, ValidationError
from agent_harness.domain.execution import SandboxRequest, SandboxResult
from agent_harness.ports.storage import ArtifactStorePort

__all__ = ["HttpSandboxAdapter", "LocalSandboxAdapter", "SandboxRejectedError"]

REJECTED_EXIT_CODE = 126
DEFAULT_MAX_INPUT_BYTES = 64 * 1024 * 1024
MAIN_SCRIPT = "main.py"


class SandboxRejectedError(ValidationError):
    """The sandbox refused the job (blocked command, invalid path, ...)."""


class _SandboxBridge:
    def __init__(
        self,
        artifact_store: ArtifactStorePort,
        *,
        max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES,
        max_output_bytes: int = 51_200,
        max_output_lines: int = 2_000,
        spill_truncated_output: bool = True,
    ) -> None:
        self._store = artifact_store
        self._max_input = max_input_bytes
        self._max_output_bytes = max_output_bytes
        self._max_output_lines = max_output_lines
        self._spill = spill_truncated_output

    # -- transport (implemented by subclasses) --------------------------------------------

    async def _call(self, endpoint: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        raise NotImplementedError

    # -- shared logic --------------------------------------------------------------------

    async def _collect_inputs(
        self, auth: AuthContext, session_id: str, tickets: Sequence[PresignedTicket]
    ) -> dict[str, str]:
        files: dict[str, str] = {}
        total = 0
        user_prefix = f"users/{auth.user_id}/sessions/{session_id}/"
        for ticket in tickets:
            if ticket.method is not TicketMethod.GET or not ticket.artifact_id:
                raise ValidationError("sandbox inputs must be GET tickets with an artifact_id")
            pg_key = f"pg_blob/{ticket.artifact_id}"
            if ticket.object_key != pg_key and not ticket.object_key.startswith(user_prefix):
                raise ArtifactNotFoundError(ticket.artifact_id)
            ref = await self._store.get_ref(auth, ticket.artifact_id)  # tenant-checked
            if ref.session_id != session_id or ref.user_id != auth.user_id:
                raise ArtifactNotFoundError(ticket.artifact_id)
            if ticket.object_key != pg_key and ticket.object_key != ref.object_key:
                raise ArtifactNotFoundError(ticket.artifact_id)
            data = await self._store.get_bytes(auth, ticket.artifact_id)
            total += len(data)
            if total > self._max_input:
                raise ValidationError(f"sandbox inputs exceed {self._max_input} bytes")
            files[ref.virtual_path.lstrip("/")] = base64.b64encode(data).decode("ascii")
        return files

    @staticmethod
    def _rejected(detail: str) -> SandboxResult:
        return SandboxResult(exit_code=REJECTED_EXIT_CODE, stderr=f"[sandbox] rejected: {detail}")

    async def execute(self, auth: AuthContext, request: SandboxRequest) -> SandboxResult:
        require_auth(auth)
        if request.timeout_seconds <= 0:
            raise ValidationError("timeout_seconds must be > 0")
        files = await self._collect_inputs(auth, request.session_id, request.input_tickets)
        language = request.language.lower()
        if language == "python":
            script = MAIN_SCRIPT if MAIN_SCRIPT not in files else f"_main_{new_id()[:8]}.py"
            files[script] = base64.b64encode(request.code.encode("utf-8")).decode("ascii")
            command = f"python {script}"
        elif language in ("bash", "sh", "shell"):
            command = request.code
        else:
            raise ValidationError(f"unsupported sandbox language: {request.language!r}")

        payload = {
            "command": command,
            "files": files,
            "timeout_seconds": request.timeout_seconds,
            "max_output_bytes": self._max_output_bytes,
            "max_output_lines": self._max_output_lines,
        }
        try:
            body = await self._call("/v1/exec", payload)
        except SandboxRejectedError as exc:
            return self._rejected(str(exc))

        # validate EVERY output path before persisting ANY of them: a bad path half-way
        # through must never leave a partial, unreported write-back behind
        accepted: list[tuple[str, bytes]] = []
        rejected: list[str] = []
        for rel, b64 in sorted((body.get("created_files") or {}).items()):
            try:
                path = normalize_virtual_path(str(rel))
            except ValidationError:
                rejected.append(f"{rel} (invalid path)")
                continue
            if is_read_only_virtual_path(path):
                # user uploads are immutable originals: sandbox code cannot replace them
                rejected.append(f"{path} (read-only)")
                continue
            accepted.append((path, _b64decode(b64)))

        produced: list[str] = []
        for path, data in accepted:
            ref = await self._store.put_bytes(
                auth,
                request.session_id,
                request.branch_id,
                path,
                data,
                guess_content_type(path),
                node_id=request.node_id,
            )
            produced.append(ref.object_key or f"artifact://{ref.artifact_id}")

        stdout = str(body.get("stdout", ""))
        full = body.get("full_output_artifact_bytes_b64")
        if body.get("truncated") and full and self._spill:
            log_path = f"/outputs/exec_{new_id()}.log"
            ref = await self._store.put_bytes(
                auth,
                request.session_id,
                request.branch_id,
                log_path,
                _b64decode(full),
                "text/plain",
                node_id=request.node_id,
            )
            produced.append(ref.object_key or f"artifact://{ref.artifact_id}")
            if stdout and not stdout.endswith("\n"):
                stdout += "\n"
            stdout += f"[Output truncated; full output saved to {log_path}]"

        stderr = str(body.get("stderr", ""))
        if rejected:
            if stderr and not stderr.endswith("\n"):
                stderr += "\n"
            stderr += "[sandbox] output not saved: " + ", ".join(rejected)
        return SandboxResult(
            exit_code=int(body.get("exit_code", 1)),
            stdout=stdout,
            stderr=stderr,
            timed_out=bool(body.get("timed_out", False)),
            produced_object_keys=tuple(produced),
        )

    async def grep(
        self,
        auth: AuthContext,
        *,
        session_id: str,
        branch_id: str,
        pattern: str,
        input_tickets: Sequence[PresignedTicket],
        path_glob: str | None = None,
        max_matches: int = 100,
        ignore_case: bool = False,
    ) -> dict[str, Any]:
        """Search the given session files. Returns ``{"matches": [...], "truncated": bool}``
        with virtual paths (leading ``/``)."""
        require_auth(auth)
        del branch_id  # inputs are fully described by the (tenant-checked) tickets
        files = await self._collect_inputs(auth, session_id, input_tickets)
        payload: dict[str, Any] = {
            "pattern": pattern,
            "files": files,
            "max_matches": max_matches,
            "ignore_case": ignore_case,
        }
        if path_glob:
            payload["path_glob"] = path_glob.lstrip("/")
        body = await self._call("/v1/grep", payload)
        matches = [
            {
                "path": "/" + str(m["path"]).lstrip("/"),
                "line_number": int(m["line_number"]),
                "line": str(m["line"]),
            }
            for m in body.get("matches", [])
        ]
        return {"matches": matches, "truncated": bool(body.get("truncated", False))}


def _b64decode(value: Any) -> bytes:
    try:
        return base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AdapterUnavailableError("sandbox returned invalid base64") from exc


class HttpSandboxAdapter(_SandboxBridge):
    """Calls the sandbox pool over HTTP. ``client`` should carry ``base_url`` and timeouts."""

    def __init__(
        self,
        client: Any,
        artifact_store: ArtifactStorePort,
        *,
        shared_token: str | None = None,
        request_timeout_margin_seconds: float = 15.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(artifact_store, **kwargs)
        self._client = client
        self._token = shared_token
        self._margin = request_timeout_margin_seconds

    async def _call(self, endpoint: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        import httpx

        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        timeout = float(payload.get("timeout_seconds", 30.0)) + self._margin
        try:
            response = await self._client.post(
                endpoint, json=dict(payload), headers=headers, timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise AdapterUnavailableError(f"sandbox unreachable: {exc!r}") from exc
        if response.status_code in (400, 403, 422):
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            raise SandboxRejectedError(str(detail))
        if response.status_code >= 400:
            raise AdapterUnavailableError(f"sandbox error HTTP {response.status_code}")
        return response.json()


class LocalSandboxAdapter(_SandboxBridge):
    """In-process ``SandboxExecutor`` (requires the ``sandbox-executor`` package)."""

    def __init__(self, artifact_store: ArtifactStorePort, executor: Any = None, **kwargs: Any):
        super().__init__(artifact_store, **kwargs)
        if executor is None:
            from sandbox_executor.executor import SandboxExecutor

            executor = SandboxExecutor()
        self._executor = executor

    async def _call(self, endpoint: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        from pydantic import ValidationError as PydanticValidationError
        from sandbox_executor.executor import SandboxError
        from sandbox_executor.models import ExecRequest, GrepRequest

        try:
            if endpoint == "/v1/exec":
                result = await self._executor.execute(ExecRequest(**payload))
            elif endpoint == "/v1/grep":
                result = await self._executor.grep(GrepRequest(**payload))
            else:  # pragma: no cover - programming error
                raise ValueError(endpoint)
        except PydanticValidationError as exc:
            raise SandboxRejectedError(str(exc)) from exc
        except SandboxError as exc:
            if exc.status_code in (400, 403):
                raise SandboxRejectedError(str(exc)) from exc
            raise AdapterUnavailableError(str(exc)) from exc
        return result.model_dump(mode="json")
