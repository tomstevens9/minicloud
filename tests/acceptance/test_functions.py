"""Creating, reading, listing, updating and deleting functions.

Reference:
- https://docs.aws.amazon.com/lambda/latest/api/API_CreateFunction.html
- https://docs.aws.amazon.com/lambda/latest/api/API_GetFunction.html
- https://docs.aws.amazon.com/lambda/latest/api/API_ListFunctions.html
- https://docs.aws.amazon.com/lambda/latest/api/API_UpdateFunctionCode.html
- https://docs.aws.amazon.com/lambda/latest/api/API_DeleteFunction.html
- https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html
- https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import uuid
import zipfile
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_lambda import LambdaClient

if TYPE_CHECKING:
    from conftest import Installation, Server

MIB = 1024 * 1024
ACCOUNT = "000000000000"

pytestmark = pytest.mark.timeout(120)


def make_zip(source: str | bytes = "def handler(event, context): return 1") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.py", source)
    return buffer.getvalue()


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def assert_missing(functions: LambdaClient, name: str) -> None:
    with pytest.raises(ClientError) as caught:
        functions.get_function(FunctionName=name)
    assert_error(caught.value, "ResourceNotFoundException", 404)


@pytest.fixture
def functions(server: Server) -> LambdaClient:
    """Nothing in this file runs a function, so it does not need the image that conftest builds."""
    return server.functions()


@pytest.fixture
def settings(server: Server) -> dict[str, Any]:
    """Everything that CreateFunction needs, with a name that no other test uses."""
    return {
        "FunctionName": f"function-{uuid.uuid4().hex}",
        "Runtime": "python3.14",
        "Role": f"arn:aws:iam::{ACCOUNT}:role/{server.create_role()}",
        "Handler": "main.handler",
        "Code": {"ZipFile": make_zip()},
    }


# Creating and reading


def test_created_function_can_be_fetched(functions: LambdaClient, settings: dict[str, Any]) -> None:
    name = settings["FunctionName"]
    code = settings["Code"]["ZipFile"]

    created = functions.create_function(
        **settings,
        Timeout=10,
        MemorySize=256,
        Environment={"Variables": {"GREETING": "h\u00e9llo"}},
    )
    got = functions.get_function(FunctionName=name)["Configuration"]
    configuration = functions.get_function_configuration(FunctionName=name)

    assert created["ResponseMetadata"]["HTTPStatusCode"] == 201
    assert created["FunctionName"] == name
    assert created["FunctionArn"] == f"arn:aws:lambda:home-1:{ACCOUNT}:function:{name}"
    assert created["Runtime"] == "python3.14"
    assert created["Role"] == settings["Role"]
    assert created["Handler"] == "main.handler"
    assert created["Timeout"] == 10
    assert created["MemorySize"] == 256
    assert created["Environment"] == {"Variables": {"GREETING": "h\u00e9llo"}}
    assert created["PackageType"] == "Zip"
    assert created["Version"] == "$LATEST"
    assert created["CodeSize"] == len(code)
    assert created["CodeSha256"] == base64.b64encode(hashlib.sha256(code).digest()).decode()
    # As in 2019-09-27T20:01:21.447+0000.
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+0000", created["LastModified"])
    for response in (got, configuration):
        assert {key: response.get(key) for key in created if key != "ResponseMetadata"} == {
            key: value for key, value in created.items() if key != "ResponseMetadata"
        }


def test_defaults(functions: LambdaClient, settings: dict[str, Any]) -> None:
    created = functions.create_function(**settings)

    assert created["Timeout"] == 3
    assert created["MemorySize"] == 128


def test_waiters_work(functions: LambdaClient, settings: dict[str, Any]) -> None:
    """Scripts often wait like this between creating or updating a function and invoking it."""
    name = settings["FunctionName"]
    functions.create_function(**settings)
    functions.get_waiter("function_exists").wait(FunctionName=name)
    functions.get_waiter("function_active").wait(FunctionName=name)
    functions.get_waiter("function_active_v2").wait(FunctionName=name)

    functions.update_function_code(FunctionName=name, ZipFile=make_zip("handler = None"))
    functions.get_waiter("function_updated").wait(FunctionName=name)
    functions.get_waiter("function_updated_v2").wait(FunctionName=name)


@pytest.mark.parametrize("form", ["{arn}", "{arn}:$LATEST", f"{ACCOUNT}:function:{{name}}"])
def test_function_can_be_named_by_its_arn(
    functions: LambdaClient, settings: dict[str, Any], form: str
) -> None:
    created = functions.create_function(**settings)
    name = created["FunctionName"]

    got = functions.get_function(FunctionName=form.format(arn=created["FunctionArn"], name=name))

    assert got["Configuration"]["FunctionName"] == name


def test_function_in_another_region_or_version_is_missing(
    functions: LambdaClient, settings: dict[str, Any]
) -> None:
    arn = functions.create_function(**settings)["FunctionArn"]

    assert_missing(functions, arn.replace("home-1", "eu-west-1"))
    assert_missing(functions, arn.replace(ACCOUNT, "111111111111"))
    assert_missing(functions, f"{arn}:1")


def test_name_can_be_used_only_once(functions: LambdaClient, settings: dict[str, Any]) -> None:
    created = functions.create_function(**settings)

    with pytest.raises(ClientError) as caught:
        functions.create_function(**{**settings, "Code": {"ZipFile": make_zip("other = 1")}})

    assert_error(caught.value, "ResourceConflictException", 409)
    got = functions.get_function_configuration(FunctionName=settings["FunctionName"])
    assert got["CodeSha256"] == created["CodeSha256"]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"FunctionName": "a b"}, id="name-with-a-space"),
        pytest.param({"FunctionName": "../up"}, id="name-with-a-path"),
        pytest.param({"FunctionName": "x" * 65}, id="long-name"),
        pytest.param({"Runtime": "python9.9"}, id="unknown-runtime"),
        pytest.param({"Handler": "main handler"}, id="handler-with-a-space"),
        pytest.param({"Role": f"arn:aws:iam::{ACCOUNT}:role/missing"}, id="missing-role"),
        pytest.param({"Role": "reader"}, id="role-without-an-ARN"),
        pytest.param({"Timeout": 1801}, id="long-timeout"),
        pytest.param({"MemorySize": 10241}, id="too-much-memory"),
        pytest.param({"Code": {"ZipFile": b"not a zip file"}}, id="not-a-zip"),
        pytest.param({"Code": {"ZipFile": make_zip()[:-30]}}, id="damaged-zip"),
        # AWS sets these itself, and says that they "cannot be set".
        pytest.param(
            {"Environment": {"Variables": {"AWS_ACCESS_KEY_ID": "x"}}}, id="reserved-variable"
        ),
        pytest.param({"Environment": {"Variables": {"_HANDLER": "x"}}}, id="reserved-handler"),
        pytest.param({"Environment": {"Variables": {"1A": "x"}}}, id="variable-with-a-digit"),
        pytest.param({"Environment": {"Variables": {"A=B": "x"}}}, id="variable-with-an-equals"),
        pytest.param({"Environment": {"Variables": {"AB": "x" * 4096}}}, id="large-environment"),
    ],
)
def test_invalid_setting_is_refused(
    functions: LambdaClient, settings: dict[str, Any], change: dict[str, Any]
) -> None:
    with pytest.raises(ClientError) as caught:
        functions.create_function(**{**settings, **change})

    assert_error(caught.value, "InvalidParameterValueException", 400)
    assert_missing(functions, settings["FunctionName"])


def test_code_that_unpacks_to_over_250_mb_is_refused(
    functions: LambdaClient, settings: dict[str, Any]
) -> None:
    """A small zip file can hold enough zeros to fill the disk."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("main.py", "")
        with archive.open("zeros", "w") as entry:
            for _ in range(251):
                entry.write(bytes(MIB))

    with pytest.raises(ClientError) as caught:
        functions.create_function(**{**settings, "Code": {"ZipFile": buffer.getvalue()}})

    assert_error(caught.value, "InvalidParameterValueException", 400)
    assert_missing(functions, settings["FunctionName"])


