"""Creating, reading, listing, changing and deleting schedules, and who may do so.

The API is EventBridge Scheduler's. See "Decisions made" in SPEC.md.

Reference:
- https://docs.aws.amazon.com/scheduler/latest/APIReference/API_CreateSchedule.html
- https://docs.aws.amazon.com/scheduler/latest/APIReference/API_GetSchedule.html
- https://docs.aws.amazon.com/scheduler/latest/APIReference/API_ListSchedules.html
- https://docs.aws.amazon.com/scheduler/latest/APIReference/API_UpdateSchedule.html
- https://docs.aws.amazon.com/scheduler/latest/APIReference/API_DeleteSchedule.html
- https://docs.aws.amazon.com/scheduler/latest/APIReference/CommonErrors.html
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html ("default")
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/cross-service-confused-deputy-prevention.html
- https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazoneventbridgescheduler.html

Nothing here waits for a schedule to run. Most are disabled or years away.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient
from mypy_boto3_lambda import LambdaClient
from mypy_boto3_scheduler import EventBridgeSchedulerClient

if TYPE_CHECKING:
    from conftest import Server, User

ACCOUNT = "000000000000"
ARN = f"arn:aws:scheduler:home-1:{ACCOUNT}:schedule/default"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role"
ALLOW_ALL = {"Effect": "Allow", "Action": "*", "Resource": "*"}
FAR_AWAY = "at(2099-01-01T00:00:00)"

Request = Callable[[EventBridgeSchedulerClient, dict[str, Any]], object]

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(120)]


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def get(scheduler: EventBridgeSchedulerClient, name: str) -> dict[str, Any]:
    response: Any = scheduler.get_schedule(Name=name)
    del response["ResponseMetadata"]
    return dict(response)


def assert_missing(scheduler: EventBridgeSchedulerClient, name: str) -> None:
    with pytest.raises(ClientError) as caught:
        scheduler.get_schedule(Name=name)
    assert_error(caught.value, "ResourceNotFoundException", 404)


@pytest.fixture(scope="module")
def target(server: Server, function_runtime: None) -> dict[str, str]:
    function = server.deploy("def handler(event, context): pass")
    return {
        "Arn": f"arn:aws:lambda:home-1:{ACCOUNT}:function:{function.name}",
        "RoleArn": f"{ROLE_ARN}/{server.create_scheduler_role(function.name)}",
    }


@pytest.fixture
def settings(target: dict[str, str]) -> dict[str, Any]:
    """The least that CreateSchedule and UpdateSchedule need. The schedule doesn't exist yet."""
    return {
        "Name": f"schedule-{uuid.uuid4().hex}",
        "ScheduleExpression": FAR_AWAY,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": target,
    }


# Creating and reading


