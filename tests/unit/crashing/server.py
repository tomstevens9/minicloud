"""Starts the program with launcher.py, tells it where to stop, and talks to it like a client."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from types import MappingProxyType
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from image_client import ImageClient, Reply
from mypy_boto3_ecr import ECRClient
from mypy_boto3_iam import IAMClient
from mypy_boto3_lambda import LambdaClient
from mypy_boto3_s3 import S3Client
from mypy_boto3_scheduler import EventBridgeSchedulerClient
from mypy_boto3_ssm import SSMClient

from crashing.operations import Operation, Refused, send

_HERE = Path(__file__).parent
_HOST = "127.0.0.1"
_KEY_ID, _SECRET = "crash-test-admin", "crash-test-secret"
_PATIENCE = 30


class Problem(Exception):
    """Something that must never happen."""


class Unanswered(Exception):
    """Whether the server has done something isn't known, because it stopped or failed."""


@dataclass(frozen=True)
class Order:
    """Where a process stops: at the `count`th point from now or, if there is a `point`, the
    `count`th time that it gets to that one. That can also be only the end of its name, such as
    "commit before"."""

    count: int
    how: str = "SIGKILL"
    """A signal, or PAUSE."""
    point: str | None = None
    within: float = 0
    """Not at the point itself, but this many seconds later, in the middle of what comes next."""


class Launched:
    """A process of the unmodified program, in a directory of its own for what is said to it."""

    def __init__(
        self,
        directory: Path,
        arguments: Sequence[str | Path],
        order: Order | None = None,
        environment: Mapping[str, str] = MappingProxyType({}),
        wrapper: Sequence[str] = (),
    ) -> None:
        """`wrapper` is a command that runs another."""
        directory.mkdir(exist_ok=True)
        self._directory = directory
        self._orders = 0
        self._points = directory / "points"
        self._points.unlink(missing_ok=True)
        self.log = directory / "log"
        self.order(order)
        command = [*wrapper, sys.executable, "-P", _HERE / "launcher.py", directory, *arguments]
        with self.log.open("ab") as log:
            self._process = subprocess.Popen(
                command, env=os.environ | environment, stdout=log, stderr=subprocess.STDOUT
            )

    def order(self, order: Order | None) -> None:
        """Replace the order. Points are counted from here."""
        self._orders += 1
        document = {"number": self._orders} | (vars(order) if order else {})
        new = self._directory / "order.new"
        new.write_text(json.dumps(document))
        new.rename(self._directory / "order")

    def resume(self) -> None:
        (self._directory / "resume").touch()

    def points(self) -> list[dict[str, Any]]:
        """Those that it has passed, in order."""
        if not self._points.exists():
            return []
        return [json.loads(line) for line in self._points.read_bytes().splitlines()]

    def stopped_at(self) -> tuple[str, int] | None:
        """The point where it followed the order, and which time that was since the order."""
        points = self.points()
        for position, point in enumerate(points):
            if point["stop"]:
                same = [
                    each
                    for each in points[: position + 1]
                    if (each["order"], each["point"]) == (point["order"], point["point"])
                ]
                return point["point"], len(same)
        return None

    @property
    def running(self) -> bool:
        return self._process.poll() is None

    def signal(self, number: signal.Signals) -> None:
        self._process.send_signal(number)

    def wait(self) -> int:
        try:
            return self._process.wait(_PATIENCE)
        except subprocess.TimeoutExpired:
            # This makes it write to the log what each of its threads is doing.
            self._process.send_signal(signal.SIGABRT)
            self._process.wait()
            name = self._directory.name
            raise Problem(f"{name} had not ended after {_PATIENCE} seconds") from None

    def kill(self) -> None:
        """Make sure that it is gone."""
        self._process.kill()
        self._process.wait()

    def log_end(self) -> str:
        return self.log.read_text(errors="replace")[-3000:]


