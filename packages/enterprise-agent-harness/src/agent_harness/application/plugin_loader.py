"""PluginLoader: wire declarative ``PluginManifest`` packages into the core (spec §4.2).

A plugin bundles tools (definition + handler), hooks, skills and MCP server
configs. Loading is atomic: everything is validated before anything is
registered, so a bad plugin never leaves half its tools behind.

If a manifest sets ``required_aaa_scope``, the whole plugin is invisible to
callers lacking that scope: its tools are filtered out of the registry view and
its hooks become no-ops for such callers (scope-guard wrapper).

A manifest may carry a ``prompt_fragment`` (operating guidance for its tools). It is
rendered into the system prompt only while the plugin is enabled for the turn: not in
``TurnPlan.disabled_plugins``, visible to the caller, and — for a plugin that ships
tools — with at least one of its tools visible after the plan's ``disabled_tools`` and
the narrowed AAA grants are applied. Guidance and tool schema appear and vanish together.
Hooks are registered with the plugin id as their owner, so a ``TurnPlan`` can switch a
plugin's (fail-open) hooks off for one turn.

Python packages can publish plugins through the
``enterprise_agent.plugins`` entry-point group; each entry point may resolve to
a ``PluginManifest``, an object exposing ``manifest`` (+ optional
``handlers`` / ``tool_handlers()``), or a zero-arg factory returning either.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from importlib import metadata as importlib_metadata
from typing import Any

from agent_harness.application.hook_bus import Hook, HookBus, HookContext, HookResult
from agent_harness.application.tool_dispatcher import ToolHandler, ToolRegistry
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.skill import McpServerConfig, PluginManifest, SkillDefinition

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "enterprise_agent.plugins"


@dataclass(frozen=True, slots=True)
class LoadedPlugin:
    manifest: PluginManifest
    tool_names: tuple[str, ...]
    hook_names: tuple[str, ...]
    skills: tuple[SkillDefinition, ...]
    mcp_servers: tuple[McpServerConfig, ...]

    @property
    def plugin_id(self) -> str:
        return self.manifest.plugin_id

    def visible_to(self, auth: AuthContext) -> bool:
        return auth.capabilities.has_scope(self.manifest.required_aaa_scope)


@dataclass(frozen=True, slots=True)
class PluginLoadFailure:
    source: str
    error: str


@dataclass(slots=True)
class EntryPointReport:
    loaded: list[LoadedPlugin] = field(default_factory=list)
    failures: list[PluginLoadFailure] = field(default_factory=list)


def _scope_guard(hook: Hook, scope: str) -> Hook:
    inner = hook

    class ScopeGuardedHook(Hook):
        point = type(inner).point

        async def handle(self, ctx: HookContext) -> HookResult | None:
            if not ctx.auth.capabilities.has_scope(scope):
                return None
            return await inner.handle(ctx)

    guarded = ScopeGuardedHook()
    guarded.name = inner.hook_name
    guarded.priority = inner.priority
    guarded.failure_policy = inner.failure_policy
    guarded.timeout_seconds = inner.timeout_seconds
    return guarded


class PluginLoader:
    def __init__(self, registry: ToolRegistry, hooks: HookBus) -> None:
        self._registry = registry
        self._hooks = hooks
        self._plugins: dict[str, LoadedPlugin] = {}

    # ------------------------------------------------------------------ load / unload
    def load(
        self,
        manifest: PluginManifest,
        handlers: Mapping[str, ToolHandler] | None = None,
        *,
        parallel_safe: Iterable[str] = (),
        tool_grants: Iterable[str] = (),
    ) -> LoadedPlugin:
        """Atomically register a plugin.

        ``tool_grants`` names MCP-style tools that additionally require an AAA tool grant
        (``CapabilitySet.allows_tool``): they are invisible to callers lacking it.
        """
        if not isinstance(manifest, PluginManifest):
            raise ValidationError("load() expects a PluginManifest")
        if not manifest.plugin_id or not manifest.version:
            raise ValidationError("plugin_id and version are required")
        if manifest.plugin_id in self._plugins:
            raise ValidationError(f"plugin {manifest.plugin_id!r} is already loaded")
        handlers = dict(handlers or {})
        parallel = set(parallel_safe)
        grants = set(tool_grants)

        # ---- validate everything first (atomic load)
        names = [t.name for t in manifest.tools]
        if len(names) != len(set(names)):
            raise ValidationError(f"plugin {manifest.plugin_id!r} declares duplicate tools")
        missing = [n for n in names if n not in handlers]
        if missing:
            raise ValidationError(f"plugin {manifest.plugin_id!r} has no handler for {missing}")
        extra = sorted(set(handlers) - set(names))
        if extra:
            raise ValidationError(
                f"plugin {manifest.plugin_id!r} has handlers for undeclared tools {extra}"
            )
        clashes = [n for n in names if self._registry.get(n) is not None]
        if clashes:
            raise ValidationError(f"tool name clash for {clashes}")
        for hook in manifest.hooks:
            if not isinstance(hook, Hook):
                raise ValidationError(
                    f"plugin {manifest.plugin_id!r} has a non-Hook entry {hook!r}"
                )
        hook_names = [h.hook_name for h in manifest.hooks]
        if len(hook_names) != len(set(hook_names)):
            raise ValidationError(f"plugin {manifest.plugin_id!r} declares duplicate hook names")
        for skill in manifest.skills:
            if not isinstance(skill, SkillDefinition):
                raise ValidationError("skills must be SkillDefinition instances")

        # ---- register (roll back on any late failure, e.g. hook-name clash)
        scope = manifest.required_aaa_scope
        registered_tools: list[str] = []
        registered_hooks: list[str] = []
        try:
            for defn in manifest.tools:
                self._registry.register(
                    defn,
                    handlers[defn.name],
                    plugin_id=manifest.plugin_id,
                    required_scope=scope,
                    requires_tool_grant=defn.name in grants,
                    parallel_safe=defn.name in parallel,
                )
                registered_tools.append(defn.name)
            for hook in manifest.hooks:
                self._hooks.register(
                    _scope_guard(hook, scope) if scope else hook, owner=manifest.plugin_id
                )
                registered_hooks.append(hook.hook_name)
        except Exception:
            for n in registered_tools:
                self._registry.unregister(n)
            for n in registered_hooks:
                self._hooks.unregister(n)
            raise

        loaded = LoadedPlugin(
            manifest=manifest,
            tool_names=tuple(registered_tools),
            hook_names=tuple(registered_hooks),
            skills=tuple(manifest.skills),
            mcp_servers=tuple(manifest.mcp_servers),
        )
        self._plugins[manifest.plugin_id] = loaded
        logger.info("loaded plugin %s@%s", manifest.plugin_id, manifest.version)
        return loaded

    def unload(self, plugin_id: str) -> bool:
        loaded = self._plugins.pop(plugin_id, None)
        if loaded is None:
            return False
        for n in loaded.tool_names:
            self._registry.unregister(n)
        for n in loaded.hook_names:
            self._hooks.unregister(n)
        return True

    # ------------------------------------------------------------------ queries
    def plugins(self) -> list[LoadedPlugin]:
        return [self._plugins[k] for k in sorted(self._plugins)]

    def get(self, plugin_id: str) -> LoadedPlugin | None:
        return self._plugins.get(plugin_id)

    def skills_for(self, auth: AuthContext) -> list[SkillDefinition]:
        return [s for p in self.plugins() if p.visible_to(auth) for s in p.skills]

    def mcp_servers_for(self, auth: AuthContext) -> list[McpServerConfig]:
        return [m for p in self.plugins() if p.visible_to(auth) for m in p.mcp_servers]

    def enabled_plugins(
        self,
        auth: AuthContext,
        *,
        visible_tools: Collection[str],
        disabled_plugins: Collection[str] = (),
    ) -> list[LoadedPlugin]:
        """Plugins active for this turn (sorted by id, deterministic)."""
        visible = frozenset(visible_tools)
        disabled = frozenset(disabled_plugins)
        out: list[LoadedPlugin] = []
        for p in self.plugins():
            if p.plugin_id in disabled or not p.visible_to(auth):
                continue
            if p.tool_names and not any(t in visible for t in p.tool_names):
                continue  # every tool is hidden: the plugin is effectively off
            out.append(p)
        return out

    def prompt_fragments(
        self,
        auth: AuthContext,
        *,
        visible_tools: Collection[str],
        disabled_plugins: Collection[str] = (),
    ) -> list[tuple[str, str]]:
        """``(plugin_id, fragment)`` for every enabled plugin that declares guidance."""
        return [
            (p.plugin_id, p.manifest.prompt_fragment.strip())
            for p in self.enabled_plugins(
                auth, visible_tools=visible_tools, disabled_plugins=disabled_plugins
            )
            if isinstance(p.manifest.prompt_fragment, str) and p.manifest.prompt_fragment.strip()
        ]

    # ------------------------------------------------------------------ entry points
    def load_entry_points(
        self,
        group: str = ENTRY_POINT_GROUP,
        *,
        entry_points: Callable[..., Iterable[Any]] | None = None,
    ) -> EntryPointReport:
        """Discover and load plugins; one broken plugin never blocks the others."""
        finder = entry_points or importlib_metadata.entry_points
        report = EntryPointReport()
        for ep in finder(group=group):
            source = getattr(ep, "name", repr(ep))
            try:
                manifest, handlers, parallel, grants = _resolve_with_grants(ep.load())
                report.loaded.append(
                    self.load(manifest, handlers, parallel_safe=parallel, tool_grants=grants)
                )
            except Exception as exc:
                logger.exception("failed to load plugin entry point %s", source)
                report.failures.append(PluginLoadFailure(source, f"{type(exc).__name__}: {exc}"))
        return report


def resolve_plugin(obj: Any) -> tuple[PluginManifest, Mapping[str, ToolHandler], Iterable[str]]:
    """Public form of the entry-point resolution rules: ``(manifest, handlers, parallel)``."""
    return _resolve(obj)


def _resolve_with_grants(
    obj: Any,
) -> tuple[PluginManifest, Mapping[str, ToolHandler], Iterable[str], Iterable[str]]:
    if isinstance(obj, PluginManifest):
        return obj, {}, (), ()
    manifest = getattr(obj, "manifest", None)
    if isinstance(manifest, PluginManifest):
        handlers = getattr(obj, "handlers", None)
        if handlers is None and callable(getattr(obj, "tool_handlers", None)):
            handlers = obj.tool_handlers()
        return (
            manifest,
            dict(handlers or {}),
            tuple(getattr(obj, "parallel_safe", ()) or ()),
            tuple(getattr(obj, "tool_grant_required", ()) or ()),
        )
    if callable(obj):
        return _resolve_with_grants(obj())
    raise ValidationError(f"entry point resolved to unsupported object {type(obj).__name__}")


def _resolve(obj: Any) -> tuple[PluginManifest, Mapping[str, ToolHandler], Iterable[str]]:
    manifest, handlers, parallel, _ = _resolve_with_grants(obj)
    return manifest, handlers, parallel
