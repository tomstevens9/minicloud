"""Settings and secrets in Systems Manager's Parameter Store, and who may use them.

SPEC.md, milestone 11. Reference:
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_PutParameter.html
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetParameter.html
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetParameters.html
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_DescribeParameters.html
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_DeleteParameter.html
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_ListTagsForResource.html
- https://docs.aws.amazon.com/systems-manager/latest/APIReference/CommonErrors.html
- https://docs.aws.amazon.com/systems-manager/latest/userguide/sysman-paramstore-hierarchies.html
- https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-create-console.html
- https://docs.aws.amazon.com/systems-manager/latest/userguide/ps-retrieval-authorization.html
- https://docs.aws.amazon.com/service-authorization/latest/reference/list_awssystemsmanager.html

Where AWS doesn't say which error something gets, "Decisions made" in SPEC.md does.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_ssm import SSMClient

if TYPE_CHECKING:
    from conftest import Installation, Server, User

ARN = "arn:aws:ssm:home-1:000000000000:parameter"
SECRET = "recognisable-5ecret"

Request = Callable[[SSMClient, str], object]


def assert_error(error: ClientError, code: str, status: int = 400) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def assert_missing(ssm: SSMClient, name: str) -> None:
    with pytest.raises(ClientError) as caught:
        ssm.get_parameter(Name=name)
    assert_error(caught.value, "ParameterNotFound")


def value(ssm: SSMClient, name: str) -> str:
    return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]


def describe(ssm: SSMClient, name: str) -> dict[str, Any]:
    """What DescribeParameters says about one parameter."""
    found: Any = ssm.describe_parameters(
        ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [name]}]
    )["Parameters"]
    [parameter] = found
    return dict(parameter)


def assert_recent(moment: datetime) -> None:
    assert abs(datetime.now(UTC) - moment) < timedelta(minutes=1)


@pytest.fixture
def name() -> str:
    """A path that doesn't exist yet."""
    return f"/test/{uuid.uuid4().hex}"


# Storing and reading


def test_string(ssm: SSMClient, name: str) -> None:
    created = ssm.put_parameter(Name=name, Value="en", Type="String", Description="Language")
    got: Any = ssm.get_parameter(Name=name)["Parameter"]

    assert (created["Version"], created["Tier"]) == (1, "Standard")
    assert_recent(got.pop("LastModifiedDate"))
    expected = {
        "ARN": f"{ARN}{name}",
        "DataType": "text",
        "Name": name,
        "Type": "String",
        "Value": "en",
        "Version": 1,
    }
    assert got == expected
    # AWS: "This flag is ignored for String".
    assert value(ssm, name) == "en"


def test_secure_string_is_shown_only_when_asked_for(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=name, Value=SECRET, Type="SecureString")

    options: Any
    for options in ({}, {"WithDecryption": False}):
        hidden: Any = ssm.get_parameter(Name=name, **options)["Parameter"]
        assert hidden["Type"] == "SecureString"
        assert hidden["Value"]
        assert SECRET not in str(hidden)
        [also_hidden] = ssm.get_parameters(Names=[name], **options)["Parameters"]
        assert SECRET not in str(also_hidden)
    [shown] = ssm.get_parameters(Names=[name], WithDecryption=True)["Parameters"]
    assert shown["Value"] == value(ssm, name) == SECRET


@pytest.mark.parametrize(
    "text",
    [
        "a",
        " spaces and\nnew\r\nlines\t",
        '{"json": [1, 2]}',
        "caf\u00e9 \U0001f370",
        "{single} braces",
        # AWS: "Standard parameters have a value limit of 4 KB."
        "x" * 4096,
    ],
    ids=["short", "white space", "JSON", "Unicode", "braces", "longest"],
)
@pytest.mark.parametrize("kind", ["String", "SecureString"])
def test_value_is_returned_as_it_was(ssm: SSMClient, name: str, kind: Any, text: str) -> None:
    ssm.put_parameter(Name=name, Value=text, Type=kind)

    assert value(ssm, name) == text


