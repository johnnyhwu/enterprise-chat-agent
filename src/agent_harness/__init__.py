"""Enterprise Agent Harness SDK.

``AgentApp`` / ``DefaultEnterprisePlugins`` (and the related plugin helpers) are loaded
lazily so that importing the pure ``agent_harness.domain`` layer never pulls in FastAPI
or any other infrastructure library.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__version__ = "0.4.1"

_LAZY_APP_EXPORTS = frozenset(
    {
        "A2AServerPlugin",
        "AAAPermissionPlugin",
        "AgentApp",
        "AgentKind",
        "DefaultEnterprisePlugins",
        "HarnessPorts",
        "HarnessRuntime",
        "SSOAuthPlugin",
        "SandboxClientPlugin",
        "TelemetryPlugin",
    }
)

__all__ = sorted(_LAZY_APP_EXPORTS | {"__version__"})

if TYPE_CHECKING:  # pragma: no cover
    from agent_harness.app import (  # noqa: F401
        A2AServerPlugin,
        AAAPermissionPlugin,
        AgentApp,
        AgentKind,
        DefaultEnterprisePlugins,
        HarnessPorts,
        HarnessRuntime,
        SandboxClientPlugin,
        SSOAuthPlugin,
        TelemetryPlugin,
    )


def __getattr__(name: str) -> Any:
    if name in _LAZY_APP_EXPORTS:
        from agent_harness import app

        value = getattr(app, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'agent_harness' has no attribute {name!r}")
