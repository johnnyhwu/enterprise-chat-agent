"""v0.5 Workstream 3: the Main Agent composition root shares ONE ``RunConcurrencyGuard``
between interactive turns (``TurnService``) and the ``AlwaysOnWorker``."""

from __future__ import annotations

from pathlib import Path

import pytest
from main_agent_service.app import build_concurrency_guard
from test_main_agent_service import make_service

from agent_harness.application.concurrency import ConcurrencyPolicy, RunConcurrencyGuard
from agent_harness.domain.errors import ValidationError


def test_guard_from_env_defaults() -> None:
    assert build_concurrency_guard({}).policy == ConcurrencyPolicy()


def test_guard_from_env_overrides() -> None:
    policy = build_concurrency_guard(
        {
            "MAX_TOTAL_RUNS": "10",
            "RESERVED_INTERACTIVE_RUNS": "6",
            "MAX_INTERACTIVE_PER_USER": "3",
            "MAX_BACKGROUND_PER_USER": "1",
        }
    ).policy
    assert (policy.max_total_runs, policy.reserved_interactive_runs) == (10, 6)
    assert (policy.max_interactive_per_user, policy.max_background_per_user) == (3, 1)
    assert policy.max_background_runs == 4


@pytest.mark.parametrize(
    "env",
    [
        {"MAX_TOTAL_RUNS": "many"},
        {"MAX_TOTAL_RUNS": "4", "RESERVED_INTERACTIVE_RUNS": "5"},
        {"MAX_INTERACTIVE_PER_USER": "0"},
    ],
)
def test_guard_from_env_fails_fast_on_bad_values(env: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        build_concurrency_guard(env)


def test_same_guard_instance_wired_into_turn_service_and_worker(tmp_path: Path) -> None:
    service, _, _ = make_service(tmp_path)
    guard = service.agent.concurrency
    assert isinstance(guard, RunConcurrencyGuard)
    assert service.runtime.concurrency is guard
    assert service.turn_service._concurrency is guard
    assert service.always_on_worker._concurrency is guard


def test_explicit_guard_is_used(tmp_path: Path) -> None:
    guard = RunConcurrencyGuard(ConcurrencyPolicy(max_total_runs=3, reserved_interactive_runs=1))
    service, _, _ = make_service(tmp_path, concurrency=guard)
    assert service.turn_service._concurrency is guard
    assert service.always_on_worker._concurrency is guard
