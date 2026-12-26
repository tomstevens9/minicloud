"""Who may do what with functions, and what functions may do themselves.

Reference:
- https://docs.aws.amazon.com/service-authorization/latest/reference/list_awslambda.html
- https://docs.aws.amazon.com/lambda/latest/dg/lambda-api-permissions-ref.html
- https://docs.aws.amazon.com/lambda/latest/dg/lambda-intro-execution-role.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_passrole.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_temp_use-resources.html
- https://docs.aws.amazon.com/lambda/latest/api/CommonErrors.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (InvalidToken)
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient
from mypy_boto3_lambda import LambdaClient
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Server, User

ARN = "arn:aws:lambda:home-1:000000000000:function"
ROLE_ARN = "arn:aws:iam::000000000000:role"
ALLOW_ALL = {"Effect": "Allow", "Action": "*", "Resource": "*"}

# Returns the object's body, or the error code.
READ = """
import boto3
from botocore.exceptions import ClientError

def handler(event, context):
    try:
        got = boto3.client("s3").get_object(Bucket=event, Key="key")
        return got["Body"].read().decode()
    except ClientError as error:
        return error.response["Error"]["Code"]
"""

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(300)]


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def make_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.py", "def handler(event, context): return 1")
    return buffer.getvalue()


def allow_read(bucket: str) -> dict[str, str]:
    return {
        "Effect": "Allow",
        "Action": "s3:GetObject",
        "Resource": f"arn:aws:s3:::{bucket}/*",
    }


# Users


@pytest.mark.parametrize(
    ("action", "resource", "request_"),
    [
        pytest.param(
            "lambda:GetFunction",
            f"{ARN}:NAME",
            lambda functions, name: functions.get_function(FunctionName=name),
            id="GetFunction",
        ),
        pytest.param(
            "lambda:GetFunctionConfiguration",
            f"{ARN}:NAME",
            lambda functions, name: functions.get_function_configuration(FunctionName=name),
            id="GetFunctionConfiguration",
        ),
        pytest.param(
            "lambda:ListFunctions",
            "*",
            lambda functions, _: functions.list_functions(),
            id="ListFunctions",
        ),
        pytest.param(
            "lambda:UpdateFunctionCode",
            f"{ARN}:NAME",
            lambda functions, name: functions.update_function_code(
                FunctionName=name, ZipFile=make_zip()
            ),
            id="UpdateFunctionCode",
        ),
        # This action's name differs from the operation's.
        pytest.param(
            "lambda:InvokeFunction",
            f"{ARN}:NAME",
            lambda functions, name: functions.invoke(FunctionName=name),
            id="Invoke",
        ),
        pytest.param(
            "lambda:DeleteFunction",
            f"{ARN}:NAME",
            lambda functions, name: functions.delete_function(FunctionName=name),
            id="DeleteFunction",
        ),
    ],
)
def test_operation_needs_its_permission(
    server: Server,
    user: User,
    action: str,
    resource: str,
    request_: Callable[[LambdaClient, str], object],
) -> None:
    """It is refused with every permission but this one, and works with only this one."""
    name = server.deploy("def handler(event, context): return 1").name
    resource = resource.replace("NAME", name)

    user.set_policy(ALLOW_ALL, {"Effect": "Deny", "Action": action, "Resource": resource})
    with pytest.raises(ClientError) as caught:
        request_(user.functions(), name)
    assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy({"Effect": "Allow", "Action": action, "Resource": resource})
    request_(user.functions(), name)


def test_creating_a_function_needs_permission_to_pass_its_role(server: Server, user: User) -> None:
    """Otherwise, someone could use a function to do what only its role may."""
    name = f"function-{uuid.uuid4().hex}"
    role = f"{ROLE_ARN}/{server.create_role()}"
    create = {"Effect": "Allow", "Action": "lambda:CreateFunction", "Resource": f"{ARN}:{name}"}
    pass_role = {"Effect": "Allow", "Action": "iam:PassRole", "Resource": role}
    other_role = {**pass_role, "Resource": f"{ROLE_ARN}/other"}

    def request() -> object:
        return user.functions().create_function(
            FunctionName=name,
            Runtime="python3.14",
            Role=role,
            Handler="main.handler",
            Code={"ZipFile": make_zip()},
        )

    for statements in ([create], [create, other_role], [pass_role]):
        user.set_policy(*statements)
        with pytest.raises(ClientError) as caught:
            request()
        assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy(create, pass_role)
    request()


def test_refusal_does_not_reveal_whether_a_function_exists(server: Server, user: User) -> None:
    for name in (server.deploy("").name, "missing"):
        with pytest.raises(ClientError) as caught:
            user.functions().invoke(FunctionName=name)
        assert_error(caught.value, "AccessDeniedException", 403)


def test_wrong_credentials_are_refused(server: Server) -> None:
    with pytest.raises(ClientError) as unknown_key:
        server.functions(access_key_id="AKIAUNKNOWN000000000").list_functions()
    with pytest.raises(ClientError) as wrong_secret:
        server.functions(secret_access_key="wrong").list_functions()

    assert_error(unknown_key.value, "UnrecognizedClientException", 403)
    assert_error(wrong_secret.value, "InvalidSignatureException", 403)


# Functions


def test_function_can_do_only_what_its_role_allows(server: Server, s3: S3Client) -> None:
    buckets = [f"test-{uuid.uuid4().hex}" for _ in range(2)]
    for bucket in buckets:
        s3.create_bucket(Bucket=bucket)
        s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    function = server.deploy(READ, allow_read(buckets[0]))

    assert function.result(buckets[0]) == "body"
    assert function.result(buckets[1]) == "AccessDenied"


def test_changes_to_a_role_take_effect_immediately(
    server: Server, s3: S3Client, iam: IAMClient, bucket: str
) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    function = server.deploy(READ)
    assert function.result(bucket) == "AccessDenied"

    iam.put_role_policy(
        RoleName=function.role,
        PolicyName="policy",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": allow_read(bucket)}),
    )
    assert function.result(bucket) == "body"

    iam.delete_role_policy(RoleName=function.role, PolicyName="policy")
    assert function.result(bucket) == "AccessDenied"


def test_function_loses_access_when_its_role_is_deleted(
    server: Server, s3: S3Client, iam: IAMClient, bucket: str
) -> None:
    """AWS doesn't say how the invocation fails, only that a role is needed for access."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    function = server.deploy(READ, allow_read(bucket))
    assert function.result(bucket) == "body"
    iam.delete_role_policy(RoleName=function.role, PolicyName="policy")
    iam.delete_role(RoleName=function.role)

    try:
        assert function.invoke(bucket).payload != "body"
    except ClientError as error:
        assert error.response["ResponseMetadata"]["HTTPStatusCode"] >= 400


