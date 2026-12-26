"""Where code that works on Lambda, or a request that it accepts, could easily fail here.

Reference:
- https://docs.aws.amazon.com/lambda/latest/api/API_CreateFunction.html
- https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html
- https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
- https://github.com/aws/aws-lambda-python-runtime-interface-client (how results become JSON)
"""

from __future__ import annotations

import io
import os
import socket
import uuid
import zipfile
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import BotoCoreError, ClientError
from mypy_boto3_lambda import LambdaClient

if TYPE_CHECKING:
    from conftest import Installation, Server

ACCOUNT = "000000000000"

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(120)]


def make_zip(method: int = zipfile.ZIP_STORED, source: bytes = b"def handler(e, c): pass") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        archive.writestr("main.py", source)
    return buffer.getvalue()


def damaged_name() -> bytes:
    """A zip file whose only name is marked as UTF-8, but isn't."""
    code = bytearray(make_zip())
    entry = code.rindex(b"PK\x01\x02")
    code[entry + 9] |= 0x08
    code[code.rindex(b"main.py")] = 0xFF
    return bytes(code)


# Requests


@pytest.mark.parametrize(
    "form",
    ["arn:aws:lambda:home-1:{account}:function:{name}", "{account}:function:{name}"],
    ids=["arn", "partial-arn"],
)
def test_function_can_be_created_by_its_arn(
    server: Server, functions: LambdaClient, form: str
) -> None:
    name = f"function-{uuid.uuid4().hex}"

    created = functions.create_function(
        FunctionName=form.format(account=ACCOUNT, name=name),
        Runtime="python3.14",
        Role=f"arn:aws:iam::{ACCOUNT}:role/{server.create_role()}",
        Handler="main.handler",
        Code={"ZipFile": make_zip()},
    )

    assert created["FunctionName"] == name
    assert functions.get_function(FunctionName=name)["Configuration"]["FunctionName"] == name


def test_function_cannot_be_created_in_another_region(
    server: Server, functions: LambdaClient
) -> None:
    name = f"function-{uuid.uuid4().hex}"

    with pytest.raises(ClientError) as caught:
        functions.create_function(
            FunctionName=f"arn:aws:lambda:eu-west-1:{ACCOUNT}:function:{name}",
            Runtime="python3.14",
            Role=f"arn:aws:iam::{ACCOUNT}:role/{server.create_role()}",
            Handler="main.handler",
            Code={"ZipFile": make_zip()},
        )

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] in (400, 404)
    with pytest.raises(ClientError):
        functions.get_function(FunctionName=name)


@pytest.mark.parametrize(
    "code",
    [
        make_zip(zipfile.ZIP_BZIP2, os.urandom(1000))[:-200],
        make_zip(zipfile.ZIP_BZIP2),
        make_zip(zipfile.ZIP_LZMA),
        damaged_name(),
    ],
    ids=["cut-short", "bzip2", "lzma", "name"],
)
def test_unusable_zip_file_is_the_client_s_mistake(server: Server, code: bytes) -> None:
    function = server.deploy("def handler(event, context): return 1")

    with pytest.raises(ClientError) as caught:
        server.functions().update_function_code(FunctionName=function.name, ZipFile=code)

    assert caught.value.response["Error"]["Code"] == "InvalidParameterValueException"
    assert function.result() == 1


@pytest.mark.parametrize("known", [False, True], ids=["unknown-key", "known-key"])
def test_stalled_upload_does_not_block_others(server: Server, known: bool) -> None:
    """Anyone can start a request. Whether its signature is right shows only at the end."""
    function = server.deploy("def handler(event, context): return 1")
    key = server.create_user().access_key_id if known else "nobody"
    address = urlsplit(server.endpoint_url)
    head = (
        "POST /2015-03-31/functions HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"Authorization: AWS4-HMAC-SHA256 "
        f"Credential={key}/20260101/home-1/lambda/aws4_request, "
        f"SignedHeaders=host, Signature={'0' * 64}\r\n"
        "Content-Length: 1000\r\n\r\nx"
    )
    with socket.create_connection((address.hostname or "", address.port or 0)) as stalled:
        stalled.sendall(head.encode())
        # The server handles requests in the order they arrive, so it has the one above by now.
        server.functions().get_function(FunctionName=function.name)

        function.update("def handler(event, context): return 2")

    assert function.result() == 2


