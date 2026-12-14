"""FastAPI entrypoint for the Sandbox Executor.

Endpoints:
- ``GET  /health``   liveness/readiness + effective isolation mode
- ``POST /v1/exec``  run a command in an ephemeral, network-less workspace
- ``POST /v1/grep``  search the supplied files (ripgrep, or pure-Python fallback)

The service is internal-only (reachable from Main Agent pods via NetworkPolicy). When
``SANDBOX_SHARED_TOKEN`` is set, ``/v1/*`` additionally requires ``Authorization: Bearer <token>``.
"""

from __future__ import annotations

import hmac
import os

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from sandbox_executor.executor import SandboxConfig, SandboxError, SandboxExecutor
from sandbox_executor.models import (
    ExecRequest,
    ExecResponse,
    GrepRequest,
    GrepResponse,
    HealthResponse,
)


def create_app(
    executor: SandboxExecutor | None = None, *, shared_token: str | None = None
) -> FastAPI:
    executor = executor or SandboxExecutor(SandboxConfig.from_env())
    token = shared_token if shared_token is not None else os.environ.get("SANDBOX_SHARED_TOKEN")

    app = FastAPI(title="Sandbox Executor", version="0.1.0")
    app.state.executor = executor

    async def require_token(authorization: str | None = Header(default=None)) -> None:
        if not token:
            return
        expected = f"Bearer {token}"
        if authorization is None or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.exception_handler(SandboxError)
    async def _sandbox_error_handler(_request: Request, exc: SandboxError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc), "error": type(exc).__name__},
        )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            isolation_mode=executor.isolation_mode,
            landlock_abi=executor.landlock_abi,
            ripgrep_available=executor.ripgrep_path is not None,
        )

    @app.post("/v1/exec", response_model=ExecResponse, dependencies=[Depends(require_token)])
    async def exec_command(request: ExecRequest) -> ExecResponse:
        return await executor.execute(request)

    @app.post("/v1/grep", response_model=GrepResponse, dependencies=[Depends(require_token)])
    async def grep(request: GrepRequest) -> GrepResponse:
        return await executor.grep(request)

    return app


def __getattr__(name: str) -> FastAPI:
    # Lazily build the module-level ``app`` (``uvicorn sandbox_executor.app:app``) so importing
    # this module in tests does not probe the environment.
    if name == "app":
        built = create_app()
        globals()["app"] = built
        return built
    raise AttributeError(name)
