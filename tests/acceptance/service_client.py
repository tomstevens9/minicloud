"""Services that run a small program, for the tests that look at what happens to it.

The image is the one that functions run in, because it is on the machine already and has Python. It
is pushed to the server's own registry first, as one that was built on the machine would be.
"""

from __future__ import annotations

import base64
import io
import json
import tarfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from conftest import Server
    from mypy_boto3_ecr import ECRClient

CLUSTER = "home"
ONE_AT_A_TIME = {"minimumHealthyPercent": 0, "maximumPercent": 100}
WAIT = "import time\nwhile True: time.sleep(1)"


def wait_until[T](condition: Callable[[], T], what: str, within_seconds: float = 60) -> T:
    """Wait until something is true, and return it. An error of a client means not yet."""
    deadline = time.monotonic() + within_seconds
    while True:
        with suppress(ClientError):
            if found := condition():
                return found
        assert time.monotonic() < deadline, f"not within {within_seconds} seconds: {what}"
        time.sleep(0.2)


def push_image(
    server: Server, podman: Callable[..., str], source: str, ecr: ECRClient | None = None
) -> str:
    """Push an image from this machine to a new repository. Return its name there."""
    ecr = ecr or server.ecr()
    repository = f"image-{uuid.uuid4().hex}"
    ecr.create_repository(repositoryName=repository)
    [data] = ecr.get_authorization_token()["authorizationData"]
    credentials = base64.b64decode(data["authorizationToken"]).decode()
    image = f"{urlsplit(data['proxyEndpoint']).netloc}/{repository}:latest"
    podman("push", "--quiet", "--tls-verify=false", f"--creds={credentials}", source, image)
    return image


def write_tar(path: Path, name: str, content: str, owner: int) -> None:
    """A tar file with one file, which belongs to a user that this machine need not have."""
    member = tarfile.TarInfo(name)
    member.uid, member.size = owner, len(content.encode())
    with tarfile.open(path, "w") as tar:
        tar.addfile(member, io.BytesIO(content.encode()))


def allow_secret(server: Server, name: str) -> str:
    """A role that may read one parameter."""
    trust = {
        "Effect": "Allow",
        "Principal": {"Service": "ecs-tasks.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }
    role = f"execution-{time.time_ns()}"
    iam = server.iam()
    created = iam.create_role(
        RoleName=role,
        AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": trust}),
    )
    statement = {
        "Effect": "Allow",
        "Action": "ssm:GetParameters",
        "Resource": f"arn:aws:ssm:home-1:000000000000:parameter{name}",
    }
    iam.put_role_policy(
        RoleName=role,
        PolicyName="read",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": statement}),
    )
    return created["Role"]["Arn"]


def container(image: str, source: str = WAIT, **settings: Any) -> dict[str, Any]:
    """A container that runs a program in Python."""
    return {
        "name": "main",
        "image": image,
        "memory": 64,
        "entryPoint": ["python3", "-u", "-c"],
        "command": [source],
        "stopTimeout": 2,
        **settings,
    }


@dataclass(frozen=True)
class Service:
    server: Server
    podman: Callable[..., str]
    name: str

    @classmethod
    def create(
        cls,
        server: Server,
        podman: Callable[..., str],
        *containers: Mapping[str, Any],
        wait: bool = True,
        **settings: Any,
    ) -> Service:
        """Create a service, and wait until its task runs unless told not to."""
        service = cls(server, podman, f"service-{uuid.uuid4().hex}")
        server.ecs().create_cluster(clusterName=CLUSTER)
        given: Any = {
            "cluster": CLUSTER,
            "serviceName": service.name,
            "taskDefinition": service.register(*containers, **settings),
            "desiredCount": 1,
            "deploymentConfiguration": ONE_AT_A_TIME,
        }
        server.ecs().create_service(**given)
        if wait:
            service.wait_for_task()
        return service

    def on(self, server: Server) -> Service:
        """The same service, once another server runs on its data."""
        return Service(server, self.podman, self.name)

    def register(self, *containers: Mapping[str, Any], **settings: Any) -> str:
        """A new revision of its task definition."""
        given: Any = {
            "family": self.name,
            "networkMode": "awsvpc",
            "containerDefinitions": containers,
            **settings,
        }
        definition = self.server.ecs().register_task_definition(**given)["taskDefinition"]
        return definition["taskDefinitionArn"]

    def update(self, **changes: Any) -> None:
        self.server.ecs().update_service(cluster=CLUSTER, service=self.name, **changes)

    def describe(self) -> dict[str, Any]:
        found: Any = self.server.ecs().describe_services(cluster=CLUSTER, services=[self.name])
        [service] = found["services"]
        return dict(service)

    def tasks(self, status: str = "RUNNING") -> list[dict[str, Any]]:
        """Its tasks that should be running, or those that were stopped."""
        ecs = self.server.ecs()
        wanted: Any = {"cluster": CLUSTER, "serviceName": self.name, "desiredStatus": status}
        arns = ecs.list_tasks(**wanted)["taskArns"]
        found: Any = ecs.describe_tasks(cluster=CLUSTER, tasks=arns)["tasks"] if arns else []
        return list(found)

    def wait_for_task(self, *, other_than: str = "", within_seconds: float = 60) -> str:
        """Wait until a task runs, and return its ARN."""

        def running() -> str:
            for task in self.tasks():
                if task["lastStatus"] == "RUNNING" and task["taskArn"] != other_than:
                    return str(task["taskArn"])
            return ""

        return wait_until(running, "a task is running", within_seconds)

    def wait_for_stopped_task(self) -> dict[str, Any]:
        """Wait until a task has stopped, and return the last one."""

        def stopped() -> dict[str, Any]:
            found = [task for task in self.tasks("STOPPED") if task["lastStatus"] == "STOPPED"]
            return max(found, key=lambda task: task["stoppedAt"], default={})

        return wait_until(stopped, "a task has stopped")

    def containers(self) -> list[str]:
        """The IDs of everything that Podman has for it, including what has stopped."""
        label = f"label=minicloud.service={CLUSTER}/{self.name}"
        return self.podman("ps", "--all", "--quiet", "--filter", label).split()

    def container_id(self, name: str = "main") -> str:
        labels = ["--filter", f"label=minicloud.service={CLUSTER}/{self.name}"]
        labels += ["--filter", f"label=minicloud.container={name}"]
        [found] = self.podman("ps", "--quiet", "--no-trunc", *labels).split()
        return found

    def run(self, source: str, *arguments: str, name: str = "main") -> Any:
        """Run a program in one of its containers, which prints JSON."""
        command = ["python3", "-c", source, *arguments]
        return json.loads(self.podman("exec", self.container_id(name), *command))


def connect(service: Service, addresses: Sequence[tuple[str, int]]) -> dict[str, bool]:
    """Which addresses a container of the service can connect to."""
    source = """
import json, socket, sys
def works(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
    except OSError:
        return False
    return True
print(json.dumps({f"{host} {port}": works(host, port) for host, port in json.loads(sys.argv[1])}))
"""
    found: dict[str, bool] = service.run(source, json.dumps(addresses))
    return found
