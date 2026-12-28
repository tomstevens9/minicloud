"""Kills real servers at the moments that matter, and looks for lost or inconsistent data.

`make crash` runs this for as long as you like, and test_crashes.py runs a few fixed cases.

- `launcher.py` runs the unmodified program and stops it at a chosen point.
- `server.py` starts and stops it, and `podman.py` stands in for Podman, so that events reach
  functions without containers.
- `operations.py` has what a client can do, and what must be true afterwards.
- `observe.py` finds out what is true.
- `cases.py` puts these together: random operations, a kill, a restart and a comparison.

SIGKILL is not a power cut. The kernel still writes everything that the program had passed to it, so
a missing flush goes unnoticed here. `flushes.py` looks for those, with strace.
"""
