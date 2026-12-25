"""Starts a real minicloud server and points unmodified boto3 clients at it.

The server is launched the way a user would launch it, so this file defines the command line
the implementation has to provide:

    python -m minicloud --data-dir DIR --port PORT --management-port PORT [--min-free-mib MIB]

The admin key comes from MINICLOUD_ADMIN_ACCESS_KEY_ID and MINICLOUD_ADMIN_SECRET_ACCESS_KEY.
Environment variables keep the secret out of the process list. MINICLOUD_REGION optionally
replaces the default region.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

import boto3
import pytest
from mypy_boto3_iam import IAMClient
from mypy_boto3_s3 import S3Client

HOST = "127.0.0.1"
# The server's default region. See "Decisions made" in SPEC.md.
REGION = "home-1"
ADMIN_ACCESS_KEY_ID = "AKIAMINICLOUDADMIN00"
ADMIN_SECRET_ACCESS_KEY = "minicloud-acceptance-test-secret-key"

START_TIMEOUT_SECONDS = 15
STOP_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Server:
    endpoint_url: str
    management_url: str
    process_id: int
    data_dir: Path
    log_path: Path
    access_key_id: str = ADMIN_ACCESS_KEY_ID
    secret_access_key: str = ADMIN_SECRET_ACCESS_KEY

    def client(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> S3Client:
        """A new boto3 client with only the endpoint, region and credentials set."""
        return boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def iam(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> IAMClient:
        """The same as client(), but for IAM."""
        return boto3.client(
            "iam",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def create_user(self, name: str | None = None) -> User:
        """A new user with one access key and no permissions."""
        admin = self.iam()
        name = name or f"user-{uuid.uuid4().hex}"
        admin.create_user(UserName=name)
        key = admin.create_access_key(UserName=name)["AccessKey"]
        return User(self, name, key["AccessKeyId"], key["SecretAccessKey"])

    def kill(self) -> None:
        """Stop the server at once, with no chance to clean up."""
        os.kill(self.process_id, signal.SIGKILL)


@dataclass(frozen=True)
class User:
    """An IAM user, with an access key of its own."""

    server: Server
    name: str
    access_key_id: str
    secret_access_key: str

    def s3(self) -> S3Client:
        return self.server.client(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def iam(self) -> IAMClient:
        return self.server.iam(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def set_policy(self, *statements: Mapping[str, object], name: str = "policy") -> None:
        """Create or replace one of the user's inline policies."""
        document = {"Version": "2012-10-17", "Statement": statements}
        self.server.iam().put_user_policy(
            UserName=self.name, PolicyName=name, PolicyDocument=json.dumps(document)
        )


@dataclass(frozen=True)
class Installation:
    """A data directory that outlives the servers started on it."""

    data_dir: Path
    log_path: Path

    def run(
        self, *, region: str | None = None, min_free_mib: int | None = None
    ) -> AbstractContextManager[Server]:
        """Start a server on this data directory, and stop it when the block ends.

        It refuses uploads that would leave less than `min_free_mib` free on the disk.
        """
        settings = {} if region is None else {"MINICLOUD_REGION": region}
        arguments = [] if min_free_mib is None else ["--min-free-mib", str(min_free_mib)]
        return _run_server(self.data_dir, self.log_path, settings, arguments)


def _free_ports() -> tuple[int, int]:
    # Both are held at once, so that they are different.
    with socket.socket() as first, socket.socket() as second:
        first.bind((HOST, 0))
        second.bind((HOST, 0))
        return first.getsockname()[1], second.getsockname()[1]


def _wait_until_listening(process: subprocess.Popen[bytes], port: int, log_path: Path) -> None:
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(
                f"minicloud exited with status {process.returncode} before accepting "
                f"connections. Its output:\n{log_path.read_text()}",
                pytrace=False,
            )
        try:
            with socket.create_connection((HOST, port), timeout=1):
                return
        except OSError:
            time.sleep(0.05)
    pytest.fail(
        f"minicloud did not accept connections on port {port} within "
        f"{START_TIMEOUT_SECONDS} seconds. Its output:\n{log_path.read_text()}",
        pytrace=False,
    )


@contextmanager
def _run_server(
    data_dir: Path,
    log_path: Path,
    settings: Mapping[str, str] = MappingProxyType({}),
    arguments: Sequence[str] = (),
) -> Iterator[Server]:
    port, management_port = _free_ports()
    command = [sys.executable, "-m", "minicloud", "--data-dir", str(data_dir)]
    command += ["--port", str(port), "--management-port", str(management_port), *arguments]
    env = os.environ | {
        "MINICLOUD_ADMIN_ACCESS_KEY_ID": ADMIN_ACCESS_KEY_ID,
        "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": ADMIN_SECRET_ACCESS_KEY,
        **settings,
    }
    with log_path.open("ab") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        _wait_until_listening(process, port, log_path)
        _wait_until_listening(process, management_port, log_path)
        yield Server(
            f"http://{HOST}:{port}",
            f"http://{HOST}:{management_port}",
            process.pid,
            data_dir,
            log_path,
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest.fixture(scope="session", autouse=True)
def _ignore_developer_aws_config() -> Iterator[None]:
    """Stop AWS settings on the developer's machine from changing how boto3 behaves."""
    with pytest.MonkeyPatch.context() as patch:
        for name in list(os.environ):
            if name.startswith("AWS_"):
                patch.delenv(name)
        patch.setenv("AWS_CONFIG_FILE", os.devnull)
        patch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
        yield


@pytest.fixture(scope="session")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    """One server with an empty data directory, shared by the whole test run."""
    root = tmp_path_factory.mktemp("minicloud")
    data_dir = root / "data"
    data_dir.mkdir()
    with _run_server(data_dir, root / "server.log") as running:
        yield running


@pytest.fixture(scope="session")
def s3(server: Server) -> S3Client:
    """A boto3 client with only the endpoint, region and credentials set."""
    return boto3.client(
        "s3",
        endpoint_url=server.endpoint_url,
        region_name=REGION,
        aws_access_key_id=ADMIN_ACCESS_KEY_ID,
        aws_secret_access_key=ADMIN_SECRET_ACCESS_KEY,
    )


@pytest.fixture(scope="session")
def iam(server: Server) -> IAMClient:
    """A boto3 client for IAM, signed in as the admin."""
    return server.iam()


@pytest.fixture
def user(server: Server) -> User:
    """A new user with one access key and no permissions."""
    return server.create_user()


@pytest.fixture
def installation(tmp_path: Path) -> Iterator[Installation]:
    """An empty data directory for tests that stop, restart or inspect their own server."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    yield Installation(data_dir, tmp_path / "server.log")
    # pytest keeps temporary directories from recent runs, and these can hold a gigabyte.
    shutil.rmtree(data_dir)


@pytest.fixture
def bucket_name() -> str:
    """A valid name that no other test uses. The bucket does not exist yet."""
    return f"test-{uuid.uuid4().hex}"


@pytest.fixture
def bucket(s3: S3Client, bucket_name: str) -> str:
    """The name of a new, empty bucket."""
    s3.create_bucket(Bucket=bucket_name)
    return bucket_name
