"""Stands in for Podman, so that events reach a function without a container.

It writes down each event that it gets, and then answers as the supervisor in the container would.
The file `podman-mode` says whether the function works, fails, or can't be started.
"""

import json
import os
import sys
from pathlib import Path

MODES = ("works", "fails", "unavailable")


def main() -> None:
    directory = Path(sys.argv[1])
    mode = (directory / "podman-mode").read_text()
    if mode == "unavailable":
        sys.exit(125)
    if sys.argv[2] == "images":
        print("an-image")
    if sys.argv[2] != "run":
        return
    task = json.loads(sys.stdin.buffer.readline())
    entry = {"id": task["request_id"], "event": json.loads(sys.stdin.buffer.read())}
    log = os.open(directory / "delivered", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.write(log, json.dumps(entry).encode() + b"\n")
    print(json.dumps({"limited": True, "failed": mode == "fails", "log": ""}))
    print(json.dumps({"errorType": "Failure", "errorMessage": "as requested"}))


if __name__ == "__main__":
    main()
