"""For tests whose machine is a container that runs systemd, with other containers inside it."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path


def wait_for_controllers(name: str) -> None:
    """Call this after a machine has started, before anything else runs in it.

    Until systemd has turned the controllers on, `podman exec` puts its process in the top control
    group of the machine. The kernel then refuses to turn them on, and systemd doesn't try again. No
    container in the machine can start after that, because its memory can't be limited.
    """
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    command = [program, "inspect", "--format={{.State.Pid}}", name]
    process = subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()
    # systemd moves itself from the top group to this one.
    group = Path(f"/proc/{process}/cgroup").read_text().strip().split(":", 2)[2]
    top = Path("/sys/fs/cgroup") / group.removesuffix("/init.scope").lstrip("/")
    deadline = time.monotonic() + 60
    while "memory" not in (top / "cgroup.subtree_control").read_text().split():
        assert time.monotonic() < deadline, f"systemd has not turned on the controllers of {top}"
        time.sleep(0.02)
