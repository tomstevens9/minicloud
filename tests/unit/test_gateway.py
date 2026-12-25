"""The ASGI application on its own, for requests that boto3 never sends."""

import asyncio
import base64
import hashlib
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from urllib.parse import unquote

import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from starlette.types import Message

from minicloud.gateway import Gateway
from minicloud.gateway.xml import parse
from minicloud.identity import AccessKey, Identity
from minicloud.storage import ObjectInfo, ObjectProperties, Storage

ADMIN = AccessKey("admin", "secret")
REGION = "home-1"


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    storage = Storage(tmp_path)
    storage.create_bucket("bucket")
    yield storage
    storage.close()


def put(storage: Storage, *keys: str) -> None:
    for key in keys:
        with storage.create_upload("bucket", key, ObjectProperties("text/plain")) as upload:
            upload.commit()


def stored_keys(storage: Storage) -> list[str]:
    entries = storage.list_objects("bucket", limit=100).entries
    return [entry.key for entry in entries if isinstance(entry, ObjectInfo)]


def call(
    gateway: Gateway,
    method: str,
    path: str,
    headers: dict[str, str],
    receive: Callable[[], Awaitable[Message]],
) -> tuple[int, dict[bytes, bytes], str]:
    """Send a request, and return the status, headers and body of the response."""
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "method": method,
        "path": raw_path,
        "raw_path": raw_path.encode(),
        "query_string": query.encode(),
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
    }
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(gateway(scope, receive, send))
    body = b"".join(message.get("body", b"") for message in sent[1:])
    return sent[0]["status"], dict(sent[0]["headers"]), body.decode()


