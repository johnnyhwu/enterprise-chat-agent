"""Service configuration: environment settings, Domain Agent directory and skill files."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from agent_harness.domain.errors import ValidationError
from agent_harness.domain.skill import SkillDefinition, SkillScope

SERVICE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_AGENT_CONFIG = SERVICE_ROOT / "config" / "agent_config.yaml"
DEFAULT_SKILLS_DIR = SERVICE_ROOT / "skills"
DEFAULT_PROMPT = SERVICE_ROOT / "prompts" / "main_agent.md"

_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_ENV_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", re.DOTALL)
_SKILL_NS = uuid.UUID("6f1c1f9e-4a63-4a8f-9d0b-6f0f6a0c2b11")


def expand_env(value: str, env: Mapping[str, str] | None = None) -> str:
    """Expand ``${VAR}`` / ``${VAR:-default}``; an unset variable without default is an error."""
    env = os.environ if env is None else env

    def sub(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in env and env[name] != "":
            return env[name]
        if default is not None:
            return default
        raise ValidationError(f"environment variable {name} is not set")

    return _ENV_RE.sub(sub, value)


# =========================================================================== agents


@dataclass(frozen=True, slots=True)
class AgentConfigEntry:
    name: str
    description: str
    url: str
    aaa_resource_id: str | None = None
    timeout_seconds: float = 120.0


@dataclass(frozen=True, slots=True)
class AgentDirectory:
    """Where each Domain Agent lives (AAA decides who may call it)."""

    entries: tuple[AgentConfigEntry, ...] = ()

    def __post_init__(self) -> None:
        names = [e.name for e in self.entries]
        if len(names) != len(set(names)):
            raise ValidationError("duplicate domain agent names in agent_config")

    def get(self, name: str) -> AgentConfigEntry | None:
        return next((e for e in self.entries if e.name == name), None)

    def names(self) -> list[str]:
        return [e.name for e in self.entries]

    def urls(self) -> dict[str, str]:
        return {e.name: e.url for e in self.entries}

    def __iter__(self) -> Iterator[AgentConfigEntry]:
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, Any], env: Mapping[str, str] | None = None
    ) -> AgentDirectory:
        raw = data.get("domain_agents")
        if not isinstance(raw, list):
            raise ValidationError("agent_config must contain a 'domain_agents' list")
        entries: list[AgentConfigEntry] = []
        for item in raw:
            if not isinstance(item, Mapping):
                raise ValidationError("each domain agent entry must be a mapping")
            name = str(item.get("name", ""))
            if not _AGENT_NAME_RE.fullmatch(name):
                raise ValidationError(f"invalid domain agent name {name!r}")
            url = expand_env(str(item.get("url", "")), env)
            if not url.startswith(("http://", "https://")):
                raise ValidationError(f"domain agent {name} needs an http(s) url")
            description = " ".join(str(item.get("description", "")).split())
            if not description:
                raise ValidationError(f"domain agent {name} needs a description")
            timeout = float(item.get("timeout_seconds", 120))
            if not 1 <= timeout <= 900:
                raise ValidationError(f"domain agent {name}: timeout_seconds out of range")
            resource = item.get("aaa_resource_id")
            entries.append(
                AgentConfigEntry(
                    name=name,
                    description=description,
                    url=url,
                    aaa_resource_id=str(resource) if resource else None,
                    timeout_seconds=timeout,
                )
            )
        return cls(tuple(entries))

    @classmethod
    def load(cls, path: str | Path, env: Mapping[str, str] | None = None) -> AgentDirectory:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(data, Mapping):
            raise ValidationError("agent_config root must be a mapping")
        return cls.from_mapping(data, env)


# =========================================================================== skills


def parse_skill_file(path: str | Path) -> SkillDefinition:
    """Parse an official ``SKILL.md`` (YAML front matter + Markdown body)."""
    text = Path(path).read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise ValidationError(f"{path}: SKILL.md must start with YAML front matter")
    meta = yaml.safe_load(match.group(1)) or {}
    if not isinstance(meta, Mapping):
        raise ValidationError(f"{path}: front matter must be a mapping")
    name, version = str(meta.get("name", "")), str(meta.get("version", ""))
    description = " ".join(str(meta.get("description", "")).split())
    if not name or not version or not description:
        raise ValidationError(f"{path}: name, version and description are required")
    scope = SkillScope(str(meta.get("scope", "official")))
    if scope is SkillScope.USER:
        raise ValidationError(f"{path}: file-based skills cannot be user-scoped")
    resource = meta.get("aaa_resource_id")
    return SkillDefinition(
        id=str(uuid.uuid5(_SKILL_NS, f"{scope}:{name}@{version}")),
        name=name,
        scope=scope,
        version=version,
        description=description,
        markdown_body=match.group(2).strip() + "\n",
        aaa_resource_id=str(resource) if resource else None,
    )


def load_skills(directory: str | Path) -> list[SkillDefinition]:
    root = Path(directory)
    if not root.is_dir():
        return []
    return [parse_skill_file(p) for p in sorted(root.glob("*/SKILL.md"))]


# =========================================================================== settings


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True, slots=True)
class ServiceSettings:
    """Environment-driven settings (12-factor). Defaults give a self-contained demo."""

    llm_mode: str = "mock"  # mock | litellm | openrouter
    llm_base_url: str = "http://litellm:4000/v1"
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = "enterprise-default"
    llm_context_window: int = 128_000
    #: LLM_SUPPORTS_VISION=false → images degrade to explicit text placeholders
    llm_supports_vision: bool = True
    openrouter_site_url: str = ""
    openrouter_app_name: str = "Enterprise Agent Platform"
    a2a_mode: str = "mock"  # mock (in-process simulated agents) | http (Google A2A)
    agent_config_path: Path = DEFAULT_AGENT_CONFIG
    skills_dir: Path = DEFAULT_SKILLS_DIR
    system_prompt_path: Path = DEFAULT_PROMPT
    sandbox_mode: str = "local"  # local (in-process executor) | http | none
    sandbox_url: str = "http://sandbox-executor:8080"
    auto_create_sessions: bool = True
    max_iterations: int = 25
    service_name: str = "main-agent-service"

    def __post_init__(self) -> None:
        if self.llm_mode not in ("mock", "litellm", "openrouter"):
            raise ValidationError("LLM_MODE must be 'mock', 'litellm' or 'openrouter'")
        if self.a2a_mode not in ("mock", "http"):
            raise ValidationError("A2A_MODE must be 'mock' or 'http'")
        if self.sandbox_mode not in ("local", "http", "none"):
            raise ValidationError("SANDBOX_MODE must be 'local', 'http' or 'none'")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ServiceSettings:
        env = os.environ if env is None else env
        d = cls()
        mode = env.get("LLM_MODE", d.llm_mode).lower()
        api_key = (
            env.get("OPENROUTER_API_KEY") or env.get("LLM_API_KEY") or ""
            if mode == "openrouter"
            else env.get("LITELLM_API_KEY") or env.get("LLM_API_KEY") or d.llm_api_key
        )
        return cls(
            llm_mode=mode,
            llm_base_url=env.get("LITELLM_BASE_URL") or env.get("LLM_BASE_URL") or d.llm_base_url,
            llm_api_key=api_key,
            llm_model=env.get("LLM_MODEL") or env.get("OPENROUTER_MODEL") or d.llm_model,
            llm_context_window=int(env.get("LLM_CONTEXT_WINDOW", d.llm_context_window)),
            llm_supports_vision=_bool(env.get("LLM_SUPPORTS_VISION"), d.llm_supports_vision),
            openrouter_site_url=env.get("OPENROUTER_SITE_URL", d.openrouter_site_url),
            openrouter_app_name=env.get("OPENROUTER_APP_NAME", d.openrouter_app_name),
            a2a_mode=env.get("A2A_MODE", d.a2a_mode).lower(),
            agent_config_path=Path(env.get("AGENT_CONFIG_PATH", d.agent_config_path)),
            skills_dir=Path(env.get("SKILLS_DIR", d.skills_dir)),
            system_prompt_path=Path(env.get("SYSTEM_PROMPT_PATH", d.system_prompt_path)),
            sandbox_mode=env.get("SANDBOX_MODE", d.sandbox_mode).lower(),
            sandbox_url=env.get("SANDBOX_URL", d.sandbox_url),
            auto_create_sessions=_bool(env.get("AUTO_CREATE_SESSIONS"), d.auto_create_sessions),
            max_iterations=int(env.get("MAX_ITERATIONS", d.max_iterations)),
            service_name=env.get("SERVICE_NAME", d.service_name),
        )
