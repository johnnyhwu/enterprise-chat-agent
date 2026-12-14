"""v0.5 hardening: Landlock startup self-check and non-blocking regular-file reads."""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path

import pytest
from sandbox_executor import executor as exec_mod
from sandbox_executor import landlock
from sandbox_executor.executor import (
    SandboxConfig,
    SandboxExecutor,
    SandboxUnavailableError,
    collect_output_files,
)
from sandbox_executor.models import IsolationMode

HAS_MKFIFO = hasattr(os, "mkfifo")
NONBLOCK_DEADLINE_SECONDS = 3.0


# --------------------------------------------------------------------------------------------
# Landlock startup self-check
# --------------------------------------------------------------------------------------------


@pytest.fixture
def fake_abi4(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(landlock, "abi_version", lambda: 4)


def _failing_verify(calls: list[tuple[Path | None, tuple[str, ...]]]) -> Callable[..., int]:
    def _verify(work_root: Path | None = None, *, extra_read_only_paths=()) -> int:  # type: ignore[no-untyped-def]
        calls.append((work_root, tuple(extra_read_only_paths)))
        raise landlock.LandlockError("canary was readable")

    return _verify


@pytest.mark.usefixtures("fake_abi4")
def test_failed_self_check_with_require_landlock_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path | None, tuple[str, ...]]] = []
    monkeypatch.setattr(landlock, "verify_enforcement", _failing_verify(calls))

    with pytest.raises(SandboxUnavailableError, match="Landlock startup self-check failed"):
        SandboxExecutor(
            SandboxConfig(
                work_root=tmp_path,
                require_landlock=True,
                use_ripgrep=False,
                extra_read_only_paths=("/srv/ro",),
            )
        )
    assert calls == [(tmp_path, ("/srv/ro",))]


@pytest.mark.usefixtures("fake_abi4")
def test_failed_self_check_without_require_downgrades_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[tuple[Path | None, tuple[str, ...]]] = []
    monkeypatch.setattr(landlock, "verify_enforcement", _failing_verify(calls))

    with caplog.at_level(logging.WARNING, logger=exec_mod.__name__):
        sb = SandboxExecutor(
            SandboxConfig(work_root=tmp_path, require_landlock=False, use_ripgrep=False)
        )

    assert len(calls) == 1
    assert sb.landlock_abi == 0
    assert sb.isolation_mode is IsolationMode.EPHEMERAL_SUBPROCESS
    assert sb._launcher_config(tmp_path, 1.0)["landlock"] is False
    assert any("self-check failed" in r.getMessage() for r in caplog.records)


@pytest.mark.usefixtures("fake_abi4")
def test_self_check_disabled_skips_verify_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path | None, tuple[str, ...]]] = []
    monkeypatch.setattr(landlock, "verify_enforcement", _failing_verify(calls))

    sb = SandboxExecutor(
        SandboxConfig(work_root=tmp_path, verify_landlock_on_startup=False, use_ripgrep=False)
    )

    assert calls == []
    assert sb.landlock_abi == 4
    assert sb.isolation_mode is IsolationMode.LANDLOCK


def test_verify_landlock_env_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_VERIFY_LANDLOCK", raising=False)
    assert SandboxConfig.from_env().verify_landlock_on_startup is True
    monkeypatch.setenv("SANDBOX_VERIFY_LANDLOCK", "0")
    assert SandboxConfig.from_env().verify_landlock_on_startup is False


def test_verify_enforcement_raises_without_landlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(landlock, "abi_version", lambda: 0)
    with pytest.raises(landlock.LandlockError, match="not supported"):
        landlock.verify_enforcement(tmp_path)
    assert list(tmp_path.iterdir()) == []  # no probe dir created