@pytest.mark.parametrize("text", ["", "x" * 4097, "{{ssm:other}}", "a {{ b }} c"])
def test_invalid_value_is_refused(ssm: SSMClient, name: str, text: str) -> None:
    with pytest.raises(ClientError) as caught:
        ssm.put_parameter(Name=name, Value=text, Type="String")

    assert_error(caught.value, "ValidationException")
    assert_missing(ssm, name)


# Names


@pytest.mark.parametrize(
    "suffix", ["", "/a", "/A.b_c-9", "/2/3/4/5/6/7/8/9/10/11/12/13/14/15"], ids=str
)
def test_name_can_be_a_path(ssm: SSMClient, suffix: str) -> None:
    name = f"/{uuid.uuid4().hex}{suffix}"
    ssm.put_parameter(Name=name, Value="value", Type="String")

    assert value(ssm, name) == "value"
    assert describe(ssm, name)["ARN"] == f"{ARN}{name}"


def test_name_without_a_path(ssm: SSMClient) -> None:
    name = uuid.uuid4().hex
    ssm.put_parameter(Name=name, Value="value", Type="String")

    got = ssm.get_parameter(Name=name)["Parameter"]
    assert (got["Name"], got["ARN"]) == (name, f"{ARN}/{name}")


def test_case_matters_in_names(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=f"{name}/key", Value="lower", Type="String")
    assert_missing(ssm, f"{name}/KEY")

    ssm.put_parameter(Name=f"{name}/KEY", Value="upper", Type="String")
    assert (value(ssm, f"{name}/key"), value(ssm, f"{name}/KEY")) == ("lower", "upper")


def test_spaces_around_a_name_are_removed(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=f" {name}  ", Value="value", Type="String")

    assert ssm.get_parameter(Name=f"  {name} ")["Parameter"]["Name"] == name


@pytest.mark.parametrize(
    "invalid",
    [
        "a b",
        "/caf\u00e9",
        "a/b",
        "/a//b",
        "/a/",
        "/",
        "/../a:b",
        "aws-key",
        "/AWS/key",
        "ssmkey",
        "/ssm/key",
        # With the ARN before it, one character more than AWS's 1,011.
        "/" + "x" * (1012 - len(f"{ARN}/")),
    ],
)
def test_invalid_name_is_refused(ssm: SSMClient, invalid: str) -> None:
    with pytest.raises(ClientError) as caught:
        ssm.put_parameter(Name=invalid, Value="value", Type="String")
    assert_error(caught.value, "ValidationException")


def test_longest_name(ssm: SSMClient) -> None:
    prefix = f"/{uuid.uuid4().hex}"
    longest = prefix.ljust(1011 - len(ARN), "x")
    ssm.put_parameter(Name=longest, Value="value", Type="String")

    assert len(describe(ssm, longest)["ARN"]) == 1011


def test_too_many_levels(ssm: SSMClient) -> None:
    with pytest.raises(ClientError) as caught:
        ssm.put_parameter(Name="/a" * 16, Value="value", Type="String")
    assert_error(caught.value, "HierarchyLevelLimitExceededException")


def test_malformed_name_cannot_be_read(ssm: SSMClient) -> None:
    with pytest.raises(ClientError) as caught:
        ssm.get_parameter(Name="/a//b")
    assert_error(caught.value, "ValidationException")


def test_find_by_arn(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=name, Value="value", Type="String")

    assert ssm.get_parameter(Name=f"{ARN}{name}")["Parameter"]["Name"] == name
    [found] = ssm.get_parameters(Names=[f"{ARN}{name}"])["Parameters"]
    assert found["Name"] == name
    # AWS: "You can't enter the Amazon Resource Name (ARN) for a parameter".
    with pytest.raises(ClientError) as caught:
        ssm.put_parameter(Name=f"{ARN}{name}", Value="other", Overwrite=True)
    assert_error(caught.value, "ValidationException")
    with pytest.raises(ClientError) as caught:
        ssm.delete_parameter(Name=f"{ARN}{name}")
    assert_error(caught.value, "ValidationException")
    assert value(ssm, name) == "value"


# Changing


