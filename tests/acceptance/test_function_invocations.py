"""What a function receives, and what the caller gets back.

Reference:
- https://docs.aws.amazon.com/lambda/latest/api/API_Invoke.html
- https://docs.aws.amazon.com/lambda/latest/dg/python-handler.html
- https://docs.aws.amazon.com/lambda/latest/dg/python-context.html
- https://docs.aws.amazon.com/lambda/latest/dg/python-logging.html
- https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html
- https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html (the fields of an error)
- https://docs.aws.amazon.com/lambda/latest/dg/troubleshooting-execution.html
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_lambda import LambdaClient

if TYPE_CHECKING:
    from conftest import Installation, Server

MIB = 1024 * 1024

ECHO = "def handler(event, context): return event"

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(300)]


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


# Input and output


def test_event_and_result_are_json(server: Server) -> None:
    function = server.deploy(ECHO)
    event = {"text": "caf\u00e9 \U0001f600 \x00", "list": [1, 2.5, None, True], "empty": {}}

    assert function.result(event) == event
    assert function.result(None) is None


def test_response_describes_the_invocation(server: Server, functions: LambdaClient) -> None:
    function = server.deploy(ECHO)

    response = functions.invoke(FunctionName=function.name, Payload=b"[1]")

    assert response["StatusCode"] == 200
    assert response["ExecutedVersion"] == "$LATEST"
    assert "FunctionError" not in response
    assert "LogResult" not in response


def test_invocation_without_a_payload(server: Server, functions: LambdaClient) -> None:
    function = server.deploy("def handler(event, context): return repr(event)")

    response = functions.invoke(FunctionName=function.name)

    assert response["Payload"].read() == b'"{}"'


def test_payload_that_is_not_json_is_refused(server: Server, functions: LambdaClient) -> None:
    function = server.deploy(ECHO)

    with pytest.raises(ClientError) as caught:
        functions.invoke(FunctionName=function.name, Payload=b"{not json")

    assert_error(caught.value, "InvalidRequestContentException", 400)


def test_payloads_may_have_up_to_6_mb(server: Server, functions: LambdaClient) -> None:
    function = server.deploy(ECHO)
    event = "x" * (5 * MIB)
    assert function.result(event) == event

    with pytest.raises(ClientError) as caught:
        functions.invoke(FunctionName=function.name, Payload=b'"%s"' % (b"x" * 7 * MIB))

    assert_error(caught.value, "RequestTooLargeException", 413)


def test_result_over_6_mb_is_an_error(server: Server) -> None:
    function = server.deploy(f"def handler(event, context): return 'x' * {7 * MIB}")

    assert "x" * 1000 not in str(function.error())


# Code


def test_updated_code_is_used(server: Server) -> None:
    list_files = (
        "import os\ndef handler(event, context): return os.listdir(os.path.dirname(__file__))"
    )
    function = server.deploy(list_files, files={"old.py": ""})
    assert "old.py" in function.result()

    function.update(list_files, files={"new.py": ""})

    # All of the old zip file goes, not only the files that the new one replaces.
    files = function.result()
    assert "new.py" in files
    assert "old.py" not in files


def test_update_does_not_disturb_a_running_invocation(server: Server, bucket: str) -> None:
    source = """
import waiting

def handler(event, context):
    waiting.wait(event)
    with open(__file__) as file:  # it might have been replaced or removed by now
        return "waiting" in file.read()
"""
    function = server.deploy_waiting(bucket, source)

    with function.start(bucket) as invocation:
        function.update(ECHO)
        outcome = invocation.finish()

    assert not outcome.failed, outcome.log
    assert outcome.payload is True
    assert function.result("new code") == "new code"


def test_handler_in_a_package(server: Server) -> None:
    function = server.deploy(
        ECHO,
        files={"package/__init__.py": "", "package/module.py": "import main\nrun = main.handler"},
        Handler="package.module.run",
    )

    assert function.result("event") == "event"


def test_each_invocation_starts_afresh(server: Server) -> None:
    source = """
import os
count = 0

def handler(event, context):
    global count
    count += 1
    left_behind = os.path.exists("/tmp/file")
    open("/tmp/file", "w").close()
    return [count, left_behind]
"""
    function = server.deploy(source)

    assert [function.result() for _ in range(2)] == [[1, False], [1, False]]


def test_invocations_run_at_the_same_time(server: Server, bucket: str) -> None:
    function = server.deploy_waiting(bucket)

    with function.start(bucket) as first, function.start(bucket) as second:
        assert len(function.containers()) == 2
        # In this order, so that they can't be waiting for each other.
        assert second.finish().payload == "finished"
        assert first.finish().payload == "finished"


# The handler's surroundings


def test_context(server: Server) -> None:
    source = """
def handler(event, context):
    return {
        "name": context.function_name,
        "version": context.function_version,
        "arn": context.invoked_function_arn,
        "memory": int(context.memory_limit_in_mb),
        "request_id": context.aws_request_id,
        "remaining": context.get_remaining_time_in_millis(),
    }
