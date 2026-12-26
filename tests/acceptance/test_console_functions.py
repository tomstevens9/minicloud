"""Looking at users, roles, functions, logs and failed events in the console.

SPEC.md: "View users, roles and functions, and a function's recent logs", and "View failed events,
and retry or delete them".

The permissions for logs are those of CloudWatch Logs:
https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazoncloudwatchlogs.html
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

if TYPE_CHECKING:
    from conftest import Console, Function, Installation, Server, User

LOGGING = """
import json

def handler(event, context):
    print("message:", event["message"])
    if event.get("fail"):
        raise RuntimeError("no luck")
    return "finished"
"""
# Fails until the object "fixed" exists in its bucket.
FAILS_UNTIL_FIXED = """
import os
import boto3
import recording

def handler(event, context):
    recording.record(event)
    print("the log of a failure <b>bold</b>")
    boto3.client("s3").get_object(Bucket=os.environ["RECORDS"], Key="fixed")
"""

# Long, because the first test also builds the browser's image.
pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(400)]


def log_group(function: Function) -> str:
    return f"arn:aws:logs:home-1:000000000000:log-group:/aws/lambda/{function.name}"


def allow(action: str, resource: str = "*") -> dict[str, str]:
    return {"Effect": "Allow", "Action": action, "Resource": resource}


# Users and roles


def test_user_is_shown_without_secrets(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run() as server:
        user = server.create_user("someone+tag@example.com")
        user.set_policy(allow("s3:GetObject", "arn:aws:s3:::photos/*"), name="read-photos")
        console = open_console(server)
        console.sign_in()

        console.link("Users").click()
        console.link(user.name).click()

        main = console.page.get_by_role("main")
        for text in (user.name, user.access_key_id, "read-photos", "arn:aws:s3:::photos/*"):
            expect(main).to_contain_text(text)
        assert user.secret_access_key not in console.page.content()


def test_role_is_shown(installation: Installation, open_console: Callable[..., Console]) -> None:
    with installation.run() as server:
        role = server.create_role(allow("s3:GetObject", "arn:aws:s3:::photos/*"))
        console = open_console(server)
        console.sign_in()

        console.link("Roles").click()
        console.link(role).click()

        main = console.page.get_by_role("main")
        for text in (role, "lambda.amazonaws.com", "s3:GetObject", "arn:aws:s3:::photos/*"):
            expect(main).to_contain_text(text)


@pytest.mark.parametrize(
    ("page", "listing", "details"),
    [
        ("users", "iam:ListUsers", "iam:GetUser"),
        ("roles", "iam:ListRoles", "iam:GetRole"),
        ("functions", "lambda:ListFunctions", "lambda:GetFunction"),
    ],
)
def test_lists_and_details_need_permission(
    server: Server,
    user: User,
    open_console: Callable[..., Console],
    page: str,
    listing: str,
    details: str,
) -> None:
    function = server.deploy(LOGGING)
    name = {"users": user.name, "roles": function.role, "functions": function.name}[page]
    console = open_console(server)
    console.sign_in(user)

    assert console.open(page).status == 403
    console.expect_refusal(listing)
    assert console.open(page, name).status == 403
    console.expect_refusal(details)

    user.set_policy(allow(listing), name="list")
    assert console.open(page).status == 200
    assert console.open(page, name).status == 403

    user.set_policy(allow(details), name="details")
    assert console.open(page, name).status == 200


def test_policies_and_keys_need_permissions_of_their_own(
    server: Server, user: User, open_console: Callable[..., Console]
) -> None:
    """The rest of the page is shown all the same."""
    user.set_policy(allow("iam:GetUser"), name="only-policy")
    console = open_console(server)
    console.sign_in(user)
    assert console.open("users", user.name).status == 200
    main = console.page.get_by_role("main")
    for action in ("iam:ListAccessKeys", "iam:ListUserPolicies"):
        expect(main).to_contain_text(action)
    expect(main).not_to_contain_text(user.access_key_id)
    expect(main).not_to_contain_text("only-policy")


# Functions and logs


def test_function_is_shown_without_the_values_of_its_environment(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run() as server:
        function = server.deploy(
            LOGGING,
            Timeout=17,
            MemorySize=192,
            Environment={"Variables": {"API_TOKEN": "very-confidential"}},
        )
        console = open_console(server)
        console.sign_in()

        console.link("Functions").click()
        console.link(function.name).click()

        main = console.page.get_by_role("main")
        for text in (function.name, function.role, "main.handler", "17", "192", "API_TOKEN"):
            expect(main).to_contain_text(text)
        assert "very-confidential" not in console.page.content()


def test_recent_logs_are_shown_and_kept_after_a_restart(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    html = "<script>document.title = 'hacked'</script>"
    with installation.run() as server:
        function, other = server.deploy(LOGGING), server.deploy(LOGGING)
        first = function.invoke({"message": f"first {html}"})
        second = function.invoke({"message": "second", "fail": True})
        third = other.invoke({"message": "of another function"})

    with installation.run() as server:
        console = open_console(server)
        console.sign_in()
        console.open("functions", function.name)
        expect(console.row(first.request_id)).to_contain_text(f"message: first {html}")
        expect(console.row(second.request_id)).to_contain_text("message: second")
        expect(console.row(second.request_id)).to_contain_text("RuntimeError")
        assert console.page.title() != "hacked"
        text = console.page.get_by_role("main").inner_text()
        # The latest is at the top.
        assert text.index(second.request_id) < text.index(first.request_id)
        assert third.request_id not in text


def test_log_of_an_event_is_shown(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    """Nothing else would show it, because nobody waits for the answer."""
    source = "def handler(event, context): print('ran for', event['Records'][0]['eventName'])"
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        function = server.deploy(source)
        server.notify("uploads", function)
        s3.put_object(Bucket="uploads", Key="key", Body=b"")
        console = open_console(server)
        console.sign_in()
        deadline = time.monotonic() + 30
        console.open("functions", function.name)
        while not console.row("ran for ObjectCreated:Put").count():
            assert time.monotonic() < deadline, "the log did not appear"
            time.sleep(0.5)
            console.open("functions", function.name)


def test_logs_need_permission_of_their_own(
    server: Server, user: User, open_console: Callable[..., Console]
) -> None:
    function = server.deploy(LOGGING)
    function.invoke({"message": "confidential"})
    user.set_policy(allow("lambda:GetFunction"))
    console = open_console(server)
    console.sign_in(user)

    assert console.open("functions", function.name).status == 200
    expect(console.page.get_by_role("main")).to_contain_text("logs:FilterLogEvents")
    assert "message: confidential" not in console.page.content()

    user.set_policy(allow("logs:FilterLogEvents", log_group(function)), name="logs")
    console.open("functions", function.name)
    expect(console.page.get_by_role("main")).to_contain_text("message: confidential")


# Failed events


def fail(installation: Installation, server: Server, *keys: str) -> Function:
    """A function that has failed for a new object with each of the keys."""
    s3 = server.client()
    for name in ("uploads", "records"):
        s3.create_bucket(Bucket=name)
    function = server.deploy_recording("records", FAILS_UNTIL_FIXED)
    server.notify("uploads", function)
    for key in keys:
        s3.put_object(Bucket="uploads", Key=key, Body=b"")
    wait_for_failures(installation, len(keys))
    return function


def wait_for_failures(installation: Installation, count: int) -> None:
    deadline = time.monotonic() + 60
    while len(installation.failed_events()) != count:
        assert time.monotonic() < deadline, installation.failed_events()
        time.sleep(0.2)


def test_failed_event_is_shown(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run(retry_delay=1) as server:
        console = open_console(server)
        console.sign_in()
        console.link("Failed events").click()
        expect(console.button("Retry")).to_have_count(0)

        function = fail(installation, server, "beach.png")
        console.link("Failed events").click()
        row = console.row("beach.png")
        for text in (function.name, "NoSuchKey", "the log of a failure <b>bold</b>"):
            expect(row).to_contain_text(text)


def test_run_of_a_schedule_is_shown_with_its_name(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run(retry_delay=1) as server:
        function = server.deploy("def handler(event, context): raise RuntimeError('no luck')")
        schedule = server.schedule(function, "at(2020-01-01T00:00:00)", {"some": "input"})
        wait_for_failures(installation, 1)
        console = open_console(server)
        console.sign_in()
        console.open("failed-events")
        for text in (function.name, "no luck", "some"):
            expect(console.row(schedule)).to_contain_text(text)


def test_retried_event_runs_again(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run(retry_delay=1) as server:
        fail(installation, server, "retried.png", "left.png")
        before = len(server.records("records"))
        server.client().put_object(Bucket="records", Key="fixed", Body=b"")
        console = open_console(server)
        console.sign_in()
        console.open("failed-events")

        console.row("retried.png").get_by_role("button", name="Retry").click()

        expect(console.row("retried.png")).to_have_count(0)
        expect(console.row("left.png")).to_have_count(1)
        again = server.wait_for_records("records", before + 1)[before:]
        assert {record.key for record in again} == {"retried.png"}
        # It has succeeded, so it doesn't come back.
        time.sleep(3)
        [left] = installation.failed_events()
        assert left["event"]["Records"][0]["s3"]["object"]["key"] == "left.png"


def test_retried_event_that_fails_again_comes_back(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run(retry_delay=1) as server:
        fail(installation, server, "beach.png")
        console = open_console(server)
        console.sign_in()
        console.open("failed-events")
        console.row("beach.png").get_by_role("button", name="Retry").click()
        expect(console.row("beach.png")).to_have_count(0)

        server.wait_for_records("records", 6)
        wait_for_failures(installation, 1)
        assert len(server.records("records")) == 6
        console.open("failed-events")
        expect(console.row("beach.png")).to_have_count(1)


def test_failed_event_is_deleted_only_after_confirming(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    with installation.run(retry_delay=1) as server:
        fail(installation, server, "deleted.png", "kept.png")
        console = open_console(server)
        console.sign_in()
        console.open("failed-events")

        console.row("deleted.png").get_by_role("button", name="Delete").click()
        console.link("Cancel").click()
        expect(console.row("deleted.png")).to_have_count(1)
        assert len(installation.failed_events()) == 2

        console.delete("deleted.png")
        expect(console.row("kept.png")).to_have_count(1)
        expect(console.row("deleted.png")).to_have_count(0)

    with installation.run():
        [left] = installation.failed_events()
    assert "kept.png" in json.dumps(left["event"])


def test_failed_events_need_permission(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    """For viewing, retrying and deleting, each on its own."""
    with installation.run(retry_delay=1) as server:
        function = fail(installation, server, "beach.png")
        user = server.create_user()
        console = open_console(server)
        console.sign_in(user)

        # Events of other people's functions are left out of the list.
        assert console.open("failed-events").status == 200
        assert "beach.png" not in console.page.content()

        user.set_policy(allow("logs:FilterLogEvents", log_group(function)))
        console.open("failed-events")
        console.row("beach.png").get_by_role("button", name="Retry").click()
        console.expect_refusal("lambda:InvokeFunction")
        console.open("failed-events")
        console.row("beach.png").get_by_role("button", name="Delete").click()
        if console.link("Cancel").count():
            console.button("Delete").click()
        console.expect_refusal("logs:DeleteLogStream")
        assert len(installation.failed_events()) == 1
        assert len(server.records("records")) == 3

        user.set_policy(
            allow("logs:DeleteLogStream", f"{log_group(function)}:log-stream:*"), name="delete"
        )
        console.open("failed-events")
        console.delete("beach.png")
        expect(console.row("beach.png")).to_have_count(0)
        assert installation.failed_events() == []