def test_overwriting_needs_to_be_asked_for(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=name, Value="first", Type="String")

    requests: list[Callable[[], object]] = [
        lambda: ssm.put_parameter(Name=name, Value="second", Type="String"),
        lambda: ssm.put_parameter(Name=name, Value="second", Type="String", Overwrite=False),
    ]
    for request_ in requests:
        with pytest.raises(ClientError) as caught:
            request_()
        assert_error(caught.value, "ParameterAlreadyExists")
    got = ssm.get_parameter(Name=name)["Parameter"]
    assert (got["Value"], got["Version"]) == ("first", 1)


def test_overwriting(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=name, Value="first", Type="SecureString", Description="Kept")
    before = ssm.get_parameter(Name=name)["Parameter"]["LastModifiedDate"]

    # AWS: "Specifying a parameter type isn't required when updating a parameter."
    changed = ssm.put_parameter(Name=name, Value="second", Overwrite=True)

    assert changed["Version"] == 2
    got = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]
    assert (got["Value"], got["Version"], got["Type"]) == ("second", 2, "SecureString")
    assert got["LastModifiedDate"] > before
    # The provider sends a description only when that changes, so it must not be lost.
    assert describe(ssm, name)["Description"] == "Kept"

    ssm.put_parameter(Name=name, Value="second", Overwrite=True, Description="New")
    assert describe(ssm, name)["Description"] == "New"
    ssm.put_parameter(Name=name, Value="second", Overwrite=True, Description="")
    assert "Description" not in describe(ssm, name)


def test_overwriting_creates_what_is_missing(ssm: SSMClient, name: str) -> None:
    created = ssm.put_parameter(Name=name, Value="value", Type="String", Overwrite=True)

    assert created["Version"] == 1


def test_type_can_change(ssm: SSMClient, name: str) -> None:
    """AWS: "To change a parameter's type, you must use the AWS CLI or [APIs] with the --overwrite
    option"."""
    ssm.put_parameter(Name=name, Value=SECRET, Type="String")

    ssm.put_parameter(Name=name, Value=SECRET, Type="SecureString", Overwrite=True)

    assert SECRET not in str(ssm.get_parameter(Name=name)["Parameter"])
    assert describe(ssm, name)["Type"] == "SecureString"


def test_new_parameter_needs_a_type(ssm: SSMClient, name: str) -> None:
    for overwrite in (False, True):
        with pytest.raises(ClientError) as caught:
            ssm.put_parameter(Name=name, Value="value", Overwrite=overwrite)
        assert_error(caught.value, "ValidationException")
    assert_missing(ssm, name)


def test_unknown_type(ssm: SSMClient, name: str) -> None:
    unknown: Any = "Number"
    with pytest.raises(ClientError) as caught:
        ssm.put_parameter(Name=name, Value="1", Type=unknown)
    assert_error(caught.value, "ValidationException")


# Several at once


def test_get_parameters(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=f"{name}/a", Value="1", Type="String")
    ssm.put_parameter(Name=f"{name}/b", Value="2", Type="SecureString")

    asked = [f"{name}/missing", f"{name}/b", "/not//valid", f"{name}/a"]
    got = ssm.get_parameters(Names=asked, WithDecryption=True)

    # AWS: "listed in alphabetical order".
    assert [(entry["Name"], entry["Value"]) for entry in got["Parameters"]] == [
        (f"{name}/a", "1"),
        (f"{name}/b", "2"),
    ]
    assert sorted(got["InvalidParameters"]) == sorted([f"{name}/missing", "/not//valid"])


def test_get_parameters_accepts_ten_names(ssm: SSMClient, name: str) -> None:
    names = [f"{name}/{number}" for number in range(11)]

    assert len(ssm.get_parameters(Names=names[:10])["InvalidParameters"]) == 10
    with pytest.raises(ClientError) as caught:
        ssm.get_parameters(Names=names)
    assert_error(caught.value, "ValidationException")


# Describing


def test_description(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=name, Value=SECRET, Type="SecureString", Description="The key")

    got = describe(ssm, name)
    assert_recent(got.pop("LastModifiedDate"))
    assert got == {
        "ARN": f"{ARN}{name}",
        "DataType": "text",
        "Description": "The key",
        "KeyId": "alias/aws/ssm",
        "Name": name,
        "Policies": [],
        "Tier": "Standard",
        "Type": "SecureString",
        "Version": 1,
    }
    ssm.put_parameter(Name=f"{name}/plain", Value="value", Type="String")
    # AWS: "Applies to SecureString parameters only."
    assert "KeyId" not in describe(ssm, f"{name}/plain")


