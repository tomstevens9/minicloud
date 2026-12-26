"""Choosing which functions a bucket triggers. test_events.py is about the events themselves.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutBucketNotificationConfiguration.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetBucketNotificationConfiguration.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_LambdaFunctionConfiguration.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-filtering.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html

AWS says that overlapping filters and functions that don't exist are refused, but not with which
error. These tests expect InvalidArgument, which has not been checked against real S3.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Server, User

CREATED = "s3:ObjectCreated:*"
ARN = "arn:aws:lambda:home-1:000000000000:function"
TOPIC = "arn:aws:sns:home-1:000000000000:topic"
QUEUE = "arn:aws:sqs:home-1:000000000000:queue"

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(120)]


@pytest.fixture(scope="module")
def function(server: Server) -> str:
    """The ARN of a function that exists. These tests never run it."""
    return f"{ARN}:{server.deploy('def handler(event, context): pass').name}"


def trigger(function: str, id: str | None = None, **filters: str) -> dict[str, Any]:
    configuration: dict[str, Any] = {"LambdaFunctionArn": function, "Events": [CREATED]}
    if id is not None:
        configuration["Id"] = id
    if filters:
        rules = [{"Name": name, "Value": value} for name, value in filters.items()]
        configuration["Filter"] = {"Key": {"FilterRules": rules}}
    return configuration


def put(s3: S3Client, bucket: str, *triggers: Any) -> None:
    s3.put_bucket_notification_configuration(
        Bucket=bucket, NotificationConfiguration={"LambdaFunctionConfigurations": triggers}
    )


def get(s3: S3Client, bucket: str) -> dict[str, Any]:
    """The whole configuration, which has no elements if there are no notifications."""
    response: dict[str, Any] = dict(s3.get_bucket_notification_configuration(Bucket=bucket))
    assert response.pop("ResponseMetadata")["HTTPStatusCode"] == 200
    return response


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def test_new_bucket_has_no_notifications(s3: S3Client, bucket: str) -> None:
    assert get(s3, bucket) == {}


def test_configuration_is_returned_as_it_was_given(
    s3: S3Client, bucket: str, function: str
) -> None:
    triggers = [
        trigger(function, "pictures", prefix="images/", suffix=".jpg"),
        trigger(function, "encoded", prefix="holiday+photos/caf%C3%A9"),
        trigger(function, "<&>", prefix="logs/"),
    ]

    put(s3, bucket, *triggers)

    returned = get(s3, bucket)
    assert returned.keys() == {"LambdaFunctionConfigurations"}
    by_id = {entry["Id"]: entry for entry in returned["LambdaFunctionConfigurations"]}
    assert by_id == {entry["Id"]: entry for entry in triggers}


def test_missing_ids_are_chosen(s3: S3Client, bucket: str, function: str) -> None:
    put(s3, bucket, trigger(function, prefix="a/"), trigger(function, prefix="b/"))

    ids = [entry["Id"] for entry in get(s3, bucket)["LambdaFunctionConfigurations"]]
    assert all(ids)
    assert len(set(ids)) == 2


def test_configuration_is_replaced_and_removed(s3: S3Client, bucket: str, function: str) -> None:
    put(s3, bucket, trigger(function, "first", prefix="a/"))
    put(s3, bucket, trigger(function, "second"))
    assert get(s3, bucket) == {"LambdaFunctionConfigurations": [trigger(function, "second")]}

    s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration={})
    assert get(s3, bucket) == {}


def test_deleted_bucket_forgets_its_configuration(s3: S3Client, bucket: str, function: str) -> None:
    put(s3, bucket, trigger(function))
    s3.delete_bucket(Bucket=bucket)
    s3.create_bucket(Bucket=bucket)
    assert get(s3, bucket) == {}


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(lambda s3, name: get(s3, name), id="get"),
        pytest.param(lambda s3, name: put(s3, name), id="put"),
    ],
)
def test_bucket_must_exist(
    s3: S3Client, bucket_name: str, request_: Callable[[S3Client, str], object]
) -> None:
    with pytest.raises(ClientError) as caught:
        request_(s3, bucket_name)
    assert_error(caught.value, "NoSuchBucket", 404)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # The first three are AWS's own examples.
        pytest.param({}, {"prefix": "images"}, id="everything"),
        pytest.param({"suffix": "jpg"}, {"suffix": "pg"}, id="suffixes"),
        pytest.param({"prefix": "images", "suffix": "jpg"}, {"suffix": "jpg"}, id="both"),
        pytest.param({"prefix": "images/"}, {"prefix": "images/new/"}, id="prefixes"),
        pytest.param({"prefix": "images/"}, {"suffix": ".jpg"}, id="prefix-and-suffix"),
        pytest.param({"prefix": "a+b"}, {"prefix": "a%20b"}, id="encoded-differently"),
    ],
)
def test_overlapping_filters_are_refused(
    s3: S3Client, bucket: str, function: str, first: dict[str, str], second: dict[str, str]
) -> None:
    put(s3, bucket, trigger(function, "original"))
    before = get(s3, bucket)

    with pytest.raises(ClientError) as caught:
        put(s3, bucket, trigger(function, "1", **first), trigger(function, "2", **second))

    assert_error(caught.value, "InvalidArgument", 400)
    assert get(s3, bucket) == before


def test_same_prefix_with_different_suffixes_is_accepted(
    s3: S3Client, bucket: str, function: str
) -> None:
    """One of AWS's examples."""
    put(
        s3,
        bucket,
        trigger(function, "1", prefix="images", suffix=".jpg"),
        trigger(function, "2", prefix="images", suffix=".png"),
    )
    assert len(get(s3, bucket)["LambdaFunctionConfigurations"]) == 2


