"""Pushing and pulling with unmodified Docker and Podman.

SPEC.md, milestone 12. Docker's daemon runs in a container of Podman's, so these tests need only
Podman. It shares this machine's network, because the servers listen only on 127.0.0.1.
"""

from __future__ import annotations

import base64
import os
import re
import secrets
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from subprocess import DEVNULL, Popen
from types import MappingProxyType
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from image_client import stored_bytes
from mypy_boto3_ecr import ECRClient

if TYPE_CHECKING:
    from conftest import Installation, Server, User

# Long, because the first test also fetches Docker.
pytestmark = pytest.mark.timeout(400)

DOCKER = "docker.io/library/docker:29-dind"
ARN = "arn:aws:ecr:home-1:000000000000:repository"

MIB = 1024 * 1024


def succeed(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@dataclass(frozen=True)
class Tool:
    """Docker or Podman, with images and passwords of its own."""

    command: Sequence[str]
    folder: Path
    """For files. The tool finds it under the same name, wherever it runs."""
    plain_http: Sequence[str] = ()
    """What it needs to be told. Docker always accepts plain HTTP from 127.0.0.1."""
    environment: Mapping[str, str] = MappingProxyType({})

    def run(self, *arguments: str, input: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command, *arguments],
            check=False,
            input=input,
            capture_output=True,
            text=True,
            env=os.environ | self.environment,
        )

    def login(self, ecr: ECRClient) -> str:
        """Sign in as the guide says. Return the registry's address."""
        [data] = ecr.get_authorization_token()["authorizationData"]
        user, password = base64.b64decode(data["authorizationToken"]).decode().split(":")
        address = urlsplit(data["proxyEndpoint"]).netloc
        options = [*self.plain_http, "--username", user, "--password-stdin"]
        succeed(self.run("login", *options, address, input=password))
        return address

    def build(self, image: str, contents: str, size: int = 0, base: str = "scratch") -> None:
        """An image with `contents` in the file /contents, and a layer of `size` MiB."""
        context = self.folder / uuid.uuid4().hex
        context.mkdir()
        recipe = [f"FROM {base}"]
        if size:
            with (context / "large").open("wb") as file:
                for _ in range(size):
                    file.write(secrets.token_bytes(MIB))
            recipe.append("COPY large /large")
        (context / "contents").write_text(contents)
        recipe.append("COPY contents /contents")
        (context / "Dockerfile").write_text("\n".join(recipe))
        succeed(self.run("build", "--quiet", "--tag", image, str(context)))
        shutil.rmtree(context)

    def push(self, image: str) -> subprocess.CompletedProcess[str]:
        return self.run("push", *self.plain_http, image)

    def pull(self, image: str) -> subprocess.CompletedProcess[str]:
        return self.run("pull", *self.plain_http, image)

    def contents(self, image: str) -> str:
        """What build() put in an image."""
        container = succeed(self.run("create", image, "command")).strip()
        target = self.folder / container
        succeed(self.run("cp", f"{container}:/contents", str(target)))
        succeed(self.run("rm", container))
        return target.read_text()


@pytest.fixture(scope="module")
def docker(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Tool]:
    folder = tmp_path_factory.mktemp("docker")
    program = _podman_program()
    name = f"minicloud-test-docker-{uuid.uuid4().hex}"
    # Without a volume there, the container's start script hides what is in /tmp, maybe the folder.
    volumes = ["--volume=/tmp", f"--volume={folder}:{folder}"]
    options = ["--detach", "--privileged", "--network=host", *volumes]
    # Only pushing and pulling need the network, so nothing about this machine's is changed.
    daemon = ["dockerd", "--host=unix:///var/run/docker.sock", "--bridge=none"]
    daemon += ["--iptables=false", "--ip6tables=false"]
    started = [program, "run", *options, "--name", name, DOCKER, *daemon]
    succeed(subprocess.run(started, check=False, capture_output=True, text=True))
    tool = Tool([program, "exec", "--interactive", name, "docker"], folder)
    try:
        deadline = time.monotonic() + 60
        while (result := tool.run("info")).returncode:
            assert time.monotonic() < deadline, result.stderr
            time.sleep(0.2)
        yield tool
    finally:
        removal = [program, "rm", "--force", "--volumes", "--time", "1", name]
        succeed(subprocess.run(removal, check=False, capture_output=True, text=True))


