"""Ephemeral, network-less command execution and grep for the Sandbox Pool.

Security model (architecture spec §2.1 #4 and §9 defence line 6). Every request:

1. Validates every input path (no ``..``, no absolute paths, no NUL/backslash) and rejects
   blocked commands (package installs, network clients) *before* touching the filesystem.
2. Gets a fresh ``job_<random>`` directory (mode 0700) holding ``work/`` (cwd, the user's
   files) and ``tmp/`` (TMPDIR). The whole directory is force-removed in ``finally``.
3. Runs ``bash -c <command>`` through :mod:`sandbox_executor._launcher` in a new session with:
   an allowlisted environment (no inherited secrets or proxies; ``NO_NETWORK=1``; dead proxies);
   rlimits (CPU, file size, core, memory); and, on Linux kernels that support it, a Landlock
   ruleset that limits writes to the job directory and denies TCP.
4. Applies a wall-clock timeout, kills the whole process group (including stray background
   children), and tail-truncates output with the dual 2,000-line / 50 KB limit.
5. Returns created/modified regular files under ``work/`` (symlinks are never followed).

The command denylist is a fast first filter, not the security boundary: the real boundaries are
the Kubernetes ``NetworkPolicy`` (deny all egress), Landlock, and cgroup limits.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from sandbox_executor import landlock
from sandbox_executor.models import (
    ExecRequest,
    ExecResponse,
    GrepEngine,
    GrepMatch,
    GrepRequest,
    GrepResponse,
    IsolationMode,
)

TIMEOUT_EXIT_CODE = 124
_READ_CHUNK = 64 * 1024
_DEAD_PROXY = "http://127.0.0.1:0"
_MAX_PATH_CHARS = 4_096
_MAX_COMPONENT_CHARS = 255
_SKIPPED_DIR_NAMES = frozenset({"__pycache__"})
_READ_OPEN_FLAGS = (
    os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------------


class SandboxError(Exception):
    """Base class for sandbox errors that map to an HTTP status."""

    status_code = 500


class InvalidInputError(SandboxError):
    status_code = 400


class PathTraversalError(InvalidInputError):
    """An input/output path tried to escape the ephemeral workspace."""


class ForbiddenCommandError(SandboxError):
    status_code = 403


class SandboxTimeoutError(SandboxError):
    status_code = 504


class SandboxUnavailableError(SandboxError):
    status_code = 503


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


@dataclass(frozen=True, slots=True)
class SandboxConfig:
    work_root: Path | None = None  # parent of job_* dirs; None -> tempfile.gettempdir()
    require_landlock: bool = False  # production: refuse to start without Landlock
    verify_landlock_on_startup: bool = True  # prove enforcement with a canary probe at startup
    max_concurrent_jobs: int = 4
    max_input_files: int = 1_000
    max_input_bytes: int = 64 * 1024 * 1024
    max_collected_files: int = 200
    max_collected_bytes: int = 20 * 1024 * 1024
    max_capture_bytes: int = 8 * 1024 * 1024  # per stream; older bytes are dropped
    max_file_size_bytes: int = 256 * 1024 * 1024  # RLIMIT_FSIZE
    memory_limit_bytes: int | None = 4 * 1024 * 1024 * 1024  # RLIMIT_AS (Linux only)
    kill_grace_seconds: float = 1.0
    grep_timeout_seconds: float = 10.0
    grep_max_line_chars: int = 1_000
    shell: str = "/bin/bash"
    use_ripgrep: bool | None = None  # None = auto-detect
    ripgrep_path: str | None = None
    extra_read_only_paths: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls) -> SandboxConfig:
        work_root = os.environ.get("SANDBOX_WORK_ROOT")
        use_rg = os.environ.get("SANDBOX_USE_RIPGREP")
        return cls(
            work_root=Path(work_root) if work_root else None,
            require_landlock=_env_bool("SANDBOX_REQUIRE_LANDLOCK", False),
            verify_landlock_on_startup=_env_bool("SANDBOX_VERIFY_LANDLOCK", True),
            max_concurrent_jobs=_env_int("SANDBOX_MAX_CONCURRENT_JOBS", 4),
            memory_limit_bytes=_env_int("SANDBOX_MEMORY_LIMIT_BYTES", 4 * 1024**3) or None,
            use_ripgrep=None if use_rg is None else _env_bool("SANDBOX_USE_RIPGREP", True),
        )


# --------------------------------------------------------------------------------------------
# Path validation
# --------------------------------------------------------------------------------------------


def normalize_virtual_path(raw: str) -> str:
    """Validate a caller-supplied relative path and return its canonical POSIX form.

    Rejects empty paths, NUL bytes, backslashes, absolute paths (``/x``, ``C:``) and any ``..``
    component. ``./a//b`` normalises to ``a/b``.
    """
    if not raw or "\x00" in raw:
        raise PathTraversalError(f"invalid path: {raw!r}")
    if len(raw) > _MAX_PATH_CHARS:
        raise PathTraversalError("path too long")
    if "\\" in raw:
        raise PathTraversalError(f"backslashes are not allowed in paths: {raw!r}")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise PathTraversalError(f"absolute paths are not allowed: {raw!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts:
        raise PathTraversalError(f"path does not name a file: {raw!r}")
    for part in parts:
        if part == "..":
            raise PathTraversalError(f"path traversal is not allowed: {raw!r}")
        if len(part) > _MAX_COMPONENT_CHARS:
            raise PathTraversalError("path component too long")
    return "/".join(parts)


def _is_within(root: Path, candidate: Path) -> bool:
    real_root = os.path.realpath(root)
    real = os.path.realpath(candidate)
    return real == real_root or real.startswith(real_root + os.sep)


def resolve_in_workspace(root: Path, raw: str) -> Path:
    """Map a virtual path into ``root``, refusing symlinked ancestors or any escape."""
    rel = normalize_virtual_path(raw)
    current = root
    for part in rel.split("/")[:-1]:
        current = current / part
        if current.is_symlink():
            raise PathTraversalError(f"symlinked directory in path: {raw!r}")
    target = root / rel
    if target.is_symlink():
        raise PathTraversalError(f"path is a symlink: {raw!r}")
    if not _is_within(root, target):
        raise PathTraversalError(f"path escapes the workspace: {raw!r}")
    return target


def decode_files(files: dict[str, str], *, max_files: int, max_bytes: int) -> dict[str, bytes]:
    """Validate paths and base64 payloads; returns ``{normalized_path: bytes}``."""
    if len(files) > max_files:
        raise InvalidInputError(f"too many input files ({len(files)} > {max_files})")
    decoded: dict[str, bytes] = {}
    total = 0
    for raw_path, payload in files.items():
        rel = normalize_virtual_path(raw_path)
        if rel in decoded:
            raise InvalidInputError(f"duplicate path after normalisation: {raw_path!r}")
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InvalidInputError(f"file {raw_path!r} is not valid base64") from exc
        total += len(data)
        if total > max_bytes:
            raise InvalidInputError(f"input files exceed {max_bytes} bytes")
        decoded[rel] = data
    return decoded


def materialize_files(root: Path, files: dict[str, bytes]) -> dict[str, str]:
    """Write files into ``root``; returns ``{path: sha256}`` as the pre-run baseline."""
    baseline: dict[str, str] = {}
    for rel, data in files.items():
        target = resolve_in_workspace(root, rel)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            flags = (
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(target, flags, 0o644)
        except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
            raise InvalidInputError(f"conflicting input path: {rel!r}") from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        baseline[rel] = hashlib.sha256(data).hexdigest()
    return baseline


def _open_regular_file(path: Path) -> int:
    """Open ``path`` for reading without following symlinks or blocking on FIFOs/devices."""
    fd = os.open(path, _READ_OPEN_FLAGS)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"not a regular file: {path}")
    return fd


def _sha256_regular_file(path: Path) -> str:
    fd = _open_regular_file(path)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as fh:
        while chunk := fh.read(_READ_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _read_regular_file(path: Path, *, max_bytes: int | None = None) -> bytes | None:
    fd = _open_regular_file(path)
    with os.fdopen(fd, "rb") as fh:
        if max_bytes is None:
            return fh.read()
        data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data


def collect_output_files(
    root: Path,
    baseline: dict[str, str],
    *,
    max_files: int,
    max_bytes: int,
) -> tuple[dict[str, str], list[str]]:
    """Return ``({path: base64}, skipped)`` for regular files created or modified under ``root``.

    Symlinks (to files or directories) are never followed or returned, so a job cannot use a
    symlink to exfiltrate host files such as ``/etc/passwd``.
    """
    created: dict[str, str] = {}
    skipped: list[str] = []
    used_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _SKIPPED_DIR_NAMES and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            full = Path(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or not _is_within(root, full):
                continue
            rel = full.relative_to(root).as_posix()
            remaining = max_bytes - used_bytes
            if rel in baseline:
                if len(created) >= max_files or st.st_size > remaining:
                    try:
                        if _sha256_regular_file(full) == baseline[rel]:
                            continue  # unchanged input
                    except OSError:
                        continue
                    skipped.append(rel)
                    continue
                try:
                    data = _read_regular_file(full, max_bytes=remaining)
                except OSError:
                    continue
                if data is None:  # file grew past remaining budget after lstat
                    skipped.append(rel)
                    continue
                if hashlib.sha256(data).hexdigest() == baseline[rel]:
                    continue  # unchanged input
            else:
                if len(created) >= max_files or st.st_size > remaining:
                    skipped.append(rel)
                    continue
                try:
                    data = _read_regular_file(full, max_bytes=remaining)
                except OSError:
                    continue
                if data is None:  # file grew past remaining budget after lstat
                    skipped.append(rel)
                    continue
            used_bytes += len(data)
            created[rel] = base64.b64encode(data).decode("ascii")
    return created, skipped


def force_rmtree(path: Path) -> None:
    """Remove a job directory even if the job chmod-ed things read-only."""

    def _onexc(func, p, _exc):  # type: ignore[no-untyped-def]
        with contextlib.suppress(OSError):
            parent = os.path.dirname(p)
            if parent and not os.path.islink(parent):
                os.chmod(parent, 0o700)
            if not os.path.islink(p):
                os.chmod(p, 0o700)
            func(p)

    if not os.path.lexists(path):
        return
    for dirpath, dirnames, _ in os.walk(path, followlinks=False):
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if not os.path.islink(full):
                with contextlib.suppress(OSError):
                    os.chmod(full, 0o700)
    shutil.rmtree(path, onexc=_onexc)


# --------------------------------------------------------------------------------------------
# Command policy & environment
# --------------------------------------------------------------------------------------------

_B = r"(?<![\w.-])"  # left word boundary that also treats '.' and '-' as word characters
_E = r"(?![\w.-])"
_FORBIDDEN_COMMAND_RULES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), reason)
    for pattern, reason in (
        (_B + r"pip[0-9.]*\s+(install|download|wheel)" + _E, "pip install is not allowed"),
        (r"-m\s+pip" + _E, "python -m pip is not allowed"),
        (_B + r"uv\s+(pip|add|sync|lock|tool)" + _E, "uv package management is not allowed"),
        (_B + r"uvx" + _E, "uvx is not allowed"),
        (_B + r"easy_install" + _E, "easy_install is not allowed"),
        (
            _B + r"(conda|mamba|micromamba)\s+(install|create|update)" + _E,
            "conda installs are not allowed",
        ),
        (_B + r"(poetry|pipenv|pipx)\s+(add|install)" + _E, "package installs are not allowed"),
        (_B + r"(npm|pnpm|yarn)\s+(install|add|i)" + _E, "package installs are not allowed"),
        (
            _B + r"(apt|apt-get|apk|yum|dnf|brew)\s+(install|add|update|upgrade)" + _E,
            "system package installs are not allowed",
        ),
        (
            _B + r"(curl|wget|nc|ncat|netcat|socat|ssh|scp|sftp|telnet|ftp|rsync)" + _E,
            "network clients are not allowed",
        ),
        (r"/dev/(tcp|udp)/", "bash network redirection is not allowed"),
    )
)


def check_command(command: str) -> None:
    """Raise :class:`ForbiddenCommandError` if the command matches the denylist."""
    if "\x00" in command:
        raise ForbiddenCommandError("NUL bytes are not allowed in commands")
    for pattern, reason in _FORBIDDEN_COMMAND_RULES:
        if pattern.search(command):
            raise ForbiddenCommandError(reason)


def build_sandbox_env(work_dir: Path, tmp_dir: Path) -> dict[str, str]:
    """Build the job environment from an allowlist; nothing is inherited from the server."""
    path_entries = [
        os.path.dirname(sys.executable),
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
    ]
    env = {
        "PATH": os.pathsep.join(dict.fromkeys(path_entries)),
        "HOME": str(work_dir),
        "TMPDIR": str(tmp_dir),
        "TMP": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(tmp_dir),
        # Network is denied at the NetworkPolicy/Landlock layer; these make well-behaved tools
        # fail fast instead of hanging on DNS/connect.
        "NO_NETWORK": "1",
        "HTTP_PROXY": _DEAD_PROXY,
        "HTTPS_PROXY": _DEAD_PROXY,
        "ALL_PROXY": _DEAD_PROXY,
        "http_proxy": _DEAD_PROXY,
        "https_proxy": _DEAD_PROXY,
        "all_proxy": _DEAD_PROXY,
        "NO_PROXY": "",
        "no_proxy": "",
        "PIP_NO_INDEX": "1",
        "PIP_INDEX_URL": _DEAD_PROXY + "/",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "UV_OFFLINE": "1",
    }
    if sys.platform.startswith("linux"):
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
    return env


# --------------------------------------------------------------------------------------------
# Output truncation
# --------------------------------------------------------------------------------------------


def truncate_tail(text: str, max_lines: int, max_bytes: int) -> tuple[str, bool]:
    """Keep the *last* ``max_lines`` lines and at most ``max_bytes`` UTF-8 bytes (spec §7.1).

    ``exec`` uses tail truncation so the final error/traceback is preserved.
    """
    truncated = False
    ends_nl = text.endswith("\n")
    body = text[:-1] if ends_nl else text
    lines = body.split("\n") if (body or ends_nl) else []
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    out = "\n".join(lines) + ("\n" if ends_nl and lines else "")
    encoded = out.encode("utf-8")
    if len(encoded) > max_bytes:
        truncated = True
        tail = encoded[-max_bytes:]
        if encoded[-max_bytes - 1 : -max_bytes] != b"\n":
            # Drop the partial first line when a whole line is available after it.
            nl = tail.find(b"\n")
            if 0 <= nl < len(tail) - 1:
                tail = tail[nl + 1 :]
        out = tail.decode("utf-8", errors="ignore")
    return out, truncated


class _TailBuffer:
    """Bounded capture buffer that keeps only the last ``cap`` bytes of a stream."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.total = 0
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        self._buf += chunk
        if len(self._buf) > 2 * self.cap:
            del self._buf[: -self.cap]

    @property
    def dropped(self) -> int:
        return max(0, self.total - self.cap)

    def data(self) -> bytes:
        return bytes(self._buf[-self.cap :]) if self.cap else b""