def test_created_schedule_can_be_fetched(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    settings |= {
        "ScheduleExpression": "cron(0 8 ? * MON-FRI *)",
        "ScheduleExpressionTimezone": "Europe/London",
        "Description": "Every working day",
        "State": "DISABLED",
        "ActionAfterCompletion": "DELETE",
        "GroupName": "default",
        "Target": {**settings["Target"], "Input": '{"caf\u00e9": [1, 2]}'},
    }
    created = scheduler.create_schedule(**settings)
    got = get(scheduler, settings["Name"])

    assert created["ScheduleArn"] == f"{ARN}/{settings['Name']}"
    assert got.pop("Arn") == created["ScheduleArn"]
    for moment in (got.pop("CreationDate"), got.pop("LastModificationDate")):
        assert abs(datetime.now(UTC) - moment) < timedelta(minutes=1)
    assert got == settings


def test_optional_settings_have_defaults(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    scheduler.create_schedule(**settings)
    got = get(scheduler, settings["Name"])

    assert got["GroupName"] == "default"
    # AWS: a new schedule "starts invoking its target immediately".
    assert got["State"] == "ENABLED"
    # AWS doesn't say whether these two are returned when they weren't given.
    assert got.get("ActionAfterCompletion", "NONE") == "NONE"
    assert got.get("ScheduleExpressionTimezone", "UTC") == "UTC"
    assert "Description" not in got
    assert "Input" not in got["Target"]


@pytest.mark.parametrize(
    "expression",
    [
        "rate(1 hour)",
        "rate(5 minutes)",
        "rate(30 days)",
        "at(2099-12-31T23:59:59)",
        "cron(0 12 * * ? *)",
        "cron(0/15 8-17 ? * MON-FRI *)",
        "cron(0 9 1,15 JAN,JUL ? *)",
        "cron(0 9 L * ? *)",
        "cron(0 9 3W * ? *)",
        "cron(0 9 ? * 3#2 *)",
        "cron(15 10 ? * 6L 2022-2099)",
    ],
)
def test_valid_expression_is_accepted(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], expression: str
) -> None:
    settings |= {"ScheduleExpression": expression, "State": "DISABLED"}
    scheduler.create_schedule(**settings)
    assert get(scheduler, settings["Name"])["ScheduleExpression"] == expression


@pytest.mark.parametrize(
    "change",
    [
        *(
            pytest.param({"ScheduleExpression": expression}, id=expression)
            for expression in [
                "every day",
                "rate(5)",
                "rate(0 minutes)",
                "rate(-5 minutes)",
                "rate(1.5 hours)",
                "rate(30 seconds)",
                "at(2099-01-01)",
                "at(2099-02-30T00:00:00)",
                # The time zone has a parameter of its own.
                "at(2099-01-01T00:00:00Z)",
                # Five fields, as in crontab.
                "cron(0 12 * * ?)",
                # "You can't use * in both the Day-of-month and Day-of-week fields."
                "cron(0 12 * * * *)",
                "cron(60 12 * * ? *)",
                "cron(0 24 * * ? *)",
                "cron(0 12 32 * ? *)",
                "cron(0 12 ? * MOON *)",
                # "For example, "3#1,6#3" is not valid".
                "cron(0 12 ? * 3#1,6#3 *)",
            ]
        ),
        pytest.param({"ScheduleExpressionTimezone": "Mars/Olympus"}, id="unknown-time-zone"),
        pytest.param({"ScheduleExpressionTimezone": "../UTC"}, id="time-zone-with-a-path"),
        pytest.param({"Name": "a b"}, id="name-with-a-space"),
        pytest.param({"Name": "a/b"}, id="name-with-a-slash"),
        pytest.param({"Name": "x" * 65}, id="long-name"),
        pytest.param({"Description": "x" * 513}, id="long-description"),
        pytest.param({"State": "PAUSED"}, id="unknown-state"),
        pytest.param({"FlexibleTimeWindow": {"Mode": "SOMETIMES"}}, id="unknown-window"),
    ],
)
def test_invalid_schedule_is_not_created(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], change: dict[str, Any]
) -> None:
    with pytest.raises(ClientError) as caught:
        scheduler.create_schedule(**{**settings, **change})

    assert_error(caught.value, "ValidationException", 400)
    if "Name" not in change:
        assert_missing(scheduler, settings["Name"])


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"Arn": "report"}, id="function-without-an-ARN"),
        # "the input must be a well-formed JSON"
        pytest.param({"Input": "not JSON"}, id="input-is-not-JSON"),
        pytest.param({"RoleArn": "reader"}, id="role-without-an-ARN"),
        pytest.param({"RoleArn": f"{ROLE_ARN}/missing"}, id="missing-role"),
    ],
)
def test_schedule_with_an_unusable_target_is_not_created(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], change: dict[str, str]
) -> None:
    settings["Target"] = {**settings["Target"], **change}
    with pytest.raises(ClientError) as caught:
        scheduler.create_schedule(**settings)

    assert_error(caught.value, "ValidationException", 400)
    assert_missing(scheduler, settings["Name"])


