"""What a function is told about a new object.

https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html
"""

import json
from urllib.parse import quote_plus

from minicloud.identity import ACCOUNT
from minicloud.storage import ObjectCreated


def object_created(event: ObjectCreated, region: str) -> str:
    """The event as JSON."""
    record: dict[str, object] = {
        "eventVersion": "2.7",
        "eventSource": "aws:s3",
        "awsRegion": region,
        "eventTime": event.happened_at.strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{event.happened_at.microsecond // 1000:03d}Z",
        "eventName": "ObjectCreated:Put"
        if event.upload_id is None
        else "ObjectCreated:CompleteMultipartUpload",
        "userIdentity": {"principalId": event.origin.principal},
        "requestParameters": {"sourceIPAddress": event.origin.address},
        "responseElements": {"x-amz-request-id": event.origin.request_id},
        "s3": {
            "s3SchemaVersion": "1.0",
            "configurationId": event.notification,
            "bucket": {
                "name": event.bucket,
                "ownerIdentity": {"principalId": ACCOUNT},
                "arn": f"arn:aws:s3:::{event.bucket}",
            },
            "object": {
                "key": quote_plus(event.key, safe="/"),
                "size": event.size,
                "eTag": event.etag,
                "sequencer": f"{event.number:016X}",
            },
        },
    }
    if event.upload_id is not None:
        record["multipartUploadEventData"] = {"uploadId": event.upload_id}
    return json.dumps({"Records": [record]})
