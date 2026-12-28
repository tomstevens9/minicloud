"""What happens to the containers of a service.

SPEC.md, milestone 13. test_services.py is about the API, and test_service_durability.py about what
outlives a kill.
"""

from __future__ import annotations

import base64
import re
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ClientError
from service_client import (
    CLUSTER,
    Service,
    allow_secret,
    connect,
    container,
    push_image,
    wait_until,
)

if TYPE_CHECKING:
    from conftest import Database, Installation, Server

pytestmark = [pytest.mark.timeout(240), pytest.mark.usefixtures("function_runtime")]

SECRET = "recognisable-5ecret"
SHARED = {"scope": "shared", "autoprovision": True, "driver": "local"}
READ_ENVIRONMENT = "import json, os; print(json.dumps(dict(os.environ)))"


@pytest.fixture
def image(server: Server, podman: Callable[..., str], runtime_image: str) -> Iterator[str]:
    name = push_image(server, podman, runtime_image)
    yield name
    podman("rmi", "--force", "--ignore", name)


@pytest.fixture
def create(server: Server, podman: Callable[..., str]) -> Iterator[Callable[..., Service]]:
    """Creates services on the shared server, which end with the test."""
    created: list[Service] = []

    def create_one(*containers: Any, **settings: Any) -> Service:
        created.append(Service.create(server, podman, *containers, **settings))
        return created[-1]

    yield create_one
    for service in created:
        if service.describe()["status"] == "ACTIVE":
            server.ecs().delete_service(cluster=CLUSTER, service=service.name, force=True)


def test_task_runs_as_described(create: Callable[..., Service], image: str) -> None:
    service = create(
        container(
            image,
            environment=[{"name": "GREETING", "value": "hello {there}"}],
            workingDirectory="/usr/lib",
            user="1000:1000",
        )
    )
    source = "import json, os; print(json.dumps([os.getcwd(), os.getuid()]))"
    assert service.run(READ_ENVIRONMENT)["GREETING"] == "hello {there}"
    assert service.run(source) == ["/usr/lib", 1000]

    [task] = service.tasks()
    described = service.describe()
    assert (described["runningCount"], described["pendingCount"]) == (1, 0)
    assert task["taskDefinitionArn"] == described["taskDefinition"]
    assert task["group"] == f"service:{service.name}"
    assert (task["launchType"], task["desiredStatus"]) == ("EC2", "RUNNING")
    [found] = task["containers"]
    assert (found["name"], found["image"], found["lastStatus"]) == ("main", image, "RUNNING")
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", found["imageDigest"])


def test_essential_container_takes_the_task_down(
    create: Callable[..., Service], image: str
) -> None:
    service = create(container(image), container(image, name="side", essential=False))
    first = service.wait_for_task()
    # One that isn't essential may end.
    service.podman("kill", service.container_id("side"))
    time.sleep(2)
    assert [task["taskArn"] for task in service.tasks()] == [first]

    service.podman("kill", service.container_id())
    second = service.wait_for_task(other_than=first)
    stopped = service.wait_for_stopped_task()
    assert stopped["taskArn"] == first != second
    assert stopped["stopCode"] == "EssentialContainerExited"
    exit_codes = {one["name"]: one["exitCode"] for one in stopped["containers"]}
    assert exit_codes["main"] == 137


def test_program_that_always_fails_is_started_ever_more_slowly(
    create: Callable[..., Service], image: str
) -> None:
    service = create(container(image, "raise SystemExit(3)"), wait=False)
    wait_until(lambda: len(service.tasks("STOPPED")) >= 4, "four tasks have failed", 90)
    stopped = sorted(service.tasks("STOPPED"), key=lambda task: task["createdAt"])
    starts = [task["createdAt"] for task in stopped]
    waits = [(after - before).total_seconds() for before, after in pairwise(starts)]
    assert waits[2] > waits[0]
    assert {one["exitCode"] for task in stopped for one in task["containers"]} == {3}
    assert service.describe()["events"]


