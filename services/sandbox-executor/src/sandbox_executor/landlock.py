"""Minimal Linux Landlock LSM binding via ``ctypes`` (stdlib only).

This module is imported both by the executor (to probe support) and by the in-sandbox
launcher (``python -I -m sandbox_executor._launcher``) which applies the ruleset to itself and
then ``execve``s the user command, so the confinement is inherited and cannot be undone.

Policy applied by :func:`restrict_to`:
- full read/write inside the job directory (``/tmp/job_<uuid>``),
- read + execute only on system trees (``/usr``, ``/lib``, ``/etc``, the Python prefix, ...),
- read/write on device files under ``/dev`` (``/dev/null``, ``/dev/urandom``),
- (ABI >= 4) every TCP ``bind``/``connect`` denied,
- (ABI >= 6) abstract unix sockets and signals scoped to the sandbox.

Everything else (other jobs, service-account tokens, ``/home``, ...) is denied by the kernel.
On non-Linux or kernels without Landlock, :func:`abi_version` returns ``0`` and the executor
falls back to ``ephemeral_subprocess`` isolation (macOS development).
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from collections.abc import Iterable

# Syscall numbers are identical on x86_64 and aarch64 (unified numbering for new syscalls).
SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446

LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
LANDLOCK_RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38

# Filesystem access rights.
ACCESS_FS_EXECUTE = 1 << 0
ACCESS_FS_WRITE_FILE = 1 << 1
ACCESS_FS_READ_FILE = 1 << 2
ACCESS_FS_READ_DIR = 1 << 3
ACCESS_FS_REMOVE_DIR = 1 << 4
ACCESS_FS_REMOVE_FILE = 1 << 5
ACCESS_FS_MAKE_CHAR = 1 << 6
ACCESS_FS_MAKE_DIR = 1 << 7
ACCESS_FS_MAKE_REG = 1 << 8
ACCESS_FS_MAKE_SOCK = 1 << 9
ACCESS_FS_MAKE_FIFO = 1 << 10
ACCESS_FS_MAKE_BLOCK = 1 << 11
ACCESS_FS_MAKE_SYM = 1 << 12
ACCESS_FS_REFER = 1 << 13  # ABI 2
ACCESS_FS_TRUNCATE = 1 << 14  # ABI 3
ACCESS_FS_IOCTL_DEV = 1 << 15  # ABI 5

# Network access rights (ABI 4).
ACCESS_NET_BIND_TCP = 1 << 0
ACCESS_NET_CONNECT_TCP = 1 << 1

# Scopes (ABI 6).
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0
SCOPE_SIGNAL = 1 << 1

_FS_ABI1 = (1 << 13) - 1  # EXECUTE .. MAKE_SYM

FILE_ONLY_RIGHTS = ACCESS_FS_EXECUTE | ACCESS_FS_WRITE_FILE | ACCESS_FS_READ_FILE
FILE_ONLY_RIGHTS |= ACCESS_FS_TRUNCATE | ACCESS_FS_IOCTL_DEV

READ_ONLY_RIGHTS = ACCESS_FS_EXECUTE | ACCESS_FS_READ_FILE | ACCESS_FS_READ_DIR
DEVICE_RIGHTS = (
    ACCESS_FS_READ_FILE
    | ACCESS_FS_WRITE_FILE
    | ACCESS_FS_READ_DIR
    | ACCESS_FS_TRUNCATE
    | ACCESS_FS_IOCTL_DEV
)

DEFAULT_READ_ONLY_PATHS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/etc",
    "/opt",
    "/proc/self",
    "/proc/cpuinfo",
    "/proc/meminfo",
    "/proc/stat",
)
DEFAULT_DEVICE_PATHS: tuple[str, ...] = ("/dev",)


class LandlockError(OSError):
    """Raised when a Landlock ruleset cannot be created or enforced."""


def handled_fs_mask(abi: int) -> int:
    """All filesystem rights the kernel understands for ``abi`` (all of them get *handled*)."""
    if abi < 1:
        return 0
    mask = _FS_ABI1
    if abi >= 2:
        mask |= ACCESS_FS_REFER
    if abi >= 3:
        mask |= ACCESS_FS_TRUNCATE
    if abi >= 5:
        mask |= ACCESS_FS_IOCTL_DEV
    return mask


def handled_net_mask(abi: int) -> int:
    return ACCESS_NET_BIND_TCP | ACCESS_NET_CONNECT_TCP if abi >= 4 else 0


def scoped_mask(abi: int) -> int:
    return SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if abi >= 6 else 0


def pack_ruleset_attr(abi: int) -> bytes:
    """Serialise ``struct landlock_ruleset_attr`` sized for the running ABI."""
    if abi >= 6:
        return struct.pack("=QQQ", handled_fs_mask(abi), handled_net_mask(abi), scoped_mask(abi))
    if abi >= 4:
        return struct.pack("=QQ", handled_fs_mask(abi), handled_net_mask(abi))
    return struct.pack("=Q", handled_fs_mask(abi))


def pack_path_beneath_attr(allowed_access: int, parent_fd: int) -> bytes:
    """Serialise the packed ``struct landlock_path_beneath_attr`` (u64 + s32)."""
    return struct.pack("=Qi", allowed_access, parent_fd)


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def abi_version() -> int:
    """Return the kernel's Landlock ABI version, or 0 when Landlock is unavailable."""
    if not sys.platform.startswith("linux"):
        return 0
    try:
        libc = _libc()
        res = libc.syscall(
            SYS_LANDLOCK_CREATE_RULESET,
            ctypes.c_void_p(None),
            ctypes.c_size_t(0),
            ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
        )
    except (OSError, AttributeError):
        return 0
    return int(res) if res > 0 else 0