def test_describe_in_pages(installation: Installation) -> None:
    names = [f"/page/{number:02}" for number in range(12)]
    with installation.run() as server:
        ssm = server.ssm()
        for name in reversed(names):
            ssm.put_parameter(Name=name, Value="value", Type="String")

        pages = list(
            ssm.get_paginator("describe_parameters").paginate(PaginationConfig={"PageSize": 5})
        )
        assert [len(page["Parameters"]) for page in pages] == [5, 5, 2]
        assert sorted(entry["Name"] for page in pages for entry in page["Parameters"]) == names


def test_describe_by_name(ssm: SSMClient, name: str) -> None:
    for suffix in ("a", "b", "c"):
        ssm.put_parameter(Name=f"{name}/{suffix}", Value="value", Type="String")

    # Equals is the default.
    found = ssm.describe_parameters(
        ParameterFilters=[{"Key": "Name", "Values": [f"{name}/a", f"{name}/c", f"{name}/d"]}]
    )["Parameters"]
    assert sorted(entry["Name"] for entry in found) == [f"{name}/a", f"{name}/c"]
    assert (
        ssm.describe_parameters(ParameterFilters=[{"Key": "Name", "Values": [name]}])["Parameters"]
        == []
    )


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"MaxResults": 51}, "ValidationException"),
        ({"NextToken": "nonsense"}, "InvalidNextToken"),
        ({"ParameterFilters": [{"Key": "Colour", "Values": ["red"]}]}, "InvalidFilterKey"),
        (
            {"ParameterFilters": [{"Key": "Name", "Option": "Like", "Values": ["a"]}]},
            "InvalidFilterOption",
        ),
        ({"ParameterFilters": [{"Key": "Name"}]}, "InvalidFilterValue"),
    ],
)
def test_invalid_page_or_filter(ssm: SSMClient, options: Any, code: str) -> None:
    with pytest.raises(ClientError) as caught:
        ssm.describe_parameters(**options)
    assert_error(caught.value, code)


def test_there_are_no_tags(ssm: SSMClient, name: str) -> None:
    """The provider asks for them whenever it reads a parameter."""
    ssm.put_parameter(Name=name, Value="value", Type="String")

    assert ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=name)["TagList"] == []
    with pytest.raises(ClientError) as caught:
        ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=f"{name}/missing")
    assert_error(caught.value, "InvalidResourceId")


# Deleting


