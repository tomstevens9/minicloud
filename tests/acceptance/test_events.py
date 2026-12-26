"""New objects trigger functions, with retries.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-filtering.html
- https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html
- https://docs.aws.amazon.com/lambda/latest/api/API_Invoke.html (TooManyRequestsException)

The number of attempts comes from SPEC.md, and is the same as Lambda's. So are the delays unless
they are configured: one minute, then two. These tests configure shorter ones.
"""

from __future__ import annotations

import base64
import itertools
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_plus

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation, Server, User

# Long enough for an event that should not have been sent to arrive.
SETTLE_SECONDS = 3

FAILING = """
import recording

def handler(event, context):
    recording.record(event)
    raise RuntimeError("no luck")
"""
FAILING_TWICE = """
import recording

def handler(event, context):
    if recording.record(event) < 3:
        raise RuntimeError("no luck")
"""

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(300)]


@pytest.fixture
def records(s3: S3Client) -> str:
    """A bucket for what functions record. It triggers nothing."""
    name = f"records-{uuid.uuid4().hex}"
    s3.create_bucket(Bucket=name)
    return name


def only_entry(event: Any) -> Any:
    """An event is about one object: "Amazon S3 event notifications send one event entry"."""
    assert event.keys() == {"Records"}
    [entry] = event["Records"]
    return entry


# What the function is given


def test_event_describes_the_upload(
    server: Server, user: User, s3: S3Client, bucket: str, records: str
) -> None:
    user.set_policy(
        {"Effect": "Allow", "Action": "s3:PutObject", "Resource": f"arn:aws:s3:::{bucket}/*"}
    )
    server.notify(bucket, server.deploy_recording(records))
    [configuration] = s3.get_bucket_notification_configuration(Bucket=bucket)[
        "LambdaFunctionConfigurations"
    ]
    before = datetime.now(UTC)
    # The key is AWS's example of how one is encoded.
    response = user.s3().put_object(Bucket=bucket, Key="red flower.jpg", Body=b"petals")
    after = datetime.now(UTC)

    entry = only_entry(server.wait_for_records(records, 1)[0].event)

    # "We recommend that you do an equal-to comparison on the major version number."
    assert entry["eventVersion"].split(".")[0] == "2"
    assert entry["eventSource"] == "aws:s3"
    assert entry["awsRegion"] == "home-1"
    assert entry["eventName"] == "ObjectCreated:Put"
    assert entry["eventTime"].endswith("Z")
    # It has only milliseconds.
    moment = datetime.fromisoformat(entry["eventTime"])
    assert before - timedelta(milliseconds=1) <= moment <= after
    user_id = server.iam().get_user(UserName=user.name)["User"]["UserId"]
    assert entry["userIdentity"] == {"principalId": user_id}
    assert entry["requestParameters"] == {"sourceIPAddress": "127.0.0.1"}
    request_id = response["ResponseMetadata"]["HTTPHeaders"]["x-amz-request-id"]
    assert entry["responseElements"]["x-amz-request-id"] == request_id
    assert entry["s3"]["s3SchemaVersion"] == "1.0"
    assert entry["s3"]["configurationId"] == configuration["Id"]
    assert entry["s3"]["bucket"]["name"] == bucket
    assert entry["s3"]["bucket"]["arn"] == f"arn:aws:s3:::{bucket}"
    described = entry["s3"]["object"]
    assert described["key"] == "red+flower.jpg"
    assert described["size"] == len(b"petals")
    assert described["eTag"] == response["ETag"].strip('"')
    assert described.get("versionId") is None
    int(described["sequencer"], 16)


@pytest.mark.parametrize("key", ["a/b/c.txt", "caf\u00e9 100%.txt", "a+b&c=d.txt"])
def test_key_can_be_decoded(
    server: Server, s3: S3Client, bucket: str, records: str, key: str
) -> None:
    server.notify(bucket, server.deploy_recording(records))
    s3.put_object(Bucket=bucket, Key=key, Body=b"")

    entry = only_entry(server.wait_for_records(records, 1)[0].event)
    assert unquote_plus(entry["s3"]["object"]["key"]) == key


def test_multipart_upload_triggers_once_when_it_is_complete(
    server: Server, s3: S3Client, bucket: str, records: str
) -> None:
    server.notify(bucket, server.deploy_recording(records))
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key="big")["UploadId"]
    part = s3.upload_part(Bucket=bucket, Key="big", UploadId=upload_id, PartNumber=1, Body=b"part")
    time.sleep(SETTLE_SECONDS)
    assert server.records(records) == []

    completed = s3.complete_multipart_upload(
        Bucket=bucket,
        Key="big",
        UploadId=upload_id,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
    )

    entry = only_entry(server.wait_for_records(records, 1)[0].event)
    assert entry["eventName"] == "ObjectCreated:CompleteMultipartUpload"
    assert entry["multipartUploadEventData"] == {"uploadId": upload_id}
    assert entry["s3"]["object"]["key"] == "big"
    assert entry["s3"]["object"]["size"] == len(b"part")
    assert entry["s3"]["object"]["eTag"] == completed["ETag"].strip('"')