def test_function_can_use_the_other_services(server: Server) -> None:
    other = server.deploy("def handler(event, context): return event + 1")
    source = """
import json
import boto3

def handler(event, context):
    boto3.client("iam").list_users()
    response = boto3.client("lambda").invoke(FunctionName=event, Payload="1")
    return json.loads(response["Payload"].read())
"""
    function = server.deploy(
        source,
        {"Effect": "Allow", "Action": "iam:ListUsers", "Resource": "*"},
        {"Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": f"{ARN}:{other.name}"},
        Timeout=30,
    )

    assert function.result(other.name) == 2


# A function's credentials


def test_credentials_work_only_with_their_token_and_during_the_invocation(
    server: Server, bucket: str
) -> None:
    source = """
import os, waiting

def handler(event, context):
    names = ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"]
    waiting.wait(event, [os.environ[name] for name in names])
"""
    function = server.deploy_waiting(bucket, source)

    def client(key_id: str, secret: str, token: str | None) -> S3Client:
        return boto3.client(
            "s3",
            endpoint_url=server.endpoint_url,
            region_name="home-1",
            aws_access_key_id=key_id,
            aws_secret_access_key=secret,
            aws_session_token=token,
        )

    def refusal(s3: S3Client) -> dict[str, Any]:
        with pytest.raises(ClientError) as caught:
            s3.put_object(Bucket=bucket, Key="refused", Body=b"")
        return {**caught.value.response["Error"]}

    with function.start(bucket) as invocation:
        key_id, secret, token = invocation.message
        assert key_id.startswith("ASIA")
        client(key_id, secret, token).put_object(Bucket=bucket, Key="allowed", Body=b"")

        assert refusal(client(key_id, secret, "wrong"))["Code"] == "InvalidToken"
        # AWS doesn't say which of these it is.
        without_token = refusal(client(key_id, secret, None))
        assert without_token["Code"] in ("InvalidAccessKeyId", "InvalidToken")
        invocation.finish()

    # Credentials last longer than this in AWS, where nothing says when an invocation has ended.
    after = refusal(client(key_id, secret, token))
    assert after["Code"] in ("ExpiredToken", "InvalidAccessKeyId")


def test_token_with_a_users_key_is_refused(server: Server, user: User, bucket: str) -> None:
    user.set_policy(ALLOW_ALL)
    s3 = boto3.client(
        "s3",
        endpoint_url=server.endpoint_url,
        region_name="home-1",
        aws_access_key_id=user.access_key_id,
        aws_secret_access_key=user.secret_access_key,
        aws_session_token="token",
    )

    with pytest.raises(ClientError) as caught:
        s3.put_object(Bucket=bucket, Key="key", Body=b"")

    assert_error(caught.value, "InvalidToken", 400)