def test_delete(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(Name=name, Value="first", Type="String", Description="Old")
    ssm.put_parameter(Name=name, Value="second", Overwrite=True)

    ssm.delete_parameter(Name=name)

    assert_missing(ssm, name)
    with pytest.raises(ClientError) as caught:
        ssm.delete_parameter(Name=name)
    assert_error(caught.value, "ParameterNotFound")
    # Nothing of it is left for a new one with its name.
    assert ssm.put_parameter(Name=name, Value="new", Type="String")["Version"] == 1
    assert "Description" not in describe(ssm, name)


# What isn't supported


def test_settings_that_ask_for_what_happens_anyway(ssm: SSMClient, name: str) -> None:
    ssm.put_parameter(
        Name=name,
        Value="value",
        Type="String",
        Tier="Standard",
        DataType="text",
        AllowedPattern="",
        Description="",
        Overwrite=False,
    )

    got = describe(ssm, name)
    assert got.get("AllowedPattern", "") == got.get("Description", "") == ""


@pytest.mark.parametrize(
    "setting",
    [
        {"Type": "StringList"},
        {"Tier": "Advanced"},
        {"Tier": "Intelligent-Tiering"},
        {"DataType": "aws:ec2:image"},
        {"AllowedPattern": "^\\d+$"},
        {"KeyId": "alias/mine"},
        {"Policies": "[]"},
        {"Tags": [{"Key": "team", "Value": "a"}]},
    ],
    ids=str,
)
def test_unsupported_setting(ssm: SSMClient, name: str, setting: dict[str, Any]) -> None:
    settings: Any = {"Name": name, "Value": "1", "Type": "String", **setting}
    with pytest.raises(ClientError) as caught:
        ssm.put_parameter(**settings)
    assert_error(caught.value, "NotImplemented", 501)
    assert_missing(ssm, name)


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(lambda ssm, name: ssm.get_parameter(Name=f"{name}:1"), id="version"),
        pytest.param(lambda ssm, name: ssm.get_parameters(Names=[f"{name}:label"]), id="label"),
        pytest.param(lambda ssm, name: ssm.get_parameter_history(Name=name), id="history"),
        pytest.param(lambda ssm, name: ssm.get_parameters_by_path(Path=name), id="path"),
        pytest.param(lambda ssm, name: ssm.delete_parameters(Names=[name]), id="delete several"),
        pytest.param(
            lambda ssm, name: ssm.add_tags_to_resource(
                ResourceType="Parameter", ResourceId=name, Tags=[{"Key": "a", "Value": "b"}]
            ),
            id="tag",
        ),
        pytest.param(
            lambda ssm, name: ssm.describe_parameters(
                ParameterFilters=[{"Key": "Name", "Option": "BeginsWith", "Values": [name]}]
            ),
            id="filter option",
        ),
        pytest.param(
            lambda ssm, name: ssm.describe_parameters(
                ParameterFilters=[{"Key": "Type", "Values": ["String"]}]
            ),
            id="filter key",
        ),
        pytest.param(lambda ssm, name: ssm.describe_parameters(Shared=True), id="shared"),
    ],
)
def test_unsupported_request(ssm: SSMClient, name: str, request_: Request) -> None:
    ssm.put_parameter(Name=name, Value="value", Type="String")
    with pytest.raises(ClientError) as caught:
        request_(ssm, name)
    assert_error(caught.value, "NotImplemented", 501)
    assert value(ssm, name) == "value"


# Permissions


@pytest.mark.parametrize(
    ("action", "request_"),
    [
        ("PutParameter", lambda ssm, name: ssm.put_parameter(Name=name, Value="b", Overwrite=True)),
        ("GetParameter", lambda ssm, name: ssm.get_parameter(Name=name)),
        ("GetParameters", lambda ssm, name: ssm.get_parameters(Names=[name])),
        (
            "ListTagsForResource",
            lambda ssm, name: ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=name),
        ),
        ("DeleteParameter", lambda ssm, name: ssm.delete_parameter(Name=name)),
    ],
)
def test_operation_needs_its_permission(
    ssm: SSMClient, user: User, name: str, action: str, request_: Request
) -> None:
    ssm.put_parameter(Name=name, Value="a", Type="String")
    deny = {"Effect": "Deny", "Action": f"ssm:{action}", "Resource": f"{ARN}{name}"}
    user.set_policy({"Effect": "Allow", "Action": "ssm:*", "Resource": "*"}, deny)
    with pytest.raises(ClientError) as caught:
        request_(user.ssm(), name)
    assert_error(caught.value, "AccessDeniedException", 403)
    assert value(ssm, name) == "a"

    user.set_policy({"Effect": "Allow", "Action": f"ssm:{action}", "Resource": f"{ARN}{name}"})
    request_(user.ssm(), name)


def test_describing_needs_permission_for_everything(ssm: SSMClient, user: User, name: str) -> None:
    """AWS lists no resource for this action, so only "*" can allow it."""
    ssm.put_parameter(Name=name, Value="value", Type="String")
    allow = {"Effect": "Allow", "Action": "ssm:DescribeParameters"}
    user.set_policy({**allow, "Resource": f"{ARN}{name}"})
    with pytest.raises(ClientError) as caught:
        describe(user.ssm(), name)
    assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy({**allow, "Resource": "*"})
    assert describe(user.ssm(), name)["Name"] == name