@pytest.mark.usefixtures("fake_abi4")
def test_verify_enforcement_failure_raises_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_root = tmp_path / "missing" / "root"
    seen: dict[str, object] = {}

    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        canary = Path(argv[-1])
        seen["canary"] = canary.read_text(encoding="utf-8")
        assert Path(argv[-2]).is_dir()
        return subprocess.CompletedProcess(argv, 1, b"", b"canary was readable (NOT enforced)")

    monkeypatch.setattr(landlock.subprocess, "run", _fake_run)

    with pytest.raises(landlock.LandlockError, match="NOT enforced"):
        landlock.verify_enforcement(work_root, extra_read_only_paths=("/srv/ro",))

    argv = seen["argv"]
    assert isinstance(argv, list)
    assert argv[:4] == [sys.executable, "-I", "-m", "sandbox_executor._launcher"]
    assert argv[5:8] == ["--", sys.executable, "-I"]
    assert "/srv/ro" in argv[4]
    assert seen["canary"] == "landlock-canary"
    assert seen["kwargs"]["timeout"] == landlock.VERIFY_TIMEOUT_SECONDS  # type: ignore[index]
    assert work_root.is_dir()  # created on demand
    assert list(work_root.iterdir()) == []  # probe dir removed in finally


@pytest.mark.usefixtures("fake_abi4")
def test_verify_enforcement_timeout_raises_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(landlock.subprocess, "run", _fake_run)
    with pytest.raises(landlock.LandlockError, match="timed out"):
        landlock.verify_enforcement(tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(landlock.abi_version() < 1, reason="kernel without Landlock")
def test_verify_enforcement_passes_on_real_landlock(tmp_path: Path) -> None:
    assert landlock.verify_enforcement(tmp_path) == landlock.abi_version()
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------------------------
# Non-blocking regular-file reads (FIFO DoS)
# --------------------------------------------------------------------------------------------


@contextlib.contextmanager
def _fifo(path: Path) -> Iterator[Path]:
    os.mkfifo(path)
    try:
        yield path
    finally:
        # If a reader is (wrongly) blocked in open(), a non-blocking writer open releases it.
        with contextlib.suppress(OSError):
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))


def _call_with_deadline(fn: Callable[[], object]) -> object:
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fn)
        try:
            return future.result(timeout=NONBLOCK_DEADLINE_SECONDS)
        except FutureTimeoutError:
            pytest.fail("reading a FIFO blocked instead of failing fast")
    finally:
        pool.shutdown(wait=False)


@pytest.mark.skipif(not HAS_MKFIFO, reason="os.mkfifo unavailable")
@pytest.mark.parametrize(
    "reader",
    [exec_mod._read_regular_file, exec_mod._sha256_regular_file],
    ids=["read", "sha256"],
)
def test_regular_file_readers_reject_fifo_without_blocking(
    tmp_path: Path, reader: Callable[[Path], object]
) -> None:
    with _fifo(tmp_path / "pipe") as pipe:

        def _attempt() -> object:
            with pytest.raises(OSError, match="not a regular file"):
                reader(pipe)
            return "raised"

        assert _call_with_deadline(_attempt) == "raised"


def test_regular_file_readers_still_read_regular_files(tmp_path: Path) -> None:
    target = tmp_path / "data.txt"
    target.write_bytes(b"hello")
    assert exec_mod._read_regular_file(target) == b"hello"
    assert exec_mod._read_regular_file(target, max_bytes=2) is None
    assert len(exec_mod._sha256_regular_file(target)) == 64


@pytest.mark.skipif(not HAS_MKFIFO, reason="os.mkfifo unavailable")
def test_collect_output_files_skips_fifos(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_bytes(b"result")
    with _fifo(tmp_path / "pipe"), _fifo(tmp_path / "input.fifo"):
        baseline = {"input.fifo": "0" * 64}
        created, skipped = _call_with_deadline(  # type: ignore[misc]
            lambda: collect_output_files(tmp_path, baseline, max_files=10, max_bytes=1_024)
        )
    assert created == {"out.txt": base64.b64encode(b"result").decode("ascii")}
    assert skipped == []