def test_name_can_be_used_only_once(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    scheduler.create_schedule(**settings)
    before = get(scheduler, settings["Name"])

    with pytest.raises(ClientError) as caught:
        scheduler.create_schedule(**{**settings, "ScheduleExpression": "rate(5 days)"})

    assert_error(caught.value, "ConflictException", 409)
    assert get(scheduler, settings["Name"]) == before


def test_repeated_request_is_answered_again(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    """boto3 sends the same ClientToken again when it has lost the first response."""
    settings["ClientToken"] = uuid.uuid4().hex
    first = scheduler.create_schedule(**settings)
    before = get(scheduler, settings["Name"])

    assert scheduler.create_schedule(**settings)["ScheduleArn"] == first["ScheduleArn"]
    assert get(scheduler, settings["Name"]) == before


# Changing and deleting


def test_update_replaces_every_setting(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    """AWS: it "uses all values, including empty values, specified in the request"."""
    target = {**settings["Target"], "Input": '"old"'}
    scheduler.create_schedule(
        **{**settings, "Target": target, "Description": "old", "State": "DISABLED"}
    )
    before = get(scheduler, settings["Name"])

    settings["ScheduleExpression"] = "at(2098-01-01T00:00:00)"
    updated = scheduler.update_schedule(**settings)

    after = get(scheduler, settings["Name"])
    assert updated["ScheduleArn"] == after["Arn"] == before["Arn"]
    assert after["ScheduleExpression"] == "at(2098-01-01T00:00:00)"
    assert after["State"] == "ENABLED"
    assert after["Target"] == settings["Target"]
    assert "Description" not in after
    assert after["CreationDate"] == before["CreationDate"]
    assert after["LastModificationDate"] >= before["LastModificationDate"]


def test_invalid_update_changes_nothing(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    scheduler.create_schedule(**settings)
    before = get(scheduler, settings["Name"])

    with pytest.raises(ClientError) as caught:
        scheduler.update_schedule(**{**settings, "ScheduleExpression": "rate(0 days)"})

    assert_error(caught.value, "ValidationException", 400)
    assert get(scheduler, settings["Name"]) == before


def test_deleted_schedule_is_gone(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    scheduler.create_schedule(**settings)
    scheduler.delete_schedule(Name=settings["Name"])

    assert_missing(scheduler, settings["Name"])
    assert scheduler.list_schedules(NamePrefix=settings["Name"])["Schedules"] == []
    # The name can be used again.
    scheduler.create_schedule(**settings)


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(lambda api, settings: api.update_schedule(**settings), id="update"),
        pytest.param(lambda api, settings: api.delete_schedule(Name=settings["Name"]), id="delete"),
        # Only the default group exists.
        pytest.param(
            lambda api, settings: api.create_schedule(**settings, GroupName="other"),
            id="create-in-another-group",
        ),
        pytest.param(
            lambda api, settings: api.get_schedule(Name=settings["Name"], GroupName="other"),
            id="get-from-another-group",
        ),
        pytest.param(lambda api, _: api.list_schedules(GroupName="other"), id="list-another-group"),
    ],
)
def test_schedule_and_group_must_exist(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], request_: Request
) -> None:
    with pytest.raises(ClientError) as caught:
        request_(scheduler, settings)
    assert_error(caught.value, "ResourceNotFoundException", 404)
    assert_missing(scheduler, settings["Name"])


# Listing


def test_list_schedules_in_pages(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    prefix = f"page-{uuid.uuid4().hex}"
    names = [f"{prefix}-{number}" for number in range(3)]
    for name in [*names, f"other-{prefix}"]:
        scheduler.create_schedule(**{**settings, "Name": name})
    scheduler.update_schedule(**{**settings, "Name": names[1], "State": "DISABLED"})

    pages = list(
        scheduler.get_paginator("list_schedules").paginate(
            NamePrefix=prefix, PaginationConfig={"PageSize": 2}
        )
    )
    assert all(len(page["Schedules"]) <= 2 for page in pages)
    listed = [schedule for page in pages for schedule in page["Schedules"]]
    assert sorted(schedule["Name"] for schedule in listed) == names
    by_name = {schedule["Name"]: schedule for schedule in listed}
    described = get(scheduler, names[1])
    assert by_name[names[1]] == {
        key: described[key]
        for key in (
            "Arn",
            "CreationDate",
            "GroupName",
            "LastModificationDate",
            "Name",
            "State",
        )
    } | {"Target": {"Arn": settings["Target"]["Arn"]}}

    disabled = scheduler.list_schedules(NamePrefix=prefix, State="DISABLED")["Schedules"]
    assert [schedule["Name"] for schedule in disabled] == [names[1]]


def test_invalid_page_is_refused(scheduler: EventBridgeSchedulerClient) -> None:
    pages: list[Any] = [{"MaxResults": 101}, {"NextToken": "made-up"}]
    for page in pages:
        with pytest.raises(ClientError) as caught:
            scheduler.list_schedules(**page)
        assert_error(caught.value, "ValidationException", 400)


# What isn't supported. See SPEC.md.


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"StartDate": datetime(2098, 1, 1, tzinfo=UTC)}, id="start-date"),
        pytest.param({"EndDate": datetime(2098, 1, 1, tzinfo=UTC)}, id="end-date"),
        pytest.param(
            {"FlexibleTimeWindow": {"Mode": "FLEXIBLE", "MaximumWindowInMinutes": 5}},
            id="flexible-window",
        ),
        pytest.param(
            {"KmsKeyArn": f"arn:aws:kms:home-1:{ACCOUNT}:key/1"},
            id="encryption-key",
        ),
    ],
)
def test_schedule_with_an_unsupported_setting_is_not_created(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], change: dict[str, Any]
) -> None:
    with pytest.raises(ClientError) as caught:
        scheduler.create_schedule(**{**settings, **change})

    assert_error(caught.value, "NotImplemented", 501)
    assert_missing(scheduler, settings["Name"])


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"RetryPolicy": {"MaximumRetryAttempts": 0}}, id="retry-policy"),
        pytest.param(
            {"DeadLetterConfig": {"Arn": f"arn:aws:sqs:home-1:{ACCOUNT}:failed"}}, id="dead-letter"
        ),
        pytest.param({"Arn": f"arn:aws:sqs:home-1:{ACCOUNT}:queue"}, id="queue"),
        pytest.param({"Arn": "arn:aws:scheduler:::aws-sdk:lambda:invoke"}, id="any-API"),
        pytest.param({"SqsParameters": {"MessageGroupId": "1"}}, id="queue-parameters"),
    ],
)
def test_schedule_with_an_unsupported_target_is_not_created(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], change: dict[str, Any]
) -> None:
    settings["Target"] = {**settings["Target"], **change}
    with pytest.raises(ClientError) as caught:
        scheduler.create_schedule(**settings)

    assert_error(caught.value, "NotImplemented", 501)
    assert_missing(scheduler, settings["Name"])


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(lambda api, _: api.create_schedule_group(Name="group"), id="create-group"),
        pytest.param(lambda api, _: api.get_schedule_group(Name="default"), id="get-group"),
        pytest.param(lambda api, _: api.list_schedule_groups(), id="list-groups"),
        pytest.param(lambda api, _: api.delete_schedule_group(Name="default"), id="delete-group"),
        pytest.param(
            lambda api, _: api.tag_resource(
                ResourceArn=f"arn:aws:scheduler:home-1:{ACCOUNT}:schedule-group/default",
                Tags=[{"Key": "team", "Value": "a"}],
            ),
            id="tag",
        ),
    ],
)
def test_unsupported_operation_is_refused(
    scheduler: EventBridgeSchedulerClient, settings: dict[str, Any], request_: Request
) -> None:
    with pytest.raises(ClientError) as caught:
        request_(scheduler, settings)
    assert_error(caught.value, "NotImplemented", 501)


