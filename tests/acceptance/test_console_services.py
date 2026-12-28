"""Services in the console: what runs, why tasks stopped, and what containers have written.

SPEC.md, milestone 13: "The console shows services, why their last tasks stopped, and the end of
each container's log."
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect
from service_client import CLUSTER, Service, allow_secret, container, push_image

if TYPE_CHECKING:
    from conftest import Console, Server, User

pytestmark = [pytest.mark.timeout(400), pytest.mark.usefixtures("function_runtime")]

WRITE = "print('written by', '<b>main</b>')\nraise SystemExit(7)"


@pytest.fixture
def service(server: Server, podman: Callable[..., str], runtime_image: str) -> Iterator[Service]:
    """One whose task has written something, and failed."""
    image = push_image(server, podman, runtime_image)
    environment = [{"name": "API_TOKEN", "value": "very-confidential"}]
    name = f"/test/{time.time_ns()}"
    server.ssm().put_parameter(Name=name, Value="also-confidential", Type="SecureString")
    secrets = [{"name": "DATABASE_URL", "valueFrom": name}]
    created = Service.create(
        server,
        podman,
        container(image, WRITE, environment=environment, secrets=secrets),
        wait=False,
        executionRoleArn=allow_secret(server, name),
    )
    created.wait_for_stopped_task()
    yield created
    server.ecs().delete_service(cluster=CLUSTER, service=created.name, force=True)


def allow(action: str, resource: str = "*") -> dict[str, str]:
    return {"Effect": "Allow", "Action": action, "Resource": resource}


def test_service_is_shown(
    server: Server, service: Service, open_console: Callable[..., Console]
) -> None:
    console = open_console(server)
    console.sign_in()
    console.link("Services").click()
    console.link(f"{CLUSTER}/{service.name}").click()
    main = console.page.get_by_role("main")
    for text in (
        "64 MiB",
        "API_TOKEN, DATABASE_URL",
        "Essential container in task exited",
        "ended with 7",
    ):
        expect(main).to_contain_text(text)
    expect(main).to_contain_text("written by <b>main</b>")
    assert "confidential" not in console.page.content()


def test_each_part_needs_permission(
    server: Server, service: Service, user: User, open_console: Callable[..., Console]
) -> None:
    console = open_console(server)
    console.sign_in(user)
    name = f"{CLUSTER}/{service.name}"
    assert console.open("services").status == 403
    console.expect_refusal("ecs:ListServices")
    assert console.open("services", name).status == 403
    console.expect_refusal("ecs:DescribeServices")

    arn = "arn:aws:ecs:home-1:000000000000"
    user.set_policy(allow("ecs:DescribeServices", f"{arn}:service/{name}"), name="service")
    assert console.open("services", name).status == 200
    main = console.page.get_by_role("main")
    expect(main).to_contain_text("ecs:DescribeTasks")
    expect(main).to_contain_text("logs:FilterLogEvents")
    expect(main).not_to_contain_text("ended with 7")
    expect(main).not_to_contain_text("written by")

    user.set_policy(allow("ecs:DescribeTasks", f"{arn}:task/{CLUSTER}/*"), name="tasks")
    console.open("services", name)
    expect(main).to_contain_text("ended with 7")
    expect(main).not_to_contain_text("written by")

    group = f"arn:aws:logs:home-1:000000000000:log-group:/ecs/{service.name}"
    user.set_policy(allow("logs:FilterLogEvents", group), name="logs")
    console.open("services", name)
    expect(main).to_contain_text("written by")
