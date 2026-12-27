"""Chooses the operation for a request, and refuses anything it would not understand.

Many S3 operations differ from a basic one only by a query parameter or header, so ignoring an
unknown one could do something quite different from what was asked.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes

from minicloud.gateway import buckets, bulk_delete, listing, multipart, notifications, objects
from minicloud.gateway.call import Call, Operation, check_body_headers
from minicloud.gateway.errors import S3Error

_SIGNING_HEADERS = frozenset({"x-amz-date", "x-amz-content-sha256", "x-amz-security-token"})

# Standard headers that change what an operation does. The rest, such as User-Agent, are harmless.
_UNSUPPORTED_HEADERS = frozenset(
    {
        "cache-control",
        "content-disposition",
        "content-language",
        "expires",
        "if-match",
        "if-modified-since",
        "if-none-match",
        "if-range",
        "if-unmodified-since",
    }
)

_LIST_BUCKETS = Operation("ListBuckets", "s3:ListAllMyBuckets", buckets.list_buckets)
_BUCKET_OPERATIONS = {
    "PUT": Operation(
        "CreateBucket",
        "s3:CreateBucket",
        buckets.create_bucket,
        default_headers={"x-amz-acl": "private"},
    ),
    "HEAD": Operation("HeadBucket", "s3:ListBucket", buckets.head_bucket),
    "DELETE": Operation("DeleteBucket", "s3:DeleteBucket", buckets.delete_bucket),
}
_LISTING_PARAMETERS = frozenset({"prefix", "delimiter", "max-keys", "encoding-type"})
_LIST_OBJECTS = Operation(
    "ListObjects", "s3:ListBucket", listing.list_objects, query=_LISTING_PARAMETERS | {"marker"}
)
_LIST_OBJECTS_V2 = Operation(
    "ListObjectsV2",
    "s3:ListBucket",
    listing.list_objects_v2,
    query=_LISTING_PARAMETERS | {"list-type", "continuation-token", "start-after"},
)
_DELETE_OBJECTS = Operation(
    "DeleteObjects",
    "s3:DeleteObject",
    bulk_delete.delete_objects,
    query=frozenset({"delete"}),
    headers=frozenset({"x-amz-checksum-crc32", "x-amz-sdk-checksum-algorithm"}),
    checks_each_object=True,
)
_LIST_UPLOADS = Operation(
    "ListMultipartUploads",
    "s3:ListBucketMultipartUploads",
    multipart.list_multipart_uploads,
    query=frozenset(
        {"uploads", "prefix", "max-uploads", "encoding-type", "key-marker", "upload-id-marker"}
    ),
)
_BODY_CHECKSUMS = frozenset({"x-amz-checksum-crc32", "x-amz-sdk-checksum-algorithm"})
# These have a notification parameter.
_NOTIFICATION_OPERATIONS = {
    "GET": Operation(
        "GetBucketNotificationConfiguration",
        "s3:GetBucketNotification",
        notifications.get_notifications,
        query=frozenset({"notification"}),
    ),
    "PUT": Operation(
        "PutBucketNotificationConfiguration",
        "s3:PutBucketNotification",
        notifications.put_notifications,
        query=frozenset({"notification"}),
        headers=_BODY_CHECKSUMS,
    ),
}
_STANDARD_STORAGE = {"x-amz-storage-class": "STANDARD"}
_OBJECT_OPERATIONS = {
    "PUT": Operation(
        "PutObject",
        "s3:PutObject",
        objects.put_object,
        headers=_BODY_CHECKSUMS | {"if-none-match", "x-amz-checksum-sha256"},
        default_headers=_STANDARD_STORAGE,
        accepts_metadata=True,
    ),
    "GET": Operation(
        "GetObject",
        "s3:GetObject",
        objects.get_object,
        headers=frozenset({"x-amz-checksum-mode", "if-match"}),
    ),
    "HEAD": Operation(
        "HeadObject",
        "s3:GetObject",
        objects.head_object,
        headers=frozenset({"x-amz-checksum-mode"}),
    ),
    "DELETE": Operation("DeleteObject", "s3:DeleteObject", objects.delete_object),
}
_CREATE_UPLOAD = Operation(
    "CreateMultipartUpload",
    "s3:PutObject",
    multipart.create_multipart_upload,
    query=frozenset({"uploads"}),
    headers=frozenset({"x-amz-checksum-algorithm", "x-amz-checksum-type"}),
    default_headers=_STANDARD_STORAGE,
    accepts_metadata=True,
)
# These have an uploadId parameter.
_UPLOAD_OPERATIONS = {
    "PUT": Operation(
        "UploadPart",
        "s3:PutObject",
        multipart.upload_part,
        query=frozenset({"uploadId", "partNumber"}),
        headers=_BODY_CHECKSUMS,
    ),
    "GET": Operation(
        "ListParts",
        "s3:ListMultipartUploadParts",
        multipart.list_parts,
        query=frozenset({"uploadId", "max-parts", "part-number-marker"}),
    ),
    "POST": Operation(
        "CompleteMultipartUpload",
        "s3:PutObject",
        multipart.complete_multipart_upload,
        query=frozenset({"uploadId"}),
    ),
    "DELETE": Operation(
        "AbortMultipartUpload",
        "s3:AbortMultipartUpload",
        multipart.abort_multipart_upload,
        query=frozenset({"uploadId"}),
    ),
}


@dataclass(frozen=True)
class Target:
    """The bucket and key a URL refers to. Either may be empty."""

    bucket: str
    key: str


def parse_target(raw_path: bytes) -> Target:
    """Split a path-style URL. It must be the raw path, because "/" and "%2F" can differ."""
    bucket, _, key = raw_path.removeprefix(b"/").partition(b"/")
    try:
        return Target(unquote_to_bytes(bucket).decode(), unquote_to_bytes(key).decode())
    except UnicodeDecodeError:
        raise S3Error("InvalidURI") from None


def parse_query(query_string: bytes) -> dict[str, str]:
    query: dict[str, str] = {}
    for parameter in query_string.split(b"&"):
        if not parameter:
            continue
        raw_name, _, raw_value = parameter.partition(b"=")
        try:
            name = unquote_to_bytes(raw_name).decode()
            value = unquote_to_bytes(raw_value).decode()
        except UnicodeDecodeError:
            raise S3Error("InvalidURI") from None
        if name in query:
            raise S3Error("InvalidArgument", f"The parameter '{name}' was given twice.")
        query[name] = value
    return query


def choose_operation(method: str, target: Target, query: Mapping[str, str]) -> Operation:
    operation: Operation | None = None
    if not target.bucket:
        operation = _LIST_BUCKETS if method == "GET" and not target.key else None
    elif not target.key and "notification" in query:
        operation = _NOTIFICATION_OPERATIONS.get(method)
    elif not target.key and method == "GET" and "uploads" in query:
        operation = _LIST_UPLOADS
    elif not target.key and method == "GET":
        operation = _LIST_OBJECTS_V2 if "list-type" in query else _LIST_OBJECTS
    elif not target.key and method == "POST":
        operation = _DELETE_OBJECTS if "delete" in query else None
    elif not target.key:
        operation = _BUCKET_OPERATIONS.get(method)
    elif "uploadId" in query:
        operation = _UPLOAD_OPERATIONS.get(method)
    elif method == "POST":
        operation = _CREATE_UPLOAD if "uploads" in query else None
    else:
        operation = _OBJECT_OPERATIONS.get(method)
    if operation is None:
        raise S3Error("NotImplemented")
    # AWS's SDK for Go adds the name of the operation.
    known = operation.query | ({"x-id"} if query.get("x-id") == operation.name else set())
    unknown = sorted(query.keys() - known)
    if unknown:
        raise S3Error("NotImplemented", f"The parameter '{unknown[0]}' is not implemented.")
    return operation


def check_headers(call: Call, operation: Operation) -> None:
    for name in call.request.headers:
        supported = name not in _UNSUPPORTED_HEADERS or name in operation.headers
        if name.startswith("x-amz-meta-"):
            supported = operation.accepts_metadata
        elif name.startswith("x-amz-"):
            supported = name in _SIGNING_HEADERS | operation.headers
        if name in operation.default_headers:
            supported = call.header(name) == operation.default_headers[name]
        if not supported:
            raise S3Error(
                "NotImplemented", f"The header '{name}' is not implemented, or not with this value."
            )
    check_body_headers(call, operation)