# Permissions


@pytest.mark.parametrize(
    ("action", "resource", "request_"),
    [
        pytest.param(
            "scheduler:GetSchedule",
            f"{ARN}/NAME",
            lambda api, settings: api.get_schedule(Name=settings["Name"]),
            id="GetSchedule",
        ),
        # AWS lists no resource for this action, so only "*" can allow it.
        pytest.param(
            "scheduler:ListSchedules", "*", lambda api, _: api.list_schedules(), id="ListSchedules"
        ),
        pytest.param(
            "scheduler:DeleteSchedule",
            f"{ARN}/NAME",
            lambda api, settings: api.delete_schedule(Name=settings["Name"]),
            id="DeleteSchedule",
        ),
    ],
)
def test_operation_needs_its_permission(
    scheduler: EventBridgeSchedulerClient,
    user: User,
    settings: dict[str, Any],
    action: str,
    resource: str,
    request_: Request,
) -> None:
    """It is refused with every permission but this one, and works with only this one."""
    scheduler.create_schedule(**settings)
    resource = resource.replace("NAME", settings["Name"])

    user.set_policy(ALLOW_ALL, {"Effect": "Deny", "Action": action, "Resource": resource})
    with pytest.raises(ClientError) as caught:
        request_(user.scheduler(), settings)
    assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy({"Effect": "Allow", "Action": action, "Resource": resource})
    request_(user.scheduler(), settings)