def test_later_event_for_a_key_has_a_greater_sequencer(
    server: Server, s3: S3Client, bucket: str, records: str
) -> None:
    server.notify(bucket, server.deploy_recording(records))
    etags = [
        s3.put_object(Bucket=bucket, Key="key", Body=body)["ETag"].strip('"')
        for body in (b"1", b"2", b"3")
    ]

    server.wait_for_records(records, 3)
    time.sleep(SETTLE_SECONDS)
    objects = [only_entry(record.event)["s3"]["object"] for record in server.records(records)]
    # An event may arrive more than once, and in any order.
    sequence = {described["eTag"]: int(described["sequencer"], 16) for described in objects}
    assert sorted(sequence, key=lambda etag: sequence[etag]) == etags
    assert len(set(sequence.values())) == 3


# Which uploads trigger which functions


def test_only_keys_with_the_prefix_and_the_suffix_trigger(
    server: Server, s3: S3Client, bucket: str, records: str
) -> None:
    server.notify(bucket, server.deploy_recording(records), prefix="images/", suffix=".jpg")
    for key in ("images/a.png", "other/a.jpg", "a.jpg", "images/a.JPG", "images/a.jpg/b"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"")
    s3.put_object(Bucket=bucket, Key="images/a.jpg", Body=b"")

    server.wait_for_records(records, 1)
    time.sleep(SETTLE_SECONDS)
    assert {record.key for record in server.records(records)} == {"images/a.jpg"}


def test_filters_are_url_encoded(server: Server, s3: S3Client, bucket: str, records: str) -> None:
    """AWS: "If your prefix or suffix contains a space, you must replace it with the "+"
    character", and other special characters must be percent-encoded."""
    function = server.deploy_recording(records)
    server.notify(bucket, function, prefix="holiday+photos/caf%C3%A9")
    # This key would match if the filter were not decoded.
    s3.put_object(Bucket=bucket, Key="holiday+photos/caf%C3%A9", Body=b"")
    s3.put_object(Bucket=bucket, Key="holiday photos/caf\u00e9.jpg", Body=b"")

    server.wait_for_records(records, 1)
    time.sleep(SETTLE_SECONDS)
    found = {record.key for record in server.records(records)}
    assert found == {"holiday photos/caf\u00e9.jpg"}


def test_each_function_gets_its_own_events(
    server: Server, s3: S3Client, bucket: str, records: str
) -> None:
    source = """
import os
import recording

def handler(event, context):
    recording.record(event, os.environ["AWS_LAMBDA_FUNCTION_NAME"])
"""
    functions = {suffix: server.deploy_recording(records, source) for suffix in (".jpg", ".png")}
    triggers: list[Any] = [
        {
            "LambdaFunctionArn": f"arn:aws:lambda:home-1:000000000000:function:{function.name}",
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "suffix", "Value": suffix}]}},
        }
        for suffix, function in functions.items()
    ]
    s3.put_bucket_notification_configuration(
        Bucket=bucket, NotificationConfiguration={"LambdaFunctionConfigurations": triggers}
    )
    s3.put_object(Bucket=bucket, Key="a.jpg", Body=b"")
    s3.put_object(Bucket=bucket, Key="b.png", Body=b"")

    server.wait_for_records(records, 2)
    time.sleep(SETTLE_SECONDS)
    found = {(record.key, record.note) for record in server.records(records)}
    assert found == {("a.jpg", functions[".jpg"].name), ("b.png", functions[".png"].name)}


def test_nothing_else_triggers(server: Server, s3: S3Client, bucket: str, records: str) -> None:
    s3.put_object(Bucket=bucket, Key="before", Body=b"")
    server.notify(bucket, server.deploy_recording(records))
    # An upload that fails.
    wrong = base64.b64encode(bytes(4)).decode()
    with pytest.raises(ClientError) as caught:
        s3.put_object(Bucket=bucket, Key="failed", Body=b"body", ChecksumCRC32=wrong)
    assert caught.value.response["Error"]["Code"] == "BadDigest"
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key="aborted")["UploadId"]
    s3.upload_part(Bucket=bucket, Key="aborted", UploadId=upload_id, PartNumber=1, Body=b"part")
    s3.abort_multipart_upload(Bucket=bucket, Key="aborted", UploadId=upload_id)
    s3.get_object(Bucket=bucket, Key="before")
    s3.delete_object(Bucket=bucket, Key="before")
    # The only one that should.
    s3.put_object(Bucket=bucket, Key="stored", Body=b"")
    server.wait_for_records(records, 1)
    s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration={})
    s3.put_object(Bucket=bucket, Key="after", Body=b"")

    time.sleep(SETTLE_SECONDS)
    assert {record.key for record in server.records(records)} == {"stored"}


