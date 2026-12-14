"""Static regression checks for deployment files (no Docker needed).

* #9  ``enterprise-chat-main-agent/Dockerfile`` builds standalone from its own repo context.
* #10 ``docker-compose.yml`` points the Main Agent's finance agent at the domain-agent.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STANDALONE = ROOT / "enterprise-chat-main-agent"


def test_bug10_compose_main_agent_has_finance_agent_url() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    env = compose["services"]["main-agent"]["environment"]
    assert env["FINANCE_AGENT_URL"] == "http://domain-agent:8084/a2a"
    domain = compose["services"]["domain-agent"]
    assert domain["environment"]["DOMAIN_AGENT_NAME"] == "finance_agent"
    assert any(str(p).endswith(":8084") for p in domain["ports"])
    assert "domain-agent" in compose["services"]["main-agent"]["depends_on"]


@pytest.mark.skipif(
    not (STANDALONE / "Dockerfile").is_file(),
    reason="enterprise-chat-main-agent repo not checked out",
)
def test_bug9_standalone_main_agent_dockerfile_uses_repo_local_paths() -> None:
    dockerfile = (STANDALONE / "Dockerfile").read_text(encoding="utf-8")
    sources = [
        line.split()[1]
        for line in dockerfile.splitlines()
        if line.startswith("COPY ") and "--from=" not in line
    ]
    assert not [s for s in sources if s.startswith(("packages/", "services/"))]
    for required in (
        "vendor/enterprise-chat-harness",
        "pyproject.toml",
        "src",
        "config",
        "skills",
        "prompts",
    ):
        assert required in sources, required
        assert (STANDALONE / required).exists(), required  # every COPY source is in the context
    assert not re.search(r"uv sync .*--package", dockerfile)  # no monorepo workspace sync
    # the monorepo Dockerfile keeps building from the repository root
    mono = (ROOT / "services/main-agent-service/Dockerfile").read_text(encoding="utf-8")
    assert (
        "COPY examples/enterprise-platform/services/main-agent-service "
        "examples/enterprise-platform/services/main-agent-service" in mono
    )