async def _pump(stream: asyncio.StreamReader | None, sink: _TailBuffer) -> None:
    if stream is None:
        return
    while chunk := await stream.read(_READ_CHUNK):
        sink.feed(chunk)


def _full_output_bytes(stdout: _TailBuffer, stderr: _TailBuffer) -> bytes:
    def section(buf: _TailBuffer) -> bytes:
        prefix = f"[... {buf.dropped} earlier bytes dropped ...]\n".encode() if buf.dropped else b""
        return prefix + buf.data()

    if stderr.total == 0:
        return section(stdout)
    return b"=== stdout ===\n" + section(stdout) + b"\n=== stderr ===\n" + section(stderr)


# --------------------------------------------------------------------------------------------
# Grep helpers
# --------------------------------------------------------------------------------------------


def glob_matches(path: str, pattern: str) -> bool:
    """Approximate ripgrep ``-g`` semantics: a glob without '/' matches the basename."""
    pattern = pattern.removeprefix("./")
    candidates = [pattern]
    if pattern.startswith("**/"):
        candidates.append(pattern[3:])
    for pat in candidates:
        target = path if "/" in pat else path.rsplit("/", 1)[-1]
        if fnmatch.fnmatchcase(target, pat):
            return True
    return False


def _clip_line(line: str, max_chars: int) -> str:
    return line if len(line) <= max_chars else line[:max_chars] + "…"


