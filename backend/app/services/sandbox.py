"""Containment helpers for EDA tool runs.

- ``resolve_in_workspace`` keeps every path a tool touches inside workspace/.
- ``without_network`` runs a subprocess in its own empty network namespace, so a
  simulation (cocotb Python, Verilator ``$system``) cannot upload or download data.
"""

import functools
import os
import shutil
import subprocess
from pathlib import Path

# Escape hatch for machines without unprivileged user namespaces. Off by default: fail closed.
ALLOW_NETWORK_ENV = "HW_SANDBOX_ALLOW_NETWORK"


class SandboxError(RuntimeError):
    """A tool run was refused because it could not be contained."""


def resolve_in_workspace(root: Path, rel_path: str) -> Path:
    """Resolve rel_path under root, refusing absolute paths and anything that escapes root."""
    root = root.resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        raise SandboxError(f"Path escapes workspace: {rel_path}")
    return target


@functools.cache
def _unshare_works() -> bool:
    unshare = shutil.which("unshare")
    if not unshare:
        return False
    probe = subprocess.run(
        [unshare, "--net", "--map-root-user", "true"],
        capture_output=True,
        check=False,
        timeout=10,
    )
    return probe.returncode == 0


def without_network(cmd: list[str]) -> list[str]:
    """Wrap cmd so it runs with no network access (loopback only, and it is down)."""
    if _unshare_works():
        return ["unshare", "--net", "--map-root-user", "--", *cmd]
    if os.getenv(ALLOW_NETWORK_ENV) == "1":
        return cmd
    raise SandboxError(
        "Cannot isolate the tool from the network: `unshare --net --map-root-user` is not "
        f"available. Enable unprivileged user namespaces, or set {ALLOW_NETWORK_ENV}=1 to run "
        "tools with network access."
    )
