"""In-sandbox launcher: apply rlimits (+ Landlock) to itself, then ``execve`` the job command.

Invoked by the executor as::

    python -I -m sandbox_executor._launcher '<json config>' -- /bin/bash -c '<command>'

``-I`` (isolated mode) keeps the job workspace (cwd) off ``sys.path``, so a user-supplied file
can never shadow this module before confinement is in place. Using a separate exec step (rather
than ``preexec_fn``) keeps the parent server thread-safe.

Exit code 126 means the sandbox itself could not be set up (fail closed).
"""

from __future__ import annotations

import json
import os
import resource
import sys

SETUP_FAILURE_EXIT_CODE = 126

_RLIMIT_NAMES = {
    "cpu": "RLIMIT_CPU",
    "fsize": "RLIMIT_FSIZE",
    "core": "RLIMIT_CORE",
    "as": "RLIMIT_AS",
    "nproc": "RLIMIT_NPROC",
    "nofile": "RLIMIT_NOFILE",
}


def _apply_rlimits(limits: dict[str, int]) -> None:
    for key, value in limits.items():
        name = _RLIMIT_NAMES.get(key)
        if name is None or not hasattr(resource, name):
            continue
        res = getattr(resource, name)
        _soft, hard = resource.getrlimit(res)
        new = value if hard == resource.RLIM_INFINITY else min(value, hard)
        try:
            resource.setrlimit(res, (new, new))
        except (ValueError, OSError):
            # Some limits (e.g. RLIMIT_AS on macOS) are not enforceable; keep the soft cap only.
            resource.setrlimit(res, (new, hard))


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        print("usage: _launcher <json-config> -- <argv...>", file=sys.stderr)
        return SETUP_FAILURE_EXIT_CODE
    try:
        config = json.loads(argv[0])
        _apply_rlimits(config.get("rlimits", {}))
        if config.get("landlock"):
            from sandbox_executor.landlock import restrict_to

            restrict_to(
                read_write_paths=config["rw_paths"],
                read_only_paths=config["ro_paths"],
                device_paths=config["dev_paths"],
            )
    except Exception as exc:  # fail closed: never run the command unconfined
        print(f"[sandbox] isolation setup failed: {exc}", file=sys.stderr)
        return SETUP_FAILURE_EXIT_CODE

    cmd = argv[2:]
    try:
        os.execvp(cmd[0], cmd)
    except OSError as exc:
        print(f"[sandbox] exec failed: {exc}", file=sys.stderr)
        return SETUP_FAILURE_EXIT_CODE
    return SETUP_FAILURE_EXIT_CODE  # pragma: no cover - execvp does not return


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