@pytest.mark.parametrize(
    "triggers",
    [
        pytest.param(lambda _: [trigger(f"{ARN}:does-not-exist")], id="missing-function"),
        pytest.param(
            lambda function: [trigger(function.replace("home-1", "eu-west-2"))], id="other-region"
        ),
        pytest.param(
            lambda function: [
                trigger(function, "same", prefix="a/"),
                trigger(function, "same", prefix="b/"),
            ],
            id="repeated-ID",
        ),
    ],
)
def test_unusable_configuration_changes_nothing(
    s3: S3Client, bucket: str, function: str, triggers: Callable[[str], list[Any]]
) -> None:
    put(s3, bucket, trigger(function, "original"))
    before = get(s3, bucket)

    with pytest.raises(ClientError) as caught:
        put(s3, bucket, *triggers(function))

    assert_error(caught.value, "InvalidArgument", 400)
    assert get(s3, bucket) == before


@pytest.mark.parametrize(
    "configuration",
    [
        pytest.param(
            lambda _: {"TopicConfigurations": [{"TopicArn": TOPIC, "Events": [CREATED]}]},
            id="topic",
        ),
        pytest.param(
            lambda _: {"QueueConfigurations": [{"QueueArn": QUEUE, "Events": [CREATED]}]},
            id="queue",
        ),
        pytest.param(lambda _: {"EventBridgeConfiguration": {}}, id="EventBridge"),
        pytest.param(
            lambda function: {
                "LambdaFunctionConfigurations": [
                    trigger(function) | {"Events": [CREATED, "s3:ObjectRemoved:*"]}
                ]
            },
            id="removals",
        ),
        # Valid in AWS. SPEC.md has only s3:ObjectCreated:*.
        pytest.param(
            lambda function: {
                "LambdaFunctionConfigurations": [
                    trigger(function) | {"Events": ["s3:ObjectCreated:Put"]}
                ]
            },
            id="only-PutObject",
        ),
    ],
)
def test_unsupported_notifications_are_refused(
    s3: S3Client, bucket: str, function: str, configuration: Callable[[str], Any]
) -> None:
    put(s3, bucket, trigger(function, "original"))
    before = get(s3, bucket)

    with pytest.raises(ClientError) as caught:
        s3.put_bucket_notification_configuration(
            Bucket=bucket, NotificationConfiguration=configuration(function)
        )

    assert_error(caught.value, "NotImplemented", 501)
    assert get(s3, bucket) == before


def test_validation_of_functions_cannot_be_skipped(
    s3: S3Client, bucket: str, function: str
) -> None:
    triggers: list[Any] = [trigger(function)]
    with pytest.raises(ClientError) as caught:
        s3.put_bucket_notification_configuration(
            Bucket=bucket,
            NotificationConfiguration={"LambdaFunctionConfigurations": triggers},
            SkipDestinationValidation=True,
        )
    assert_error(caught.value, "NotImplemented", 501)
    assert get(s3, bucket) == {}


@pytest.mark.parametrize(
    ("action", "request_"),
    [
        # These actions' names differ from the operations'.
        pytest.param("s3:GetBucketNotification", lambda s3, bucket: get(s3, bucket), id="get"),
        pytest.param("s3:PutBucketNotification", lambda s3, bucket: put(s3, bucket), id="put"),
    ],
)
def test_operation_needs_its_permission(
    user: User, bucket: str, action: str, request_: Callable[[S3Client, str], object]
) -> None:
    """It is refused with every permission but this one, and works with only this one."""
    resource = f"arn:aws:s3:::{bucket}"
    allow_all = {"Effect": "Allow", "Action": "*", "Resource": "*"}
    user.set_policy(allow_all, {"Effect": "Deny", "Action": action, "Resource": resource})
    with pytest.raises(ClientError) as caught:
        request_(user.s3(), bucket)
    assert_error(caught.value, "AccessDenied", 403)

    user.set_policy({"Effect": "Allow", "Action": action, "Resource": resource})
    request_(user.s3(), bucket)