def test_request_with_over_50_mb_of_code_is_refused(
    functions: LambdaClient, settings: dict[str, Any]
) -> None:
    code = make_zip(bytes(60 * MIB))

    with pytest.raises(ClientError) as caught:
        functions.create_function(**{**settings, "Code": {"ZipFile": code}})

    assert_error(caught.value, "RequestEntityTooLargeException", 413)
    assert_missing(functions, settings["FunctionName"])


def test_code_cannot_escape_from_its_directory(installation: Installation) -> None:
    """Whether such a zip file is refused or made safe is up to the server."""
    root = installation.data_dir.parent
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.py", "def handler(event, context): return 1")
        for depth in range(1, 8):
            archive.writestr("../" * depth + "escaped", "x")
        archive.writestr(f"{root}/escaped", "x")
        link = zipfile.ZipInfo("link")
        link.external_attr = 0o120777 << 16  # a symbolic link
        archive.writestr(link, str(root))
        archive.writestr("link/escaped", "x")

    with installation.run() as server:
        role = f"arn:aws:iam::{ACCOUNT}:role/{server.create_role()}"
        try:
            server.functions().create_function(
                FunctionName="recognisable",
                Runtime="python3.14",
                Role=role,
                Handler="main.handler",
                Code={"ZipFile": buffer.getvalue()},
            )
        except ClientError as error:
            assert_error(error, "InvalidParameterValueException", 400)

    assert {path.name for path in root.iterdir()} == {"data", "server.log"}
    for path in installation.data_dir.rglob("*"):
        assert not path.is_symlink()
        # Names never become paths.
        assert "recognisable" not in path.name