def test_update_stops_the_old_task_first(create: Callable[..., Service], image: str) -> None:
    """Both would need the same volume."""
    volume = {"name": "data", "dockerVolumeConfiguration": SHARED}
    source = """
import fcntl, time
file = open("/data/lock", "w")
fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
time.sleep(1000)
"""
    mounts = [{"sourceVolume": "data", "containerPath": "/data"}]
    main = container(image, source, mountPoints=mounts)
    service = create(main, volumes=[volume])
    first = service.wait_for_task()
    newer = service.register(
        main | {"environment": [{"name": "VERSION", "value": "2"}]}, volumes=[volume]
    )
    service.update(taskDefinition=newer)
    service.wait_for_task(other_than=first)
    assert service.run(READ_ENVIRONMENT)["VERSION"] == "2"
    # No new one failed because the old one had the lock.
    assert [task["taskArn"] for task in service.tasks("STOPPED")] == [first]


def test_scaling_to_none_and_deleting(create: Callable[..., Service], image: str) -> None:
    service = create(container(image))
    service.update(desiredCount=0)
    wait_until(lambda: service.describe()["runningCount"] == 0, "the task has stopped")
    assert service.containers() == []
    service.update(desiredCount=1)
    service.wait_for_task()
    with pytest.raises(ClientError) as caught:
        service.server.ecs().delete_service(cluster=CLUSTER, service=service.name)
    assert caught.value.response["Error"]["Code"] == "InvalidParameterException"
    service.server.ecs().delete_service(cluster=CLUSTER, service=service.name, force=True)
    wait_until(lambda: service.describe()["status"] == "INACTIVE", "the service is gone")
    assert service.containers() == []


def test_stop_task(create: Callable[..., Service], image: str) -> None:
    service = create(container(image))
    first = service.wait_for_task()
    service.server.ecs().stop_task(cluster=CLUSTER, task=first, reason="a test")
    service.wait_for_task(other_than=first)
    stopped = service.wait_for_stopped_task()
    assert (stopped["taskArn"], stopped["stopCode"]) == (first, "UserInitiated")
    assert "a test" in stopped["stoppedReason"]


def test_program_is_asked_to_stop_and_then_killed(
    create: Callable[..., Service], image: str
) -> None:
    polite = "import signal, time\nsignal.signal(signal.SIGTERM, lambda *_: exit(5))\n"
    stubborn = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    service = create(
        container(image, polite + "time.sleep(1000)", name="polite", stopTimeout=30),
        container(image, stubborn + "time.sleep(1000)", name="stubborn", stopTimeout=2),
    )
    time.sleep(1)
    started_at = time.monotonic()
    service.update(desiredCount=0)
    stopped = service.wait_for_stopped_task()
    assert time.monotonic() - started_at < 20
    exit_codes = {one["name"]: one["exitCode"] for one in stopped["containers"]}
    assert exit_codes == {"polite": 5, "stubborn": 137}
    assert stopped["stopCode"] == "ServiceSchedulerInitiated"


def test_missing_image(create: Callable[..., Service], server: Server) -> None:
    """The service goes on trying, and an event says why."""
    address = urlsplit(server.endpoint_url).netloc
    service = create(container(f"{address}/missing:latest"), wait=False)
    stopped = service.wait_for_stopped_task()
    assert stopped["stopCode"] == "TaskFailedToStart"
    assert "CannotPullContainer" in stopped["stoppedReason"]


def test_program_that_does_not_exist(create: Callable[..., Service], image: str) -> None:
    service = create(container(image, entryPoint=["/missing"]), wait=False)
    stopped = service.wait_for_stopped_task()
    assert stopped["stopCode"] == "TaskFailedToStart"
    assert "/missing" in stopped["stoppedReason"]