@pytest.mark.parametrize("operation", ["CreateSchedule", "UpdateSchedule"])
def test_storing_a_schedule_needs_permission_to_pass_its_role(
    scheduler: EventBridgeSchedulerClient, user: User, settings: dict[str, Any], operation: str
) -> None:
    """Otherwise, someone could use a schedule to invoke functions that only its role may."""
    if operation == "UpdateSchedule":
        scheduler.create_schedule(**settings)
    store = {
        "Effect": "Allow",
        "Action": f"scheduler:{operation}",
        "Resource": f"{ARN}/{settings['Name']}",
    }
    pass_role = {
        "Effect": "Allow",
        "Action": "iam:PassRole",
        "Resource": settings["Target"]["RoleArn"],
    }
    other_role = {**pass_role, "Resource": f"{ROLE_ARN}/other"}

    def request() -> object:
        if operation == "UpdateSchedule":
            return user.scheduler().update_schedule(**settings)
        return user.scheduler().create_schedule(**settings)

    for statements in ([store], [store, other_role], [pass_role]):
        user.set_policy(*statements)
        with pytest.raises(ClientError) as caught:
            request()
        assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy(store, pass_role)
    request()


def test_wrong_credentials_are_refused(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.scheduler(access_key_id="AKIAUNKNOWN000000000").list_schedules()
    assert_error(caught.value, "UnrecognizedClientException", 403)


# A role can be used only by the services that it trusts


def test_schedule_needs_a_role_that_trusts_the_scheduler(
    server: Server, scheduler: EventBridgeSchedulerClient, settings: dict[str, Any]
) -> None:
    role = f"{ROLE_ARN}/{server.create_role(ALLOW_ALL)}"
    settings["Target"] = {**settings["Target"], "RoleArn": role}
    with pytest.raises(ClientError) as caught:
        scheduler.create_schedule(**settings)

    assert_error(caught.value, "ValidationException", 400)
    assert_missing(scheduler, settings["Name"])


def test_function_needs_a_role_that_trusts_lambda(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.deploy("def handler(event, context): pass", role=server.create_scheduler_role())
    assert_error(caught.value, "InvalidParameterValueException", 400)


def test_role_can_trust_both_services(
    server: Server,
    iam: IAMClient,
    functions: LambdaClient,
    scheduler: EventBridgeSchedulerClient,
    settings: dict[str, Any],
) -> None:
    services = ["lambda.amazonaws.com", "scheduler.amazonaws.com"]
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Principal": {"Service": services}, "Action": "sts:AssumeRole"}
        ],
    }
    role = server.create_role(trust=trust)
    assert iam.get_role(RoleName=role)["Role"]["AssumeRolePolicyDocument"] == trust

    function = server.deploy("def handler(event, context): pass", role=role)
    settings["Target"] = {**settings["Target"], "RoleArn": f"{ROLE_ARN}/{role}"}
    scheduler.create_schedule(**settings)

    configuration = functions.get_function_configuration(FunctionName=function.name)
    assert configuration["Role"] == get(scheduler, settings["Name"])["Target"]["RoleArn"]