# What handlers can do


def test_result_may_have_decimals(server: Server, functions: LambdaClient) -> None:
    """DynamoDB's numbers are decimals, for example. Their digits are kept."""
    function = server.deploy(
        "from decimal import Decimal\n"
        "def handler(event, context):\n"
        "    return [Decimal('10'), Decimal('1.50'), Decimal('0.1234567890123456789'),\n"
        "            {'n': Decimal('-3')}, '1.50']"
    )

    response = functions.invoke(FunctionName=function.name)

    payload = response["Payload"].read().decode()
    assert "FunctionError" not in response, payload
    assert payload == '[10, 1.50, 0.1234567890123456789, {"n": -3}, "1.50"]'


def test_limit_on_results_counts_bytes_of_text(server: Server) -> None:
    """4.5 MB in UTF-8, but 9 MB if every character were escaped."""
    function = server.deploy(
        "def handler(event, context): return '\\u4e2d' * 1_500_000", MemorySize=512
    )

    assert function.result() == "\u4e2d" * 1_500_000


def test_result_that_is_not_text_is_an_error(server: Server) -> None:
    """Half of a pair of surrogates can't be written as UTF-8."""
    function = server.deploy("def handler(event, context): return chr(0xD800)")

    assert function.error()["errorType"] == "Runtime.MarshalError"


def test_function_can_send_many_requests_at_once(server: Server, bucket: str) -> None:
    function = server.deploy(
        """
import threading
from concurrent.futures import ThreadPoolExecutor
import boto3
from botocore.config import Config

COUNT = 120

def handler(event, context):
    # Without retries, so that every connection that fails shows.
    config = Config(max_pool_connections=COUNT, retries={"max_attempts": 0})
    s3 = boto3.client("s3", config=config)
    ready = threading.Barrier(COUNT, timeout=20)
    def put(number):
        ready.wait()
        s3.put_object(Bucket=event, Key=str(number), Body=b"x" * 100_000)
    with ThreadPoolExecutor(COUNT) as executor:
        return len(list(executor.map(put, range(COUNT))))
""",
        {"Effect": "Allow", "Action": "s3:PutObject", "Resource": f"arn:aws:s3:::{bucket}/*"},
        MemorySize=1024,
        Timeout=60,
    )

    assert function.result(bucket) == 120


def test_environment_describes_the_log_and_finds_libraries(server: Server) -> None:
    function = server.deploy(
        "import os\n"
        "def handler(event, context):\n"
        "    return dict(os.environ), context.log_group_name, context.log_stream_name"
    )

    environment, log_group, log_stream = function.result()

    assert environment["AWS_LAMBDA_LOG_GROUP_NAME"] == log_group
    assert environment["AWS_LAMBDA_LOG_STREAM_NAME"] == log_stream
    assert environment["AWS_LAMBDA_INITIALIZATION_TYPE"] == "on-demand"
    root = environment["LAMBDA_TASK_ROOT"]
    assert {root, f"{root}/lib"} <= set(environment["LD_LIBRARY_PATH"].split(":"))


# Containers


def test_container_of_a_deleted_function_is_removed_after_a_crash(
    installation: Installation,
) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        # It must not notice that the server has gone, or it would end by itself.
        source = (
            "import time, boto3\n"
            "def handler(event, context):\n"
            "    key = event['id'] + '/started'\n"
            "    boto3.client('s3').put_object(Bucket=event['bucket'], Key=key, Body=b'null')\n"
            "    time.sleep(35)"
        )
        function = server.deploy_waiting("bucket", source)
        with function.start("bucket") as invocation:
            server.functions().delete_function(FunctionName=function.name)
            server.kill()
            # The client retries first, but finds nobody.
            assert isinstance(invocation.future.exception(), BotoCoreError)
    assert function.containers()

    with installation.run():
        function.assert_no_containers(within_seconds=10)