"""
    function = server.deploy(source, Timeout=20, MemorySize=192)

    outcome = function.invoke()

    remaining = outcome.payload.pop("remaining")
    assert 10_000 < remaining <= 20_000
    assert outcome.payload == {
        "name": function.name,
        "version": "$LATEST",
        "arn": f"arn:aws:lambda:home-1:000000000000:function:{function.name}",
        "memory": 192,
        "request_id": outcome.request_id,
    }


def test_environment_variables(server: Server) -> None:
    own = {"GREETING": "h\u00e9llo\nthere = $HOME", "EMPTY": ""}
    function = server.deploy(
        "import os\ndef handler(event, context): return dict(os.environ)",
        Environment={"Variables": own},
        MemorySize=192,
    )

    environment = function.result()

    expected = {
        **own,
        "AWS_REGION": "home-1",
        "AWS_DEFAULT_REGION": "home-1",
        "AWS_LAMBDA_FUNCTION_NAME": function.name,
        "AWS_LAMBDA_FUNCTION_VERSION": "$LATEST",
        "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": "192",
        "_HANDLER": "main.handler",
    }
    assert {name: environment.get(name) for name in expected} == expected
    # Nothing of the server's own, such as the admin's secret.
    assert not [name for name in environment if name.startswith("MINICLOUD")]
    assert server.secret_access_key not in environment.values()


# Logs


def test_log_has_what_the_function_wrote(server: Server) -> None:
    source = """
import logging, os, sys

def handler(event, context):
    print("printed")
    print("to stderr", file=sys.stderr)
    logging.getLogger().warning("logged")
    os.system("echo from another program")
    return "returned"
"""
    outcome = server.deploy(source).invoke()

    assert outcome.payload == "returned"
    for text in ("printed", "to stderr", "logged", "from another program"):
        assert text in outcome.log


def test_only_the_end_of_a_long_log_is_returned(server: Server) -> None:
    source = """
def handler(event, context):
    for number in range(2000):
        print(f"line {number}")
"""
    outcome = server.deploy(source).invoke()

    assert "line 1999" in outcome.log
    assert "line 1\n" not in outcome.log
    assert len(outcome.log.encode()) <= 4096


# Failures. The request itself succeeds, and the response says that the function failed.


def test_exception(server: Server) -> None:
    source = """
def handler(event, context):
    print("about to fail")
    helper()

def helper():
    raise ValueError("caf\u00e9")
"""
    outcome = server.deploy(source).invoke()

    assert outcome.failed
    assert outcome.payload["errorType"] == "ValueError"
    assert outcome.payload["errorMessage"] == "caf\u00e9"
    assert "main.py" in "".join(outcome.payload["stackTrace"])
    assert "helper" in "".join(outcome.payload["stackTrace"])
    assert "about to fail" in outcome.log
    assert "ValueError" in outcome.log


@pytest.mark.parametrize(
    ("source", "handler", "error_type"),
    [
        pytest.param(ECHO, "missing.handler", "Runtime.ImportModuleError", id="no-module"),
        pytest.param("import missing", "main.handler", "Runtime.ImportModuleError", id="import"),
        pytest.param(ECHO, "main.missing", "Runtime.HandlerNotFound", id="no-handler"),
        pytest.param(
            "def handler(event, context): return object()",
            "main.handler",
            "Runtime.MarshalError",
            id="result-is-not-JSON",
        ),
    ],
)
def test_unusable_handler(server: Server, source: str, handler: str, error_type: str) -> None:
    error = server.deploy(source, Handler=handler).error()

    assert error["errorType"] == error_type
    assert error["errorMessage"]


@pytest.mark.parametrize("status", [0, 3])
def test_exit(server: Server, status: int) -> None:
    function = server.deploy(f"import os\ndef handler(event, context): os._exit({status})")

    error = function.error()

    assert error["errorType"] == "Runtime.ExitError"
    if status:
        assert f"exit status {status}" in error["errorMessage"]
    function.assert_no_containers()


def test_infinite_loop_is_stopped_at_the_timeout(server: Server) -> None:
    function = server.deploy(
        "def handler(event, context):\n  print('looping', flush=True)\n  while True: pass",
        Timeout=2,
    )

    started = time.monotonic()
    outcome = function.invoke()

    assert 2 <= time.monotonic() - started < 15
    assert outcome.failed
    assert outcome.payload["errorType"] == "Sandbox.Timedout"
    assert "Task timed out after 2.00 seconds" in outcome.payload["errorMessage"]
    assert "looping" in outcome.log
    function.assert_no_containers()


def test_endless_import_is_stopped_too(server: Server) -> None:
    """AWS allows 10 seconds for this part, whatever the timeout."""
    function = server.deploy("while True: pass", Timeout=1)

    started = time.monotonic()
    error = function.error()

    assert time.monotonic() - started < 25
    assert error["errorType"] == "Sandbox.Timedout"
    function.assert_no_containers()


def test_memory_hog_is_stopped(server: Server) -> None:
    function = server.deploy(
        "def handler(event, context): return len(bytearray(300 * 2**20))", Timeout=20
    )

    error = function.error()

    assert error["errorType"] == "Runtime.ExitError"
    assert "signal: killed" in error["errorMessage"]
    function.assert_no_containers()


def test_more_memory_can_be_asked_for(server: Server) -> None:
    function = server.deploy(
        "def handler(event, context): return len(bytearray(300 * 2**20))",
        Timeout=20,
        MemorySize=512,
    )

    assert function.result() == 300 * MIB


def test_server_without_podman_still_does_everything_else(
    installation: Installation, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        function = server.deploy(ECHO)
        with pytest.raises(ClientError) as caught:
            function.invoke()

        assert_error(caught.value, "ServiceException", 500)
        s3.put_object(Bucket="bucket", Key="key", Body=b"body")
        assert s3.get_object(Bucket="bucket", Key="key")["Body"].read() == b"body"
