"""UpdateFunctionConfiguration, ListVersionsByFunction and GetFunctionCodeSigningConfig.

Reference:
- https://docs.aws.amazon.com/lambda/latest/api/API_UpdateFunctionConfiguration.html
- https://docs.aws.amazon.com/lambda/latest/api/API_ListVersionsByFunction.html
- https://docs.aws.amazon.com/lambda/latest/api/API_GetFunctionCodeSigningConfig.html
- https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError
from mypy_boto3_lambda import LambdaClient

if TYPE_CHECKING:
    from conftest import Function, Installation, Server, User

pytestmark = pytest.mark.timeout(120)

SOURCE = """
import os

def handler(event, context):
    return [os.environ.get("GREETING"), context.memory_limit_in_mb]

def other(event, context):
    return "other"
"""


def role_arn(name: str) -> str:
    return f"arn:aws:iam::000000000000:role/{name}"


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


@pytest.fixture
def functions(server: Server) -> LambdaClient:
    """Most tests in this file run no function, so they do not need the image."""
    return server.functions()


@pytest.fixture
def function(server: Server) -> Function:
    return server.deploy(
        SOURCE, Timeout=10, MemorySize=256, Environment={"Variables": {"GREETING": "hello"}}
    )


def configuration(functions: LambdaClient, name: str) -> dict[str, Any]:
    got: dict[str, Any] = {**functions.get_function_configuration(FunctionName=name)}
    del got["ResponseMetadata"]
    return got


# Updating


@pytest.mark.parametrize(
    "change",
    [
        {"Handler": "main.other"},
        {"Timeout": 20},
        {"MemorySize": 512},
        {"Environment": {"Variables": {"OTHER": "h\u00e9llo"}}},
    ],
    ids=lambda change: next(iter(change)),
)
def test_other_settings_are_kept(
    functions: LambdaClient, function: Function, change: dict[str, Any]
) -> None:
    before = configuration(functions, function.name)

    updated = functions.update_function_configuration(FunctionName=function.name, **change)

    after = configuration(functions, function.name)
    assert {**after, "LastModified": None} == {**before, **change, "LastModified": None}
    assert after["LastModified"] >= before["LastModified"]
    assert {key: updated.get(key) for key in after} == after
    functions.get_waiter("function_updated_v2").wait(FunctionName=function.name)


@pytest.mark.parametrize("environment", [{}, {"Variables": {}}], ids=["empty", "no-variables"])
def test_environment_can_be_removed(
    functions: LambdaClient, function: Function, environment: Any
) -> None:
    functions.update_function_configuration(FunctionName=function.name, Environment=environment)

    assert "Environment" not in configuration(functions, function.name)


@pytest.mark.parametrize(
    "environment", ["[]", '""', "false", '{"Variables": []}', '{"Variables": ""}']
)
def test_malformed_environment_changes_nothing(
    server: Server, function: Function, environment: str
) -> None:
    """boto3 refuses to send these, so the body is replaced before it is signed.

    AWS documents Environment and Variables as objects, but not the error for anything else.
    """
    functions = server.functions()
    before = configuration(functions, function.name)

    def replace_body(request: AWSRequest, **_: Any) -> None:
        if request.method == "PUT":
            request.data = f'{{"Environment": {environment}}}'.encode()

    functions.meta.events.register("before-sign.lambda", replace_body)
    with pytest.raises(ClientError) as caught:
        functions.update_function_configuration(FunctionName=function.name)

    assert_error(caught.value, "InvalidParameterValueException", 400)
    assert configuration(functions, function.name) == before


def test_role_can_be_changed(server: Server, functions: LambdaClient, function: Function) -> None:
    role = role_arn(server.create_role())

    functions.update_function_configuration(FunctionName=function.name, Role=role)

    assert configuration(functions, function.name)["Role"] == role


def test_nothing_special_may_be_asked_for(functions: LambdaClient, function: Function) -> None:
    functions.update_function_configuration(
        FunctionName=function.name,
        Runtime="python3.14",
        Description="",
        Layers=[],
        TracingConfig={"Mode": "PassThrough"},
        Timeout=20,
    )

    assert configuration(functions, function.name)["Timeout"] == 20


@pytest.mark.parametrize(
    ("change", "code", "status"),
    [
        pytest.param({"Timeout": 100_000}, "InvalidParameterValueException", 400, id="timeout"),
        pytest.param({"MemorySize": 100_000}, "InvalidParameterValueException", 400, id="memory"),
        pytest.param({"Handler": "a b"}, "InvalidParameterValueException", 400, id="handler"),
        pytest.param(
            {"Environment": {"Variables": {"AWS_REGION": "a"}}},
            "InvalidParameterValueException",
            400,
            id="reserved-variable",
        ),
        pytest.param(
            {"Role": role_arn("missing")}, "InvalidParameterValueException", 400, id="role"
        ),
        pytest.param({"Runtime": "nodejs22.x"}, "NotImplemented", 501, id="another-language"),
        pytest.param({"Description": "text"}, "NotImplemented", 501, id="description"),
        pytest.param({"TracingConfig": {"Mode": "Active"}}, "NotImplemented", 501, id="tracing"),
        pytest.param({"EphemeralStorage": {"Size": 1024}}, "NotImplemented", 501, id="storage"),
        # This one would replace someone else's change.
        pytest.param({"RevisionId": "1"}, "NotImplemented", 501, id="revision"),
    ],
)
def test_refused_update_changes_nothing(
    functions: LambdaClient, function: Function, change: dict[str, Any], code: str, status: int
) -> None:
    before = configuration(functions, function.name)

    with pytest.raises(ClientError) as caught:
        functions.update_function_configuration(
            **{"FunctionName": function.name, "Timeout": 20, **change}
        )

    assert_error(caught.value, code, status)
    assert configuration(functions, function.name) == before


def test_role_that_does_not_trust_lambda_is_refused(
    server: Server, functions: LambdaClient, function: Function
) -> None:
    role = role_arn(server.create_scheduler_role())

    with pytest.raises(ClientError) as caught:
        functions.update_function_configuration(FunctionName=function.name, Role=role)

    assert_error(caught.value, "InvalidParameterValueException", 400)


def test_permissions(server: Server, user: User, function: Function) -> None:
    """Changing the role needs iam:PassRole, or a user could give a function more than they have."""
    role = server.create_role()
    update = {
        "Effect": "Allow",
        "Action": "lambda:UpdateFunctionConfiguration",
        "Resource": f"arn:aws:lambda:home-1:000000000000:function:{function.name}",
    }

    with pytest.raises(ClientError) as nothing:
        user.functions().update_function_configuration(FunctionName=function.name, Timeout=20)
    user.set_policy(update)
    user.functions().update_function_configuration(FunctionName=function.name, Timeout=20)
    with pytest.raises(ClientError) as pass_role:
        user.functions().update_function_configuration(
            FunctionName=function.name, Role=role_arn(role)
        )
    user.set_policy(
        update, {"Effect": "Allow", "Action": "iam:PassRole", "Resource": role_arn(role)}
    )
    user.functions().update_function_configuration(FunctionName=function.name, Role=role_arn(role))

    assert_error(nothing.value, "AccessDeniedException", 403)
    assert_error(pass_role.value, "AccessDeniedException", 403)


def test_update_survives_the_server_being_killed(installation: Installation) -> None:
    with installation.run() as server:
        function = server.deploy(SOURCE)
        server.functions().update_function_configuration(FunctionName=function.name, Timeout=20)
        server.kill()

    with installation.run() as server:
        assert configuration(server.functions(), function.name)["Timeout"] == 20


@pytest.mark.usefixtures("function_runtime")
def test_next_invocation_has_the_new_settings(functions: LambdaClient, function: Function) -> None:
    assert function.result() == ["hello", "256"]

    functions.update_function_configuration(
        FunctionName=function.name,
        MemorySize=512,
        Environment={"Variables": {"GREETING": "goodbye"}},
    )
    assert function.result() == ["goodbye", "512"]

    functions.update_function_configuration(FunctionName=function.name, Handler="main.other")
    assert function.result() == "other"


@pytest.mark.usefixtures("function_runtime")
def test_running_invocation_keeps_its_settings(
    server: Server, functions: LambdaClient, bucket: str
) -> None:
    function = server.deploy_waiting(bucket)

    with function.start(bucket) as invocation:
        functions.update_function_configuration(FunctionName=function.name, Handler="main.missing")
        outcome = invocation.finish()

    assert outcome.payload == "finished"
    assert function.error()["errorType"] == "Runtime.HandlerNotFound"


# What this server doesn't have


def test_only_the_latest_version_exists(functions: LambdaClient, function: Function) -> None:
    listed = functions.list_versions_by_function(FunctionName=function.name)

    latest = configuration(functions, function.name)
    # AWS's example has the version at the end of the ARN too.
    latest["FunctionArn"] += ":$LATEST"
    assert listed["Versions"] == [latest]
    assert "NextMarker" not in listed


def test_there_is_no_code_signing(functions: LambdaClient, function: Function) -> None:
    got = functions.get_function_code_signing_config(FunctionName=function.name)

    assert got["FunctionName"] == function.name
    assert not got.get("CodeSigningConfigArn")


def test_missing_function_is_an_error(functions: LambdaClient) -> None:
    name = f"missing-{uuid.uuid4().hex}"
    with pytest.raises(ClientError) as update:
        functions.update_function_configuration(FunctionName=name, Timeout=5)
    with pytest.raises(ClientError) as versions:
        functions.list_versions_by_function(FunctionName=name)
    with pytest.raises(ClientError) as signing:
        functions.get_function_code_signing_config(FunctionName=name)

    for caught in (update, versions, signing):
        assert_error(caught.value, "ResourceNotFoundException", 404)