def restrict_to(
    read_write_paths: Iterable[str],
    read_only_paths: Iterable[str] = DEFAULT_READ_ONLY_PATHS,
    device_paths: Iterable[str] = DEFAULT_DEVICE_PATHS,
) -> int:
    """Irreversibly confine the *current* process (and future children). Returns the ABI.

    Missing paths are silently skipped. Raises :class:`LandlockError` on any failure so the
    caller can fail closed.
    """
    abi = abi_version()
    if abi < 1:
        raise LandlockError("Landlock is not supported by this kernel")

    fs_mask = handled_fs_mask(abi)
    libc = _libc()
    attr = pack_ruleset_attr(abi)
    attr_buf = ctypes.create_string_buffer(attr, len(attr))
    ruleset_fd = libc.syscall(
        SYS_LANDLOCK_CREATE_RULESET,
        attr_buf,
        ctypes.c_size_t(len(attr)),
        ctypes.c_uint32(0),
    )
    if ruleset_fd < 0:
        err = ctypes.get_errno()
        raise LandlockError(err, f"landlock_create_ruleset failed: {os.strerror(err)}")

    try:
        rules: list[tuple[str, int]] = []
        rules += [(p, fs_mask) for p in read_write_paths]
        rules += [(p, READ_ONLY_RIGHTS & fs_mask) for p in read_only_paths]
        rules += [(p, DEVICE_RIGHTS & fs_mask) for p in device_paths]
        for path, access in rules:
            _add_path_rule(libc, ruleset_fd, path, access)

        if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            raise LandlockError(err, f"prctl(NO_NEW_PRIVS) failed: {os.strerror(err)}")
        if libc.syscall(SYS_LANDLOCK_RESTRICT_SELF, ruleset_fd, ctypes.c_uint32(0)) != 0:
            err = ctypes.get_errno()
            raise LandlockError(err, f"landlock_restrict_self failed: {os.strerror(err)}")
    finally:
        os.close(ruleset_fd)
    return abi


def _add_path_rule(libc: ctypes.CDLL, ruleset_fd: int, path: str, access: int) -> None:
    try:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)  # type: ignore[attr-defined]
    except FileNotFoundError:
        return
    try:
        if not os.path.isdir(path):
            # Only file-scoped rights may be granted on a non-directory.
            access &= FILE_ONLY_RIGHTS
        if access == 0:
            return
        attr = pack_path_beneath_attr(access, fd)
        buf = ctypes.create_string_buffer(attr, len(attr))
        if libc.syscall(SYS_LANDLOCK_ADD_RULE, ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, buf, 0) != 0:
            err = ctypes.get_errno()
            raise LandlockError(err, f"landlock_add_rule({path}) failed: {os.strerror(err)}")
    finally:
        os.close(fd)