@pytest.fixture(scope="module")
def podman(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Tool]:
    folder = tmp_path_factory.mktemp("podman")
    program = _podman_program()
    store = ["--root", str(folder / "root"), "--runroot", str(folder / "run")]
    yield Tool(
        [program, *store],
        folder,
        plain_http=["--tls-verify=false"],
        environment={"REGISTRY_AUTH_FILE": str(folder / "auth.json")},
    )
    # The files belong to users that only Podman can act for.
    removal = [program, "unshare", "rm", "-rf", str(folder)]
    succeed(subprocess.run(removal, check=False, capture_output=True, text=True))


def _podman_program() -> str:
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    return program


@pytest.fixture(params=["docker", "podman"])
def tool(request: pytest.FixtureRequest) -> Tool:
    found: Tool = request.getfixturevalue(request.param)
    return found


def test_push_and_pull(server: Server, ecr: ECRClient, tool: Tool) -> None:
    address, repository = tool.login(ecr), server.create_repository()
    image = f"{address}/{repository}"
    tool.build(f"{image}:first", "first", size=1)
    # The second shares a layer with it.
    tool.build(f"{image}:second", "second", base=f"{image}:first")
    for tag in ("first", "second", "first"):
        succeed(tool.push(f"{image}:{tag}"))

    tags = {
        tag
        for entry in ecr.describe_images(repositoryName=repository)["imageDetails"]
        for tag in entry.get("imageTags", [])
    }
    assert tags == {"first", "second"}
    succeed(tool.run("rmi", "--force", f"{image}:first", f"{image}:second"))
    for tag in ("first", "second"):
        succeed(tool.pull(f"{image}:{tag}"))
        assert tool.contents(f"{image}:{tag}") == tag


def test_what_a_user_may_not_do(server: Server, ecr: ECRClient, user: User, tool: Tool) -> None:
    image = f"{tool.login(ecr)}/{server.create_repository()}:latest"
    tool.build(image, "original")
    succeed(tool.push(image))
    repository = image.partition("/")[2].partition(":")[0]
    pull = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    user.set_policy(
        {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
        {"Effect": "Allow", "Action": pull, "Resource": f"{ARN}/{repository}"},
    )

    tool.login(user.ecr())
    succeed(tool.pull(image))
    tool.build(image, "changed")
    refused = tool.push(image)
    assert refused.returncode
    assert re.search("not authorized|denied", refused.stderr + refused.stdout, re.IGNORECASE)

    succeed(tool.run("rmi", "--force", image))
    succeed(tool.pull(image))
    assert tool.contents(image) == "original"


def test_large_image(installation: Installation, docker: Tool, podman: Tool) -> None:
    """From Docker to Podman, with a push that is interrupted, and little memory."""
    with installation.run() as server:
        ecr, repository = server.ecr(), server.create_repository()
        address = docker.login(ecr)
        image = f"{address}/{repository}:latest"
        docker.build(image, "large", size=1024)

        # Docker stops a push when whoever asked for it goes away.
        interrupted = Popen([*docker.command, "push", image], stdout=DEVNULL, stderr=DEVNULL)
        while stored_bytes(server.data_dir) < 50 * MIB:
            assert interrupted.poll() is None, "Docker pushed nothing"
            time.sleep(0.05)
        # Ending `podman exec` would leave it running in the container.
        *in_container, _ = docker.command
        subprocess.run([*in_container, "pkill", "-f", "docker push"], check=True)
        assert interrupted.wait(timeout=30)
        time.sleep(1)
        arrived = stored_bytes(server.data_dir)
        assert arrived < 1024 * MIB
        time.sleep(1)
        assert stored_bytes(server.data_dir) == arrived
        assert ecr.list_images(repositoryName=repository)["imageIds"] == []
        pushed = succeed(docker.push(image))
        [digest] = set(re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed))
        succeed(docker.run("rmi", "--force", image))

        podman.login(ecr)
        succeed(podman.pull(image))
        [found] = ecr.describe_images(repositoryName=repository, imageIds=[{"imageTag": "latest"}])[
            "imageDetails"
        ]
        assert found["imageDigest"] == digest
        assert digest in succeed(podman.run("image", "inspect", image))
        assert podman.contents(image) == "large"
        succeed(podman.run("rmi", "--force", image))

        status = Path(f"/proc/{server.process_id}/status").read_text()
        [most] = re.findall(r"^VmHWM:\s+(\d+) kB$", status, re.MULTILINE)
        assert int(most) < 200 * 1024
