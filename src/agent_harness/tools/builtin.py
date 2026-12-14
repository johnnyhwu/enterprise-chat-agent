"""The 11 core built-in tools (spec §7.1) wired to their ports.

Usage at a composition root::

    tools = builtin_tools(artifacts=..., sandbox=..., sessions=..., skills=..., bus=...)
    registry.register_builtin(tools)
    # or, through the plugin system:
    manifest, handlers, parallel = builtin_plugin(...)
    plugin_loader.load(manifest, handlers, parallel_safe=parallel)
"""

from __future__ import annotations

from agent_harness.domain.skill import PluginManifest
from agent_harness.ports.execution import SandboxPort
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import ArtifactStorePort, SessionStorePort, SkillRegistryPort
from agent_harness.tools.base import BuiltinTool, ToolHandler
from agent_harness.tools.filesystem import FilesystemTools
from agent_harness.tools.hitl import HitlTools
from agent_harness.tools.sandbox import SandboxTools
from agent_harness.tools.search import SearchTools
from agent_harness.tools.sessions import SessionTools
from agent_harness.tools.skills import SkillTools

BUILTIN_TOOL_NAMES: tuple[str, ...] = (
    "read_file",
    "write_file",
    "apply_patch",
    "list_files",
    "grep",
    "exec",
    "list_sessions",
    "search_sessions",
    "read_session",
    "load_skill",
    "ask_user",
)
BUILTIN_PLUGIN_ID = "core-builtins"
BUILTIN_PLUGIN_VERSION = "1.0.0"


def builtin_tools(
    *,
    artifacts: ArtifactStorePort,
    sandbox: SandboxPort,
    sessions: SessionStorePort,
    skills: SkillRegistryPort,
    bus: RealtimeBusPort,
) -> list[BuiltinTool]:
    tools = [
        *FilesystemTools(artifacts).tools(),
        *SearchTools(sandbox, artifacts).tools(),
        *SandboxTools(sandbox, artifacts).tools(),
        *SessionTools(sessions).tools(),
        *SkillTools(skills).tools(),
        *HitlTools(bus).tools(),
    ]
    names = tuple(t.definition.name for t in tools)
    if names != BUILTIN_TOOL_NAMES:  # explicit check: survives python -O
        raise RuntimeError(f"built-in tool set drifted: {names}")
    return tools


def builtin_plugin(
    *,
    artifacts: ArtifactStorePort,
    sandbox: SandboxPort,
    sessions: SessionStorePort,
    skills: SkillRegistryPort,
    bus: RealtimeBusPort,
) -> tuple[PluginManifest, dict[str, ToolHandler], frozenset[str]]:
    """The built-ins packaged as a plugin: (manifest, handlers, parallel-safe names)."""
    tools = builtin_tools(
        artifacts=artifacts, sandbox=sandbox, sessions=sessions, skills=skills, bus=bus
    )
    manifest = PluginManifest(
        plugin_id=BUILTIN_PLUGIN_ID,
        version=BUILTIN_PLUGIN_VERSION,
        tools=tuple(t.definition for t in tools),
    )
    handlers = {t.definition.name: t.handler for t in tools}
    parallel = frozenset(t.definition.name for t in tools if t.parallel_safe)
    return manifest, handlers, parallel
