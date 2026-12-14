"""Regression tests for Codebase Fix Iteration 3 — Sandbox Executor (C3-2, C3-6, C3-8, C3-9)."""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import sys
from pathlib import Path

import pytest
from sandbox_executor import executor as exec_mod
from sandbox_executor import landlock
from sandbox_executor.executor import (
    SandboxConfig,
    SandboxExecutor,
    collect_output_files,
    force_rmtree,
)
from sandbox_executor.models import GrepRequest

# =============================================================================== C3-2


def test_landlock_proc_is_strictly_scoped(tmp_path: Path) -> None:
    """C3-2: Broad /proc must never be in DEFAULT_READ_ONLY_PATHS or launcher ro_paths."""
    assert "/proc" not in landlock.DEFAULT_READ_ONLY_PATHS
    assert "/proc/self" in landlock.DEFAULT_READ_ONLY_PATHS
    assert "/proc/cpuinfo" in landlock.DEFAULT_READ_ONLY_PATHS
    assert "/proc/meminfo" in landlock.DEFAULT_READ_ONLY_PATHS
    assert "/proc/stat" in landlock.DEFAULT_READ_ONLY_PATHS

    sb = SandboxExecutor(SandboxConfig(work_root=tmp_path, use_ripgrep=False))
    cfg = sb._launcher_config(tmp_path, timeout=5.0)
    ro_paths = cfg["ro_paths"]
    assert isinstance(ro_paths, list)
    assert "/proc" not in ro_paths
    assert "/proc/self" in ro_paths


# =============================================================================== C3-6


def test_collect_output_files_checks_size_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3-6: Oversized new and modified baseline files are skipped BEFORE _read_regular_file."""
    read_paths: list[Path] = []
    real_read = exec_mod._read_regular_file

    def _spy_read(path: Path, *, max_bytes: int | None = None) -> bytes | None:
        read_paths.append(path)
        return real_read(path, max_bytes=max_bytes)

    monkeypatch.setattr(exec_mod, "_read_regular_file", _spy_read)

    # 1. Oversized modified baseline file + oversized new file + small created file
    modified_base = tmp_path / "base.bin"
    modified_base.write_bytes(b"X" * 1024)
    baseline = {"base.bin": hashlib.sha256(b"original").hexdigest()}

    unchanged_large = tmp_path / "unchanged.bin"
    unchanged_data = b"U" * 1024
    unchanged_large.write_bytes(unchanged_data)
    baseline["unchanged.bin"] = hashlib.sha256(unchanged_data).hexdigest()

    big_new = tmp_path / "big_new.bin"
    big_new.write_bytes(b"Y" * 1024)

    small_new = tmp_path / "small.txt"
    small_new.write_bytes(b"ok")

    created, skipped = collect_output_files(tmp_path, baseline, max_files=10, max_bytes=100)

    assert created == {"small.txt": base64.b64encode(b"ok").decode("ascii")}
    assert set(skipped) == {"base.bin", "big_new.bin"}
    assert "unchanged.bin" not in skipped
    # Neither oversized file was ever passed to _read_regular_file
    assert modified_base not in read_paths
    assert big_new not in read_paths
    assert unchanged_large not in read_paths
    assert small_new in read_paths


# =============================================================================== C3-8


def test_force_rmtree_does_not_chmod_symlink_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3-8: force_rmtree's error handler must never call os.chmod on a symlink."""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    outside.chmod(0o400)

    job_dir = tmp_path / "job_1"
    job_dir.mkdir()
    locked_sub = job_dir / "locked"
    locked_sub.mkdir()
    link = locked_sub / "link_to_outside"
    os.symlink(outside, link)
    # Lock the subdirectory so shutil.rmtree triggers _onexc when unlinking `link`
    locked_sub.chmod(0o500)

    chmod_targets: list[str] = []
    real_chmod = os.chmod

    def _spy_chmod(p, mode, *args, **kwargs):  # type: ignore[no-untyped-def]
        chmod_targets.append(os.fspath(p))
        return real_chmod(p, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", _spy_chmod)

    try:
        force_rmtree(job_dir)
        assert not job_dir.exists()
        assert str(link) not in chmod_targets
        # External target permissions must remain intact (0o400, not 0o700)
        assert stat.S_IMODE(outside.stat().st_mode) == 0o400
    finally:
        real_chmod(outside, 0o600)


# =============================================================================== C3-9


async def test_ripgrep_handles_lines_over_64kib_without_limit_overrun(tmp_path: Path) -> None:
    """C3-9: _ripgrep must not raise LimitOverrunError on matching lines > 64 KiB."""
    # Build a tiny fake `rg` executable that emits a >128 KiB matching line followed by a normal
    # line, so this test runs deterministically whether or not system `rg` is installed.
    fake_rg = tmp_path / "fake_rg"
    fake_rg.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "big = ('a' * 140_000) + 'NEEDLE' + ('b' * 10_000)\n"
        "sys.stdout.buffer.write(b'./huge.js\\x001:' + big.encode() + b'\\n')\n"
        "sys.stdout.buffer.write(b'./small.txt\\x002:second NEEDLE\\n')\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)

    sb = SandboxExecutor(
        SandboxConfig(
            work_root=tmp_path / "work",
            use_ripgrep=True,
            ripgrep_path=str(fake_rg),
            extra_read_only_paths=(str(tmp_path),),
            grep_max_line_chars=120,
        )
    )
    resp = await sb.grep(
        GrepRequest(
            pattern="NEEDLE",
            files={"huge.js": base64.b64encode(b"placeholder").decode("ascii")},
            max_matches=10,
        )
    )
    assert resp.truncated is False
    assert len(resp.matches) == 2
    assert resp.matches[0].path == "huge.js"
    assert resp.matches[0].line_number == 1
    assert len(resp.matches[0].line) == 121  # 120 chars + ellipsis
    assert resp.matches[0].line.endswith("…")
    assert resp.matches[1].path == "small.txt"
    assert resp.matches[1].line_number == 2
    assert resp.matches[1].line == "second NEEDLE"