def test_user_reads_only_what_their_policy_allows(ssm: SSMClient, user: User, name: str) -> None:
    mine, other = f"{name}/mine/key", f"{name}/other/key"
    for path in (mine, other):
        ssm.put_parameter(Name=path, Value=SECRET, Type="SecureString")
    actions = ["ssm:GetParameter", "ssm:GetParameters"]
    user.set_policy({"Effect": "Allow", "Action": actions, "Resource": f"{ARN}{name}/mine/*"})
    reader = user.ssm()

    assert value(reader, mine) == SECRET
    requests: list[Callable[[], object]] = [
        lambda: reader.get_parameter(Name=other, WithDecryption=True),
        lambda: reader.get_parameter(Name=f"{ARN}{other}", WithDecryption=True),
        # Nor does a refusal say whether it exists.
        lambda: reader.get_parameter(Name=f"{other}/missing"),
        lambda: reader.get_parameters(Names=[mine, other], WithDecryption=True),
        lambda: reader.get_parameters(Names=[mine, f"{ARN}{other}"], WithDecryption=True),
        lambda: reader.put_parameter(Name=mine, Value="changed", Overwrite=True),
        lambda: reader.delete_parameter(Name=mine),
    ]
    for request_ in requests:
        with pytest.raises(ClientError) as caught:
            request_()
        assert_error(caught.value, "AccessDeniedException", 403)
        assert SECRET not in str(caught.value.response)
    assert value(ssm, mine) == SECRET


def test_wrong_credentials_are_refused(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.ssm(access_key_id="AKIAUNKNOWN000000000").describe_parameters()
    assert_error(caught.value, "UnrecognizedClientException", 403)
    with pytest.raises(ClientError) as caught:
        server.ssm(secret_access_key="wrong").describe_parameters()
    assert_error(caught.value, "InvalidSignatureException", 403)


# Durability and secrecy


def test_values_survive_a_kill_and_a_backup(installation: Installation, tmp_path: Path) -> None:
    def assert_complete(ssm: SSMClient) -> None:
        assert value(ssm, "/app/key") == SECRET
        got = describe(ssm, "/app/key")
        assert (got["Type"], got["Version"], got["Description"]) == ("SecureString", 2, "Key")
        assert_missing(ssm, "/app/deleted")

    with installation.run() as server:
        ssm = server.ssm()
        ssm.put_parameter(Name="/app/deleted", Value="value", Type="String")
        ssm.delete_parameter(Name="/app/deleted")
        ssm.put_parameter(Name="/app/key", Value="old", Type="SecureString", Description="Key")
        ssm.put_parameter(Name="/app/key", Value=SECRET, Overwrite=True)
        server.kill()

    backup, copy = tmp_path / "backup", tmp_path / "copy"
    command = [sys.executable, "-m", "minicloud"]
    with installation.run() as server:
        assert_complete(server.ssm())
        subprocess.run(
            [*command, "backup", "--data-dir", str(installation.data_dir), str(backup)], check=True
        )
        # What happens after the backup isn't in it.
        server.ssm().delete_parameter(Name="/app/key")
    subprocess.run([*command, "restore", "--data-dir", str(copy), str(backup)], check=True)
    with type(installation)(copy, tmp_path / "copy.log").run() as server:
        assert_complete(server.ssm())


def test_values_are_not_in_logs_or_errors(installation: Installation) -> None:
    with installation.run() as server:
        ssm = server.ssm()
        ssm.put_parameter(Name="/app/key", Value=SECRET, Type="SecureString")
        assert value(ssm, "/app/key") == SECRET
        refused: list[Any] = [
            {"Name": "/app/key", "Value": SECRET, "Type": "SecureString"},
            {"Name": "/app//key", "Value": SECRET, "Type": "SecureString"},
            {"Name": "/app/other", "Value": SECRET},
            {"Name": "/app/other", "Value": SECRET, "Type": "StringList"},
            {"Name": "/app/other", "Value": SECRET * 1000, "Type": "SecureString"},
            {"Name": "/app/other", "Value": f"{{{{{SECRET}}}}}", "Type": "SecureString"},
        ]
        for request_ in refused:
            with pytest.raises(ClientError) as caught:
                ssm.put_parameter(**request_)
            assert SECRET not in str(caught.value.response)
        ssm.describe_parameters()
        log = server.log_path.read_text()
    assert "ParameterAlreadyExists" in log
    assert SECRET not in log