# Unsupported requests


type Request = Callable[[LambdaClient, str], object]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"Runtime": "nodejs22.x"}, id="another-language"),
        pytest.param({"Code": {"S3Bucket": "bucket", "S3Key": "key"}}, id="code-in-S3"),
        pytest.param({"PackageType": "Image", "Code": {"ImageUri": "image"}}, id="image"),
        pytest.param({"Layers": ["arn:aws:lambda:home-1:0:layer:name:1"]}, id="layers"),
        pytest.param({"Publish": True}, id="publish"),
        pytest.param({"VpcConfig": {"SubnetIds": ["subnet-1"]}}, id="VPC"),
        pytest.param({"Tags": {"team": "a"}}, id="tags"),
        pytest.param({"Description": "text"}, id="description"),
        pytest.param({"EphemeralStorage": {"Size": 1024}}, id="ephemeral-storage"),
        pytest.param({"TracingConfig": {"Mode": "Active"}}, id="tracing"),
        pytest.param({"DeadLetterConfig": {"TargetArn": "arn:aws:sqs:::q"}}, id="dead-letter"),
        pytest.param({"KMSKeyArn": "arn:aws:kms:home-1:0:key/1"}, id="encryption-key"),
    ],
)
def test_function_with_unsupported_setting_is_not_created(
    functions: LambdaClient, settings: dict[str, Any], change: dict[str, Any]
) -> None:
    with pytest.raises(ClientError) as caught:
        functions.create_function(**{**settings, **change})

    assert_error(caught.value, "NotImplemented", 501)
    assert_missing(functions, settings["FunctionName"])


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(
            lambda functions, name: functions.update_function_configuration(
                FunctionName=name, Timeout=5
            ),
            id="UpdateFunctionConfiguration",
        ),
        pytest.param(
            lambda functions, name: functions.update_function_code(
                FunctionName=name, ZipFile=make_zip("new = 1"), Publish=True
            ),
            id="UpdateFunctionCode-Publish",
        ),
        # Ignoring this one would change the code when asked only to check the request.
        pytest.param(
            lambda functions, name: functions.update_function_code(
                FunctionName=name, ZipFile=make_zip("new = 1"), DryRun=True
            ),
            id="UpdateFunctionCode-DryRun",
        ),
        # This one would replace someone else's change.
        pytest.param(
            lambda functions, name: functions.update_function_code(
                FunctionName=name, ZipFile=make_zip("new = 1"), RevisionId="1"
            ),
            id="UpdateFunctionCode-RevisionId",
        ),
        pytest.param(
            lambda functions, name: functions.publish_version(FunctionName=name),
            id="PublishVersion",
        ),
        pytest.param(
            lambda functions, name: functions.put_function_concurrency(
                FunctionName=name, ReservedConcurrentExecutions=0
            ),
            id="PutFunctionConcurrency",
        ),
        pytest.param(
            lambda functions, name: functions.add_permission(
                FunctionName=name,
                StatementId="s",
                Action="lambda:InvokeFunction",
                Principal="s3.amazonaws.com",
            ),
            id="AddPermission",
        ),
        # Queues for events belong to milestone 6.
        pytest.param(
            lambda functions, name: functions.invoke(FunctionName=name, InvocationType="Event"),
            id="Invoke-Event",
        ),
        pytest.param(
            lambda functions, name: functions.invoke(FunctionName=name, InvocationType="DryRun"),
            id="Invoke-DryRun",
        ),
    ],
)
def test_unsupported_request_changes_nothing(
    functions: LambdaClient, settings: dict[str, Any], request_: Request
) -> None:
    functions.create_function(**settings)
    before = functions.get_function_configuration(FunctionName=settings["FunctionName"])

    with pytest.raises(ClientError) as caught:
        request_(functions, settings["FunctionName"])

    assert_error(caught.value, "NotImplemented", 501)
    after = functions.get_function_configuration(FunctionName=settings["FunctionName"])
    del before["ResponseMetadata"], after["ResponseMetadata"]
    assert after == before