def python_grep(
    files: dict[str, bytes],
    pattern: str,
    *,
    path_glob: str | None,
    max_matches: int,
    ignore_case: bool,
    max_line_chars: int,
) -> tuple[list[GrepMatch], bool]:
    """Pure-Python fallback grep (``re`` syntax). Binary files (NUL in first 8 KiB) are skipped."""
    try:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise InvalidInputError(f"invalid regex: {exc}") from exc
    matches: list[GrepMatch] = []
    for path in sorted(files):
        if path_glob and not glob_matches(path, path_glob):
            continue
        data = files[path]
        if b"\x00" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace")
        if text.endswith("\n"):
            text = text[:-1]
        for number, line in enumerate(text.split("\n"), start=1):
            line = line.removesuffix("\r")
            if regex.search(line):
                if len(matches) >= max_matches:
                    return matches, True
                matches.append(
                    GrepMatch(path=path, line_number=number, line=_clip_line(line, max_line_chars))
                )
    return matches, False


def parse_rg_line(raw: bytes, max_line_chars: int) -> GrepMatch | None:
    """Parse one ``rg --null --line-number --with-filename`` output line."""
    path_bytes, sep, rest = raw.partition(b"\x00")
    if not sep:
        return None
    number, colon, content = rest.partition(b":")
    if not colon or not number.isdigit():
        return None
    path = path_bytes.decode("utf-8", errors="replace").removeprefix("./")
    line = content.decode("utf-8", errors="replace").rstrip("\n").removesuffix("\r")
    return GrepMatch(path=path, line_number=int(number), line=_clip_line(line, max_line_chars))