def test_upload_does_not_wait_for_the_function(
    server: Server, s3: S3Client, bucket: str, records: str
) -> None:
    source = """
import time
import recording

def handler(event, context):
    recording.record(event, "started")
    time.sleep(6)
    recording.record(event, "finished")
"""
    server.notify(bucket, server.deploy_recording(records, source))
    started = time.monotonic()
    s3.put_object(Bucket=bucket, Key="key", Body=b"")
    assert time.monotonic() - started < 5

    notes = [record.note for record in server.wait_for_records(records, 2)]
    assert notes[:2] == ["started", "finished"]


# Failures


def test_failing_event_is_retried_and_then_kept(installation: Installation) -> None:
    with installation.run(retry_delay=2) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        s3.create_bucket(Bucket="records")
        function = server.deploy_recording("records", FAILING)
        server.notify("uploads", function)
        s3.put_object(Bucket="uploads", Key="key", Body=b"")

        failed = installation.wait_for_failed_event()
        attempts = server.records("records")

        assert failed["function"] == function.name
        assert failed["attempts"] == 3
        assert len(attempts) == 3
        assert [record.event for record in attempts] == [failed["event"]] * 3
        assert attempts[0].key == "key"
        first, second = (b.time - a.time for a, b in itertools.pairwise(attempts))
        assert first >= 2
        assert second >= 4
        # The object is there all the same.
        assert s3.get_object(Bucket="uploads", Key="key")["Body"].read() == b""

        # Longer than any delay so far, to see that there is no fourth attempt.
        time.sleep(10)
        assert len(server.records("records")) == 3

    # Nor when the server starts again. The event is still kept.
    with installation.run(retry_delay=2) as server:
        time.sleep(SETTLE_SECONDS)
        assert len(server.records("records")) == 3
    assert installation.failed_events() == [failed]


def test_event_that_succeeds_in_the_end_has_not_failed(installation: Installation) -> None:
    with installation.run(retry_delay=1) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        s3.create_bucket(Bucket="records")
        server.notify("uploads", server.deploy_recording("records", FAILING_TWICE))
        s3.put_object(Bucket="uploads", Key="key", Body=b"")

        server.wait_for_records("records", 3)
        time.sleep(SETTLE_SECONDS)
        assert len(server.records("records")) == 3
        assert installation.failed_events() == []


def test_event_for_a_deleted_function_is_kept(installation: Installation) -> None:
    """Uploads still work, and the event is not lost without a trace."""
    with installation.run(retry_delay=1) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        function = server.deploy("def handler(event, context): pass")
        server.notify("uploads", function)
        server.functions().delete_function(FunctionName=function.name)

        s3.put_object(Bucket="uploads", Key="key", Body=b"body")

        failed = installation.wait_for_failed_event()
        assert failed["function"] == function.name
        assert only_entry(failed["event"])["s3"]["object"]["key"] == "key"
        assert s3.get_object(Bucket="uploads", Key="key")["Body"].read() == b"body"


# The limit on how many functions run at once. See SPEC.md.


def test_event_waits_while_too_many_functions_are_running(installation: Installation) -> None:
    """Waiting is not a failed attempt. AWS: throttled events go back to the queue for hours."""
    with installation.run(max_functions=1, retry_delay=1) as server:
        s3 = server.client()
        for name in ("uploads", "records", "waiting"):
            s3.create_bucket(Bucket=name)
        server.notify("uploads", server.deploy_recording("records"))
        with server.deploy_waiting("waiting").start("waiting") as invocation:
            s3.put_object(Bucket="uploads", Key="key", Body=b"")
            # Three attempts would be over by now.
            time.sleep(8)
            assert server.records("records") == []
            assert installation.failed_events() == []
            assert invocation.finish().payload == "finished"

        assert server.wait_for_records("records", 1)[0].key == "key"


def test_invocation_is_refused_while_too_many_functions_are_running(
    installation: Installation,
) -> None:
    with installation.run(max_functions=1) as server:
        server.client().create_bucket(Bucket="waiting")
        function = server.deploy("def handler(event, context): return 'finished'")
        with server.deploy_waiting("waiting").start("waiting") as invocation:
            with pytest.raises(ClientError) as caught:
                function.invoke()
            error: Any = caught.value.response
            assert error["Error"]["Code"] == "TooManyRequestsException"
            assert error["ResponseMetadata"]["HTTPStatusCode"] == 429
            assert error["Reason"] == "ConcurrentInvocationLimitExceeded"
            invocation.finish()

        assert function.result() == "finished"