# Listing


def test_list_functions_in_pages(functions: LambdaClient, settings: dict[str, Any]) -> None:
    names = {f"page-{uuid.uuid4().hex}" for _ in range(3)}
    for name in names:
        functions.create_function(**{**settings, "FunctionName": name})

    pages = list(
        functions.get_paginator("list_functions").paginate(PaginationConfig={"PageSize": 2})
    )

    assert all(len(page["Functions"]) <= 2 for page in pages)
    listed = [function["FunctionName"] for page in pages for function in page["Functions"]]
    assert len(listed) == len(set(listed))
    assert names <= set(listed)


# Updating and deleting


def test_updated_code_is_described(functions: LambdaClient, settings: dict[str, Any]) -> None:
    name = settings["FunctionName"]
    created = functions.create_function(**settings, Timeout=10)
    code = make_zip("def handler(event, context): return 'updated'")

    updated = functions.update_function_code(FunctionName=name, ZipFile=code)
    got = functions.get_function_configuration(FunctionName=name)

    for response in (updated, got):
        assert response["CodeSize"] == len(code)
        assert response["CodeSha256"] == base64.b64encode(hashlib.sha256(code).digest()).decode()
        assert response["Timeout"] == 10
        assert response["LastModified"] >= created["LastModified"]


def test_invalid_update_changes_nothing(functions: LambdaClient, settings: dict[str, Any]) -> None:
    name = settings["FunctionName"]
    created = functions.create_function(**settings)

    with pytest.raises(ClientError) as caught:
        functions.update_function_code(FunctionName=name, ZipFile=b"not a zip file")

    assert_error(caught.value, "InvalidParameterValueException", 400)
    got = functions.get_function_configuration(FunctionName=name)
    assert got["CodeSha256"] == created["CodeSha256"]


def test_deleted_function_is_gone(functions: LambdaClient, settings: dict[str, Any]) -> None:
    name = settings["FunctionName"]
    functions.create_function(**settings)

    functions.delete_function(FunctionName=name)

    assert_missing(functions, name)
    listed = functions.get_paginator("list_functions").paginate().search("Functions[].FunctionName")
    assert name not in list(listed)
    functions.create_function(**settings)  # the name can be used again


@pytest.mark.parametrize(
    "request_",
    [
        lambda functions, name: functions.get_function(FunctionName=name),
        lambda functions, name: functions.get_function_configuration(FunctionName=name),
        lambda functions, name: functions.update_function_code(
            FunctionName=name, ZipFile=make_zip()
        ),
        lambda functions, name: functions.delete_function(FunctionName=name),
        lambda functions, name: functions.invoke(FunctionName=name),
    ],
    ids=["GetFunction", "GetFunctionConfiguration", "UpdateFunctionCode", "Delete", "Invoke"],
)
def test_missing_function(functions: LambdaClient, request_: Request) -> None:
    with pytest.raises(ClientError) as caught:
        request_(functions, "missing")

    assert_error(caught.value, "ResourceNotFoundException", 404)


def test_replaced_and_deleted_code_leaves_nothing_on_disk(installation: Installation) -> None:
    def holding(marker: bytes) -> bool:
        return any(
            marker in path.read_bytes()
            for path in installation.data_dir.rglob("*")
            if path.is_file()
        )

    with installation.run() as server:
        function = server.deploy("# first-marker")
        assert holding(b"first-marker")

        function.update("# second-marker")
        assert holding(b"second-marker")
        assert not holding(b"first-marker")

        server.functions().delete_function(FunctionName=function.name)
        assert not holding(b"second-marker")
