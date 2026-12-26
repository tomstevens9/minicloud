"""Which functions a bucket's new objects trigger."""

import uuid

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.functions import FunctionNotFound, Functions
from minicloud.gateway.call import Call, xml_response
from minicloud.gateway.errors import S3Error
from minicloud.gateway.xml import Content, Element, parse
from minicloud.storage import Notification

_EVENT = "s3:ObjectCreated:*"
_FILTERS = ("prefix", "suffix")


async def get_notifications(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetBucketNotificationConfiguration.html"""
    notifications = await run_in_threadpool(call.storage.get_notifications, call.bucket)
    return xml_response(
        "NotificationConfiguration",
        [
            ("CloudFunctionConfiguration", _describe(notification, call.functions))
            for notification in notifications
        ],
    )


async def put_notifications(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutBucketNotificationConfiguration.html"""
    document = await call.read_document()

    def put() -> None:
        notifications = [
            _parse_notification(element, call.functions)
            for element in parse(document, "NotificationConfiguration")
        ]
        call.storage.set_notifications(call.bucket, notifications)

    await run_in_threadpool(put)
    return Response()


def _describe(notification: Notification, functions: Functions) -> Content:
    fields: list[tuple[str, Content]] = [
        ("Id", notification.id),
        ("CloudFunction", functions.arn(notification.function)),
        ("Event", _EVENT),
    ]
    rules: list[tuple[str, Content]] = [
        ("FilterRule", [("Name", name), ("Value", value)])
        for name, value in zip(_FILTERS, (notification.prefix, notification.suffix), strict=True)
        if value is not None
    ]
    if rules:
        fields.append(("Filter", [("S3Key", rules)]))
    return fields


def _parse_notification(element: Element, functions: Functions) -> Notification:
    if element.name != "CloudFunctionConfiguration":
        raise S3Error("NotImplemented", f"{element.name} is not implemented.")
    notification_id = arn = None
    events = []
    filters: dict[str, str] | None = None
    for child in element:
        match child.name:
            case "Id" if notification_id is None:
                notification_id = child.value
            case "CloudFunction" if arn is None:
                arn = child.value.strip()
            case "Event":
                events.append(child.value.strip())
            case "Filter" if filters is None:
                filters = _parse_filter(child)
            case "Id" | "CloudFunction" | "Filter":
                raise S3Error("MalformedXML")
            case _:
                raise S3Error("NotImplemented", f"{child.name} is not implemented.")
    if arn is None or not events:
        raise S3Error("MalformedXML")
    if set(events) != {_EVENT}:
        raise S3Error("NotImplemented", f"The only event implemented is {_EVENT}.")
    filters = filters or {}
    return Notification(
        notification_id or str(uuid.uuid4()),
        _find_function(arn, functions),
        filters.get("prefix"),
        filters.get("suffix"),
    )


def _parse_filter(element: Element) -> dict[str, str]:
    filters: dict[str, str] = {}
    for key in element:
        if key.name != "S3Key":
            raise S3Error("NotImplemented", f"{key.name} is not implemented.")
        for rule in key:
            if rule.name != "FilterRule" or sorted(field.name for field in rule) != [
                "Name",
                "Value",
            ]:
                raise S3Error("MalformedXML")
            fields = {field.name: field.value for field in rule}
            name = fields["Name"].strip()
            if name not in _FILTERS or name in filters:
                raise S3Error(
                    "InvalidArgument", "A filter may have one rule named prefix and one suffix."
                )
            filters[name] = fields["Value"]
    return filters


def _find_function(arn: str, functions: Functions) -> str:
    """The name of a function that exists."""
    prefix = functions.arn("")
    name = arn.removeprefix(prefix)
    if arn.startswith(prefix):
        try:
            return functions.get(name).name
        except FunctionNotFound:
            pass
    raise S3Error("InvalidArgument", f"There is no function {arn!a}.")