class Server(Launched):
    def __init__(
        self,
        directory: Path,
        data_dir: Path,
        ports: tuple[int, int],
        order: Order | None = None,
        layer_delay: int = 3600,
        wrapper: Sequence[str] = (),
    ) -> None:
        """`directory` also has what podman.py uses."""
        self.data_dir = data_dir
        self.delivered = directory / "delivered"
        self._management_port = ports[1]
        programs = directory / "programs"
        run = directory / "run"
        for path in (programs, run):
            path.mkdir(parents=True, exist_ok=True)
        program = programs / "podman"
        command = f'"{sys.executable}" -IS "{_HERE / "podman.py"}" "{directory}"'
        program.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
        program.chmod(0o700)
        arguments: list[str | Path] = ["--data-dir", data_dir, "--port", str(ports[0])]
        arguments += ["--management-port", str(ports[1]), "--min-free-mib", "100"]
        arguments += ["--retry-delay", "1", "--unused-layer-delay", str(layer_delay)]
        environment = {
            "MINICLOUD_ADMIN_ACCESS_KEY_ID": _KEY_ID,
            "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": _SECRET,
            # Ours comes first, so that no real container is ever started.
            "PATH": f"{programs}:/usr/bin:/bin",
            "XDG_RUNTIME_DIR": str(run),
        }
        super().__init__(directory, arguments, order, environment, wrapper)

    def set_podman_mode(self, mode: str) -> None:
        new = self._directory / "podman-mode.new"
        new.write_text(mode)
        new.rename(self._directory / "podman-mode")

    def wait_until_healthy(self) -> bool:
        """Return whether it is, or has ended instead."""
        deadline = time.monotonic() + _PATIENCE
        problem = "no answer"
        while self.running:
            if time.monotonic() > deadline:
                raise Problem(f"the server is not healthy: {problem}")
            connection = HTTPConnection(_HOST, self._management_port, timeout=5)
            try:
                connection.request("GET", "/health")
                answer = connection.getresponse()
                if answer.status == 200:
                    return True
                problem = f"status {answer.status}"
            except (OSError, HTTPException) as error:
                problem = repr(error)
            finally:
                connection.close()
            time.sleep(0.01)
        return False


def free_ports() -> tuple[int, int]:
    with socket.socket() as first, socket.socket() as second:
        first.bind((_HOST, 0))
        second.bind((_HOST, 0))
        return first.getsockname()[1], second.getsockname()[1]


class Clients:
    """Those of the admin, and what the server has told them. They stay after it is restarted."""

    def __init__(self, port: int) -> None:
        self._endpoint = f"http://{_HOST}:{port}"
        self.uploads: dict[str, tuple[str, str, str]] = {}
        """By label: the bucket, key and ID."""
        self.access_keys: dict[str, tuple[str, str]] = {}
        """By label: the ID and secret."""

    def client(self, service: Any, key: tuple[str, str] = (_KEY_ID, _SECRET)) -> Any:
        # A repeated request would hide whether the first one had an effect.
        config = Config(retries={"total_max_attempts": 1}, read_timeout=_PATIENCE)
        return boto3.client(
            service,
            endpoint_url=self._endpoint,
            region_name="home-1",
            aws_access_key_id=key[0],
            aws_secret_access_key=key[1],
            config=config,
        )

    @cached_property
    def s3(self) -> S3Client:
        client: S3Client = self.client("s3")
        return client

    @cached_property
    def iam(self) -> IAMClient:
        client: IAMClient = self.client("iam")
        return client

    @cached_property
    def functions(self) -> LambdaClient:
        client: LambdaClient = self.client("lambda")
        return client

    @cached_property
    def scheduler(self) -> EventBridgeSchedulerClient:
        client: EventBridgeSchedulerClient = self.client("scheduler")
        return client

    @cached_property
    def ssm(self) -> SSMClient:
        client: SSMClient = self.client("ssm")
        return client

    @cached_property
    def ecr(self) -> ECRClient:
        client: ECRClient = self.client("ecr")
        return client

    @cached_property
    def _images(self) -> ImageClient:
        return ImageClient.sign_in(self.ecr)

    def upload(self, label: str) -> tuple[str, str, str]:
        if label not in self.uploads:
            raise Refused("this upload was never started")
        return self.uploads[label]

    def registry(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Mapping[str, str] = MappingProxyType({}),
        *,
        allow: int = 0,
    ) -> Reply:
        """A request of the registry protocol, which must succeed unless its status is `allow`."""
        reply = self._images.send(method, path, body, headers)
        if reply.status >= 500:
            raise Unanswered(str(reply))
        if reply.status >= 400 and reply.status != allow:
            raise Refused(str(reply))
        return reply

    def perform(self, operation: Operation) -> None:
        """Raise Refused if the server won't, and Unanswered if nobody knows whether it has."""
        try:
            send(self, operation)
        except ClientError as error:
            status = error.response["ResponseMetadata"]["HTTPStatusCode"]
            raise (Unanswered if status >= 500 else Refused)(str(error)) from None
        except (BotoCoreError, HTTPException, OSError) as error:
            raise Unanswered(repr(error)) from None