def call_signed(
    storage: Storage,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    identity: Identity | None = None,
    service: str = "s3",
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    # Unlike a client, this doesn't normalise the path.
    request = AWSRequest(method, f"http://localhost{path}", data=body)
    request.headers["Host"] = "localhost"
    request.headers["Content-Length"] = str(len(body))
    request.headers["Content-MD5"] = _md5(body)
    for name, value in (headers or {}).items():
        request.headers[name] = value
    request.context["payload_signing_enabled"] = True
    S3SigV4Auth(Credentials(ADMIN.id, ADMIN.secret), service, REGION).add_auth(request)

    waiting = [body]

    async def receive() -> Message:
        if not waiting:
            # Like a real connection, stay silent until the client goes away.
            await asyncio.Event().wait()
        return {"type": "http.request", "body": waiting.pop(), "more_body": False}

    gateway = Gateway(identity or Identity(ADMIN), storage, REGION)
    status, _, text = call(gateway, method, path, dict(request.headers.items()), receive)
    return status, text


def _md5(body: bytes) -> str:
    return base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode()


def test_refusal_does_not_wait_for_an_endless_body(storage: Storage) -> None:
    received = 0

    async def receive() -> Message:
        nonlocal received
        received += 1
        assert received < 5000, "the server is still reading"
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    gateway = Gateway(Identity(ADMIN), storage, REGION)
    headers = {"Host": "localhost", "Transfer-Encoding": "chunked"}
    status, response_headers, _ = call(gateway, "PUT", "/bucket/key", headers, receive)

    assert status == 403
    # Otherwise the rest of the body would be mistaken for the next request.
    assert response_headers[b"connection"] == b"close"


@pytest.mark.parametrize("service", ["iam", "lambda"])
def test_requests_for_other_services_are_refused(storage: Storage, service: str) -> None:
    status, body = call_signed(storage, "GET", "/", service=service)

    assert status == 501
    assert "<Code>NotImplemented</Code>" in body


def test_key_that_climbs_above_its_start_is_refused(storage: Storage) -> None:
    status, body = call_signed(storage, "PUT", "/bucket/videos/../../video1.wmv", b"body")

    assert status == 400
    assert "<Code>InvalidURI</Code>" in body
    assert stored_keys(storage) == []


@pytest.mark.parametrize(
    "document",
    [
        pytest.param("<Object><Key>a</Key><Key>b</Key></Object>", id="two-keys-in-one-object"),
        pytest.param("<Object><Key>a<Other/></Key></Object>", id="element-in-key"),
        pytest.param("<Object>text<Key>a</Key></Object>", id="text-beside-key"),
        pytest.param("<Object><Key>a</Key></Object><Quiet>maybe</Quiet>", id="not-a-boolean"),
        pytest.param(
            "<Object><Key>a</Key></Object><Quiet>true</Quiet><Quiet>false</Quiet>", id="two-quiets"
        ),
    ],
)
def test_malformed_bulk_delete_deletes_nothing(storage: Storage, document: str) -> None:
    put(storage, "a", "b")

    status, body = call_signed(
        storage, "POST", "/bucket?delete", f"<Delete>{document}</Delete>".encode()
    )

    assert status == 400
    assert "<Code>MalformedXML</Code>" in body
    assert stored_keys(storage) == ["a", "b"]


@pytest.mark.parametrize(
    "configuration",
    [
        pytest.param("eu-west-1", id="text-only"),
        pytest.param(
            "<LocationConstraint>home-1<Other/></LocationConstraint>", id="element-in-location"
        ),
        pytest.param("<LocationConstraint>home-1</LocationConstraint>" * 2, id="two-locations"),
    ],
)
def test_malformed_bucket_configuration_creates_nothing(
    storage: Storage, configuration: str
) -> None:
    document = f"<CreateBucketConfiguration>{configuration}</CreateBucketConfiguration>"

    status, body = call_signed(storage, "PUT", "/new-bucket", document.encode())

    assert status == 400
    assert "<Code>MalformedXML</Code>" in body
    assert [bucket.name for bucket in storage.list_buckets()] == ["bucket"]


@pytest.mark.parametrize("quiet", ["true", "false"])
def test_bulk_delete_asks_about_each_object(storage: Storage, quiet: str) -> None:
    class OnlyPublicObjects(Identity):
        def is_allowed(self, caller: AccessKey, action: str, resource: str) -> bool:
            return action == "s3:DeleteObject" and resource.startswith("arn:aws:s3:::bucket/public")

    put(storage, "private", "public")
    objects = "".join(f"<Object><Key>{key}</Key></Object>" for key in ("private", "public"))

    status, body = call_signed(
        storage,
        "POST",
        "/bucket?delete",
        f"<Delete>{objects}<Quiet>{quiet}</Quiet></Delete>".encode(),
        identity=OnlyPublicObjects(ADMIN),
    )

    assert status == 200
    assert "<Error><Key>private</Key><Code>AccessDenied</Code>" in body
    assert ("<Deleted><Key>public</Key></Deleted>" in body) == (quiet == "false")
    assert stored_keys(storage) == ["private"]


# Multipart uploads


@pytest.mark.parametrize(
    ("document", "code"),
    [
        pytest.param("", "MalformedXML", id="no-parts"),
        pytest.param("<Other/>", "MalformedXML", id="unknown-element"),
        pytest.param("<Part><PartNumber>1</PartNumber></Part>", "MalformedXML", id="no-etag"),
        pytest.param("<Part><ETag>{etag}</ETag></Part>", "MalformedXML", id="no-number"),
        pytest.param(
            "<Part><PartNumber>-1</PartNumber><ETag>{etag}</ETag></Part>",
            "MalformedXML",
            id="negative-number",
        ),
        pytest.param(
            "<Part><PartNumber>" + "1" * 5000 + "</PartNumber><ETag>{etag}</ETag></Part>",
            "MalformedXML",
            id="enormous-number",
        ),
        pytest.param(
            "<Part><PartNumber>1</PartNumber><ETag>{etag}</ETag><ETag>{etag}</ETag></Part>",
            "MalformedXML",
            id="two-etags",
        ),
        pytest.param(
            "<Part><PartNumber>1</PartNumber><ETag>{etag}</ETag></Part>" * 2,
            "InvalidPartOrder",
            id="same-part-twice",
        ),
        pytest.param(
            "<Part><PartNumber>1</PartNumber><ETag>{etag}</ETag>"
            "<ChecksumSHA256>x</ChecksumSHA256></Part>",
            "NotImplemented",
            id="another-checksum",
        ),
    ],
)
def test_malformed_completion_creates_nothing(storage: Storage, document: str, code: str) -> None:
    upload_id = storage.start_upload("bucket", "key", ObjectProperties("text/plain")).id
    with storage.create_part("bucket", "key", upload_id, 1) as upload:
        upload.commit()
    document = document.replace("{etag}", upload.digests().md5)

    _, body = call_signed(
        storage,
        "POST",
        f"/bucket/key?uploadId={upload_id}",
        f"<CompleteMultipartUpload>{document}</CompleteMultipartUpload>".encode(),
    )

    assert f"<Code>{code}</Code>" in body
    assert stored_keys(storage) == []
    assert len(storage.list_parts("bucket", "key", upload_id, limit=10).parts) == 1


@pytest.mark.parametrize(
    ("method", "path", "action", "resource"),
    [
        ("POST", "/bucket/key?uploads", "s3:PutObject", "bucket/key"),
        ("PUT", "/bucket/key?uploadId=x&partNumber=1", "s3:PutObject", "bucket/key"),
        ("POST", "/bucket/key?uploadId=x", "s3:PutObject", "bucket/key"),
        ("GET", "/bucket/key?uploadId=x", "s3:ListMultipartUploadParts", "bucket/key"),
        ("DELETE", "/bucket/key?uploadId=x", "s3:AbortMultipartUpload", "bucket/key"),
        ("GET", "/bucket?uploads", "s3:ListBucketMultipartUploads", "bucket"),
    ],
)
def test_multipart_operations_ask_for_permission(
    storage: Storage, method: str, path: str, action: str, resource: str
) -> None:
    """https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html#mpuAndPermissions"""
    asked = []

    class RefuseEverything(Identity):
        def is_allowed(self, caller: AccessKey, action: str, resource: str) -> bool:
            asked.append((action, resource))
            return False

    status, _ = call_signed(storage, method, path, identity=RefuseEverything(ADMIN))

    assert status == 403
    assert asked == [(action, f"arn:aws:s3:::{resource}")]


@pytest.mark.parametrize(
    ("condition", "status"),
    [
        ('"{etag}"', 200),
        ("{etag}", 200),
        ('"other", "{etag}"', 200),
        ("*", 200),
        ('"other"', 412),
        # Only a strong ETag can match.
        ('W/"{etag}"', 412),
        ("", 412),
    ],
)
def test_if_match(storage: Storage, condition: str, status: int) -> None:
    put(storage, "key")
    condition = condition.replace("{etag}", storage.get_object_info("bucket", "key").etag)

    got, _ = call_signed(storage, "GET", "/bucket/key", headers={"If-Match": condition})

    assert got == status


def test_key_that_xml_cannot_hold_is_left_out_of_the_response(storage: Storage) -> None:
    """Otherwise the client could not read the upload's ID."""
    status, body = call_signed(storage, "POST", "/bucket/%01?uploads")

    assert status == 200
    [upload] = storage.list_uploads("bucket", limit=10).uploads
    assert upload.key == "\x01"
    root = parse(body.encode(), "InitiateMultipartUploadResult")
    assert [(child.name, child.text) for child in root] == [
        ("Bucket", "bucket"),
        ("UploadId", upload.id),
    ]


def test_chunked_part_is_refused_and_not_stored(storage: Storage) -> None:
    upload_id = storage.start_upload("bucket", "key", ObjectProperties("text/plain")).id

    # Without a special x-amz-content-sha256, only this header says that the body is not plain data.
    status, body = call_signed(
        storage,
        "PUT",
        f"/bucket/key?partNumber=1&uploadId={upload_id}",
        b"4\r\nbody\r\n0\r\n\r\n",
        headers={"Content-Encoding": "aws-chunked"},
    )

    assert status == 501
    assert "<Code>NotImplemented</Code>" in body
    assert storage.list_parts("bucket", "key", upload_id, limit=1).parts == []


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/bucket/key", "/bucket/key"),
        ("/bucket/a/b%20%26%C3%A9", "/bucket/a/b%20%26%C3%A9"),
        # XML can't hold this character, but it can hold the encoded one.
        ("/bucket/%01", "/bucket/%01"),
    ],
)
def test_completion_returns_the_location(storage: Storage, path: str, location: str) -> None:
    key = unquote(path.removeprefix("/bucket/"))
    upload_id = storage.start_upload("bucket", key, ObjectProperties("text/plain")).id
    with storage.create_part("bucket", key, upload_id, 1) as part:
        part.commit()
        etag = part.digests().md5
    document = (
        "<CompleteMultipartUpload><Part>"
        f"<PartNumber>1</PartNumber><ETag>{etag}</ETag>"
        "</Part></CompleteMultipartUpload>"
    )

    status, body = call_signed(storage, "POST", f"{path}?uploadId={upload_id}", document.encode())

    assert status == 200
    [found] = [
        element.value
        for element in parse(body.encode(), "CompleteMultipartUploadResult")
        if element.name == "Location"
    ]
    assert found == location