# --------------------------------------------------------------------------------------------
# Executor
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _RunResult:
    exit_code: int
    timed_out: bool
    stdout: _TailBuffer
    stderr: _TailBuffer


async def _wait_for_exit(proc: asyncio.subprocess.Process, limit_seconds: float) -> None:
    """Wait until the *direct* child exits.

    ``Process.wait()`` also waits for the stdout/stderr pipes to close, which a stray background
    grandchild (``sleep 600 &``) can hold open forever; the transport's return code is set as
    soon as the child is reaped, so poll that instead.
    """
    deadline = time.monotonic() + limit_seconds
    delay = 0.005
    while proc.returncode is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        await asyncio.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


class SandboxExecutor:
    """Stateless executor: no state survives between calls except configuration."""

    def __init__(self, config: SandboxConfig | None = None) -> None:
        self._config = config or SandboxConfig()
        self._landlock_abi = landlock.abi_version()
        if self._config.require_landlock and self._landlock_abi < 1:
            raise SandboxUnavailableError(
                "SANDBOX_REQUIRE_LANDLOCK is set but this kernel does not support Landlock"
            )
        if self._landlock_abi >= 1 and self._config.verify_landlock_on_startup:
            self._verify_landlock()
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_jobs)
        self._rg_path = self._resolve_ripgrep()

    def _verify_landlock(self) -> None:
        try:
            landlock.verify_enforcement(
                self._config.work_root,
                extra_read_only_paths=self._config.extra_read_only_paths,
            )
        except landlock.LandlockError as exc:
            if self._config.require_landlock:
                raise SandboxUnavailableError(f"Landlock startup self-check failed: {exc}") from exc
            logger.warning(
                "SECURITY: Landlock ABI %d is advertised but the startup self-check failed (%s); "
                "falling back to ephemeral_subprocess isolation WITHOUT filesystem confinement. "
                "Set SANDBOX_REQUIRE_LANDLOCK=1 to refuse to start instead.",
                self._landlock_abi,
                exc,
            )
            self._landlock_abi = 0

    # -- introspection -------------------------------------------------------------------

    @property
    def config(self) -> SandboxConfig:
        return self._config

    @property
    def landlock_abi(self) -> int:
        return self._landlock_abi

    @property
    def isolation_mode(self) -> IsolationMode:
        if self._landlock_abi >= 1:
            return IsolationMode.LANDLOCK
        return IsolationMode.EPHEMERAL_SUBPROCESS

    @property
    def ripgrep_path(self) -> str | None:
        return self._rg_path

    def _resolve_ripgrep(self) -> str | None:
        if self._config.use_ripgrep is False:
            return None
        found = self._config.ripgrep_path or shutil.which("rg")
        if found is None and self._config.use_ripgrep:
            raise SandboxUnavailableError("ripgrep requested but 'rg' was not found")
        return found

    # -- public API ----------------------------------------------------------------------

    async def execute(self, request: ExecRequest) -> ExecResponse:
        cfg = self._config
        check_command(request.command)
        files = decode_files(
            request.files, max_files=cfg.max_input_files, max_bytes=cfg.max_input_bytes
        )
        async with self._semaphore:
            started = time.monotonic()
            job_dir = self._create_job_dir()
            try:
                work_dir, tmp_dir = self._prepare_job_dirs(job_dir)
                baseline = materialize_files(work_dir, files)
                result = await self._run(
                    [cfg.shell, "-c", request.command],
                    job_dir=job_dir,
                    work_dir=work_dir,
                    tmp_dir=tmp_dir,
                    limit_seconds=request.timeout_seconds,
                )
                created, skipped = collect_output_files(
                    work_dir,
                    baseline,
                    max_files=cfg.max_collected_files,
                    max_bytes=cfg.max_collected_bytes,
                )
            finally:
                force_rmtree(job_dir)
            duration_ms = int((time.monotonic() - started) * 1000)

        stdout_text = result.stdout.data().decode("utf-8", errors="replace")
        stderr_text = result.stderr.data().decode("utf-8", errors="replace")
        if result.timed_out:
            stderr_text += f"\n[sandbox] command timed out after {request.timeout_seconds:g}s\n"
        stdout_text, out_trunc = truncate_tail(
            stdout_text, request.max_output_lines, request.max_output_bytes
        )
        stderr_text, err_trunc = truncate_tail(
            stderr_text, request.max_output_lines, request.max_output_bytes
        )
        truncated = out_trunc or err_trunc or result.stdout.dropped > 0 or result.stderr.dropped > 0
        full_b64 = (
            base64.b64encode(_full_output_bytes(result.stdout, result.stderr)).decode("ascii")
            if truncated
            else None
        )
        return ExecResponse(
            exit_code=result.exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            truncated=truncated,
            full_output_artifact_bytes_b64=full_b64,
            created_files=created,
            skipped_files=skipped,
            timed_out=result.timed_out,
            duration_ms=duration_ms,
            isolation_mode=self.isolation_mode,
        )

    async def grep(self, request: GrepRequest) -> GrepResponse:
        cfg = self._config
        if request.path_glob is not None and "\x00" in request.path_glob:
            raise InvalidInputError("invalid path_glob")
        files = decode_files(
            request.files, max_files=cfg.max_input_files, max_bytes=cfg.max_input_bytes
        )
        if self._rg_path is not None:
            async with self._semaphore:
                job_dir = self._create_job_dir()
                try:
                    work_dir, tmp_dir = self._prepare_job_dirs(job_dir)
                    materialize_files(work_dir, files)
                    matches, truncated = await self._ripgrep(request, job_dir, work_dir, tmp_dir)
                finally:
                    force_rmtree(job_dir)
            return GrepResponse(matches=matches, truncated=truncated, engine=GrepEngine.RIPGREP)

        try:
            matches, truncated = await asyncio.wait_for(
                asyncio.to_thread(
                    python_grep,
                    files,
                    request.pattern,
                    path_glob=request.path_glob,
                    max_matches=request.max_matches,
                    ignore_case=request.ignore_case,
                    max_line_chars=cfg.grep_max_line_chars,
                ),
                timeout=cfg.grep_timeout_seconds,
            )
        except TimeoutError as exc:
            raise SandboxTimeoutError("grep timed out") from exc
        return GrepResponse(matches=matches, truncated=truncated, engine=GrepEngine.PYTHON)

    # -- internals -----------------------------------------------------------------------

    def _create_job_dir(self) -> Path:
        root = self._config.work_root
        if root is not None:
            root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="job_", dir=root))  # mode 0700

    @staticmethod
    def _prepare_job_dirs(job_dir: Path) -> tuple[Path, Path]:
        work_dir = job_dir / "work"
        tmp_dir = job_dir / "tmp"
        work_dir.mkdir(mode=0o700)
        tmp_dir.mkdir(mode=0o700)
        return work_dir, tmp_dir

    def _launcher_config(self, job_dir: Path, timeout: float) -> dict[str, object]:
        cfg = self._config
        ro_paths = list(landlock.DEFAULT_READ_ONLY_PATHS)
        ro_paths += [sys.prefix, sys.base_prefix, sys.exec_prefix]
        ro_paths += [os.path.dirname(os.path.realpath(sys.executable))]
        ro_paths += list(cfg.extra_read_only_paths)
        rlimits: dict[str, int] = {
            "core": 0,
            "cpu": math.ceil(timeout) + 1,
            "fsize": cfg.max_file_size_bytes,
        }
        if cfg.memory_limit_bytes and sys.platform.startswith("linux"):
            rlimits["as"] = cfg.memory_limit_bytes
        return {
            "landlock": self._landlock_abi >= 1,
            "rw_paths": [str(job_dir)],
            "ro_paths": list(dict.fromkeys(ro_paths)),
            "dev_paths": list(landlock.DEFAULT_DEVICE_PATHS),
            "rlimits": rlimits,
        }

    async def _spawn(
        self, argv: list[str], *, job_dir: Path, work_dir: Path, tmp_dir: Path, limit_seconds: float
    ) -> asyncio.subprocess.Process:
        launcher_cfg = json.dumps(self._launcher_config(job_dir, limit_seconds))
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "sandbox_executor._launcher",
            launcher_cfg,
            "--",
            *argv,
            cwd=work_dir,
            env=build_sandbox_env(work_dir, tmp_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # own process group -> killpg reaches every descendant
        )

    async def _run(
        self, argv: list[str], *, job_dir: Path, work_dir: Path, tmp_dir: Path, limit_seconds: float
    ) -> _RunResult:
        cap = self._config.max_capture_bytes
        stdout, stderr = _TailBuffer(cap), _TailBuffer(cap)
        proc = await self._spawn(
            argv, job_dir=job_dir, work_dir=work_dir, tmp_dir=tmp_dir, limit_seconds=limit_seconds
        )
        pumps = [
            asyncio.create_task(_pump(proc.stdout, stdout)),
            asyncio.create_task(_pump(proc.stderr, stderr)),
        ]
        timed_out = False
        try:
            await _wait_for_exit(proc, limit_seconds)
        except TimeoutError:
            timed_out = True
        finally:
            # Always kill the group: reaps timed-out jobs *and* stray background children.
            _kill_group(proc.pid)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(TimeoutError):
                    await _wait_for_exit(proc, 5.0)
            _, pending = await asyncio.wait(pumps, timeout=self._config.kill_grace_seconds)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        returncode = proc.returncode if proc.returncode is not None else -signal.SIGKILL
        if timed_out:
            exit_code = TIMEOUT_EXIT_CODE
        elif returncode < 0:
            exit_code = 128 + (-returncode)  # shell convention for "killed by signal N"
        else:
            exit_code = returncode
        return _RunResult(exit_code=exit_code, timed_out=timed_out, stdout=stdout, stderr=stderr)

    async def _ripgrep(
        self, request: GrepRequest, job_dir: Path, work_dir: Path, tmp_dir: Path
    ) -> tuple[list[GrepMatch], bool]:
        assert self._rg_path is not None
        argv = [
            self._rg_path,
            "--no-config",
            "--line-number",
            "--with-filename",
            "--no-heading",
            "--null",
            "--color",
            "never",
            "--no-messages",
            "--hidden",
            "--sort",
            "path",
        ]
        if request.ignore_case:
            argv.append("--ignore-case")
        if request.path_glob:
            argv += ["--glob", request.path_glob]
        argv += ["-e", request.pattern, "--", "."]

        proc = await self._spawn(
            argv,
            job_dir=job_dir,
            work_dir=work_dir,
            tmp_dir=tmp_dir,
            limit_seconds=self._config.grep_timeout_seconds,
        )
        matches: list[GrepMatch] = []
        truncated = False
        stderr_task = asyncio.create_task(proc.stderr.read() if proc.stderr else _noop())

        max_line_bytes = max(_READ_CHUNK, self._config.grep_max_line_chars * 4 + 4096)

        def _handle_line(raw: bytes) -> bool:
            nonlocal truncated
            match = parse_rg_line(raw, self._config.grep_max_line_chars)
            if match is None:
                return False
            if len(matches) >= request.max_matches:
                truncated = True
                return True
            matches.append(match)
            return False

        async def _consume() -> None:
            assert proc.stdout is not None
            buf = bytearray()
            discarding = False
            while chunk := await proc.stdout.read(_READ_CHUNK):
                start = 0
                if discarding:
                    nl = chunk.find(b"\n")
                    if nl == -1:
                        continue
                    discarding = False
                    start = nl + 1
                while True:
                    nl = chunk.find(b"\n", start)
                    if nl == -1:
                        tail = chunk[start:]
                        if len(buf) + len(tail) > max_line_bytes:
                            buf.extend(tail[: max(0, max_line_bytes - len(buf))])
                            if _handle_line(bytes(buf)):
                                return
                            buf.clear()
                            discarding = True
                        else:
                            buf.extend(tail)
                        break
                    buf.extend(chunk[start : nl + 1])
                    raw = bytes(buf)
                    buf.clear()
                    if _handle_line(raw):
                        return
                    start = nl + 1
            if buf and not discarding:
                _handle_line(bytes(buf))

        try:
            await asyncio.wait_for(_consume(), timeout=self._config.grep_timeout_seconds)
            if not truncated:
                await _wait_for_exit(proc, self._config.grep_timeout_seconds)
        except TimeoutError as exc:
            raise SandboxTimeoutError("grep timed out") from exc
        finally:
            _kill_group(proc.pid)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(TimeoutError):
                await _wait_for_exit(proc, 5.0)
            stderr_bytes = b""
            with contextlib.suppress(Exception):
                stderr_bytes = await asyncio.wait_for(stderr_task, timeout=1.0)
            if not stderr_task.done():
                stderr_task.cancel()

        if not truncated and proc.returncode not in (0, 1):
            detail = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise InvalidInputError(f"grep failed: {detail or f'exit code {proc.returncode}'}")
        return matches, truncated


async def _noop() -> bytes:
    return b""