def test_only_a_new_deployment_uses_a_newer_image(
    create: Callable[..., Service], server: Server, podman: Callable[..., str], image: str
) -> None:
    """A restart uses the one that is there, even if the tag is that of another by now."""
    service = create(container(image))
    first = service.wait_for_task()
    [before] = service.tasks()[0]["containers"]

    name = f"newer-{time.time_ns()}"
    podman("run", f"--name={name}", image, "true")
    try:
        podman("commit", "--quiet", "--change=ENV NEWER=yes", name, f"localhost/{name}")
    finally:
        podman("rm", "--force", name)
    [data] = server.ecr().get_authorization_token()["authorizationData"]
    credentials = base64.b64decode(data["authorizationToken"]).decode()
    try:
        podman(
            *("push", "--quiet", "--tls-verify=false", f"--creds={credentials}"),
            *(f"localhost/{name}", image),
        )
    finally:
        podman("rmi", f"localhost/{name}")

    service.podman("kill", service.container_id())
    second = service.wait_for_task(other_than=first)
    assert "NEWER" not in service.run(READ_ENVIRONMENT)
    assert service.tasks()[0]["containers"][0]["imageDigest"] == before["imageDigest"]

    service.update(forceNewDeployment=True)
    service.wait_for_task(other_than=second)
    assert service.run(READ_ENVIRONMENT)["NEWER"] == "yes"
    assert service.tasks()[0]["containers"][0]["imageDigest"] != before["imageDigest"]


# Volumes


def test_path_of_a_volume_is_only_a_path(create: Callable[..., Service], image: str) -> None:
    """Podman reads mounts as lists with commas, where another source could be hidden."""
    path = "/data,source=/etc"
    mounts = [{"sourceVolume": "data", "containerPath": path}]
    service = create(container(image, mountPoints=mounts), volumes=[{"name": "data"}])
    source = "import json, os, sys; print(json.dumps(os.listdir(sys.argv[1])))"
    assert service.run(source, path) == []


def test_volumes(create: Callable[..., Service], image: str) -> None:
    """A shared one outlives the task and the service. The other is new for each task."""
    names = {"shared": f"shared-{time.time_ns()}", "scratch": "scratch"}
    volumes = [
        {"name": names["shared"], "dockerVolumeConfiguration": SHARED},
        {"name": names["scratch"]},
    ]
    mounts = [
        {"sourceVolume": names["shared"], "containerPath": "/shared"},
        {"sourceVolume": names["scratch"], "containerPath": "/scratch"},
    ]
    read_only = [mount | {"readOnly": True} for mount in mounts]
    main = container(image, mountPoints=mounts)
    side = container(image, name="side", mountPoints=read_only)
    service = create(main, side, volumes=volumes)
    write = """
import pathlib
for folder in ("/shared", "/scratch"): pathlib.Path(folder, "file").write_text("kept")
print("null")
"""
    read = """
import json, pathlib
print(json.dumps([pathlib.Path(folder, "file").exists() for folder in ("/shared", "/scratch")]))
"""
    service.run(write)
    assert service.run(read, name="side") == [True, True]
    refused = """
import json
try: open("/shared/other", "w")
except OSError as error: print(json.dumps(error.strerror))
"""
    assert service.run(refused, name="side") == "Read-only file system"

    first = service.wait_for_task()
    service.podman("kill", service.container_id())
    service.wait_for_task(other_than=first)
    assert service.run(read) == [True, False]

    service.server.ecs().delete_service(cluster=CLUSTER, service=service.name, force=True)
    wait_until(lambda: not service.containers(), "no container is left")
    assert create(main, side, volumes=volumes).run(read) == [True, False]


# Secrets


def test_secret(create: Callable[..., Service], server: Server, image: str) -> None:
    """The program gets it, and nobody else sees it."""
    name = f"/test/{time.time_ns()}"
    server.ssm().put_parameter(Name=name, Value=SECRET, Type="SecureString")
    secrets = [{"name": "KEY", "valueFrom": name}]
    role = allow_secret(server, name)
    service = create(container(image, secrets=secrets), executionRoleArn=role)
    assert service.run(READ_ENVIRONMENT)["KEY"] == SECRET

    described = service.describe()
    definition = server.ecs().describe_task_definition(taskDefinition=described["taskDefinition"])
    assert SECRET not in str([described, definition, service.tasks()])
    assert SECRET not in server.log_path.read_text()
    arguments = [
        path.read_bytes() for path in Path("/proc").glob("[0-9]*/cmdline") if path.exists()
    ]
    assert not any(SECRET.encode() in found for found in arguments)
    # Anyone with the right to look at containers could otherwise read it there.
    assert SECRET not in service.podman("inspect", service.container_id())


def test_secret_that_the_role_may_not_read(
    create: Callable[..., Service], server: Server, image: str
) -> None:
    name = f"/test/{time.time_ns()}"
    for parameter in (name, f"{name}/other"):
        server.ssm().put_parameter(Name=parameter, Value=SECRET, Type="SecureString")
    secrets = [{"name": "KEY", "valueFrom": f"{name}/other"}]
    role = allow_secret(server, name)
    service = create(container(image, secrets=secrets), executionRoleArn=role, wait=False)
    stopped = service.wait_for_stopped_task()
    assert stopped["stopCode"] == "TaskFailedToStart"
    assert SECRET not in str(stopped)


# Isolation


def machine_addresses() -> list[str]:
    """Those that aren't only for the machine itself."""
    program = shutil.which("hostname")
    assert program
    return subprocess.run(
        [program, "-I"], capture_output=True, text=True, check=True
    ).stdout.split()


def test_network(
    database_server: Server, database: Database, podman: Callable[..., str], runtime_image: str
) -> None:
    """A task reaches its own containers, the API, databases and the internet, and no more."""
    listen = "import socket, time\ns = socket.create_server(('127.0.0.1', 8000))\ntime.sleep(1000)"
    server = database_server
    image = push_image(server, podman, runtime_image)
    service = Service.create(
        server, podman, container(image), container(image, listen, name="side")
    )
    api, management = (
        urlsplit(url).port or 0 for url in (server.endpoint_url, server.management_url)
    )
    machine = [
        "127.0.0.1",
        "::1",
        "169.254.1.2",
        "host.containers.internal",
        *machine_addresses(),
    ]
    reached = connect(
        service,
        [("127.0.0.1", 8000), ("127.0.0.1", api), ("127.0.0.1", database.port)]
        + [(address, management) for address in machine],
    )
    expected = {f"127.0.0.1 {port}": True for port in (8000, api, database.port)}
    expected |= {f"{address} {management}": False for address in machine}
    assert reached == expected
    # Nothing outside can connect to it.
    with pytest.raises(OSError, match="refused"):
        socket.create_connection(("127.0.0.1", 8000), timeout=3)


def test_management_port_is_closed_even_if_the_server_listens_everywhere(
    installation: Installation, podman: Callable[..., str], runtime_image: str
) -> None:
    machine = machine_addresses()
    with installation.run(everywhere=True) as server:
        image = push_image(server, podman, runtime_image)
        service = Service.create(server, podman, container(image))
        port = urlsplit(server.management_url).port or 0
        reached = connect(service, [(address, port) for address in machine])
        assert reached == {f"{address} {port}": False for address in machine}


def test_container_that_uses_too_much_memory(create: Callable[..., Service], image: str) -> None:
    greedy = "import time\ntime.sleep(3)\nkept = bytearray(200 * 1024 * 1024)\ntime.sleep(1000)"
    other = create(container(image))
    unaffected = other.wait_for_task()
    service = create(container(image, greedy, memory=32))
    stopped = service.wait_for_stopped_task()
    [found] = stopped["containers"]
    assert found["exitCode"] == 137
    assert "OutOfMemory" in found["reason"]
    assert [task["taskArn"] for task in other.tasks()] == [unaffected]


def test_memory_of_all_services_is_limited(
    installation: Installation, podman: Callable[..., str], runtime_image: str
) -> None:
    with installation.run(max_service_memory=100) as server:
        image = push_image(server, podman, runtime_image)
        first = Service.create(server, podman, container(image, memory=64))
        second = Service.create(server, podman, container(image, memory=64), wait=False)
        [event, *_] = wait_until(lambda: second.describe()["events"], "an event says why")
        assert "memory" in event["message"]
        assert second.tasks() == []
        # It starts as soon as there is room.
        first.update(desiredCount=0)
        second.wait_for_task()
