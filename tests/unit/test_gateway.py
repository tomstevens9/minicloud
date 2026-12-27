"""The ASGI application on its own, for requests that boto3 never sends."""

import asyncio
import base64
import hashlib
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote

import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from starlette.types import Message

from minicloud.databases import Databases
from minicloud.events import Events
from minicloud.functions import Functions
from minicloud.gateway import Gateway
from minicloud.gateway.xml import parse
from minicloud.identity import AccessKey, Identity
from minicloud.parameters import Parameters
from minicloud.registry import Registry
from minicloud.services import Outside, Services
from minicloud.storage import ObjectInfo, ObjectProperties, Storage

ADMIN = AccessKey("admin", "secret")
REGION = "home-1"
# Not a valid signature, but enough to say which service it is for.
IAM_AUTHORIZATION = {
    "Authorization": f"AWS4-HMAC-SHA256 Credential=admin/20260101/{REGION}/iam/aws4_request, "
    f"SignedHeaders=host, Signature={'0' * 64}"
}


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    storage = Storage(tmp_path)
    storage.create_bucket("bucket")
    yield storage
    storage.close()


@pytest.fixture
def identity(tmp_path: Path) -> Iterator[Identity]:
    identity = Identity(ADMIN, tmp_path / "identity")
    yield identity
    identity.close()


def _services(directory: Path, identity: Identity, parameters: Parameters) -> Services:
    """They aren't started, so no container is."""
    outside = Outside(
        api_port=9000,
        api_socket=directory / "api",
        databases=directory / "sockets",
        registry="127.0.0.1:9000",
        registry_login=lambda: "",
    )
    return Services(
        directory / "services", directory / "run", REGION, identity, parameters, outside, 1024
    )


@contextmanager
def make_gateway(identity: Identity, storage: Storage) -> Iterator[Gateway]:
    """A gateway with no functions or databases."""
    with TemporaryDirectory() as directory:
        databases = Databases(Path(directory, "databases"), Path(directory, "sockets"), REGION)
        functions = Functions(
            Path(directory), identity, REGION, Path(directory, "api"), databases.sockets
        )
        events = Events(Path(directory, "events"), identity, storage, functions, REGION)
        parameters = Parameters(Path(directory, "parameters"), REGION)
        registry = Registry(Path(directory, "registry"), REGION, "127.0.0.1:9000")
        services = _services(Path(directory), identity, parameters)
        try:
            yield Gateway(
                identity,
                storage,
                functions,
                events.schedules,
                databases,
                parameters,
                registry,
                services,
                REGION,
            )
        finally:
            events.close()
            functions.close()
            databases.close()
            parameters.close()
            registry.close()
            services.close()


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

    def send(identity: Identity) -> tuple[int, str]:
        with make_gateway(identity, storage) as gateway:
            status, _, text = call(gateway, method, path, dict(request.headers.items()), receive)
        return status, text

    if identity is not None:
        return send(identity)
    with TemporaryDirectory() as directory:
        admin_only = Identity(ADMIN, Path(directory))
        try:
            return send(admin_only)
        finally:
            admin_only.close()


def _md5(body: bytes) -> str:
    return base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode()


@pytest.mark.parametrize("authorization", [{}, IAM_AUTHORIZATION], ids=["S3", "IAM"])
def test_refusal_does_not_wait_for_an_endless_body(
    storage: Storage, identity: Identity, authorization: dict[str, str]
) -> None:
    received = 0

    async def receive() -> Message:
        nonlocal received
        received += 1
        assert received < 5000, "the server is still reading"
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    headers = {"Host": "localhost", "Transfer-Encoding": "chunked", **authorization}
    with make_gateway(identity, storage) as gateway:
        status, response_headers, _ = call(gateway, "PUT", "/bucket/key", headers, receive)

    assert status == (400 if authorization else 403)
    # Otherwise the rest of the body would be mistaken for the next request.
    assert response_headers[b"connection"] == b"close"


def call_rds(storage: Storage, form: str, method: str = "POST") -> tuple[int, str]:
    status, body = call_signed(storage, method, "/", form.encode(), service="rds")
    code = body.partition("<Code>")[2].partition("</Code>")[0]
    return status, code


@pytest.mark.parametrize(
    ("form", "status", "code"),
    [
        ("Version=2014-10-31", 400, "MissingAction"),
        ("Action=DescribeDBInstances", 501, "NotImplemented"),
        ("Action=DescribeDBInstances&Version=2012-01-15", 501, "NotImplemented"),
        ("Action=CreateDBSnapshot&Version=2014-10-31", 501, "NotImplemented"),
        ("Action=DescribeDBInstances&Version=2014-10-31&Marker=x", 400, "InvalidParameterValue"),
        (
            "Action=DescribeDBInstances&Version=2014-10-31&MaxRecords=-1",
            400,
            "InvalidParameterValue",
        ),
        ("Action=DescribeDBInstances&Action=x", 400, "ValidationError"),
        ("Action=RebootDBInstance&Version=2014-10-31", 400, "MissingParameter"),
        (
            "Action=DeleteDBInstance&Version=2014-10-31&DBInstanceIdentifier=a&SkipFinalSnapshot=1",
            400,
            "InvalidParameterValue",
        ),
        (
            "Action=DeleteDBInstance&Version=2014-10-31&DBInstanceIdentifier=a&SkipFinalSnapshot=true",
            404,
            "DBInstanceNotFound",
        ),
    ],
)
def test_rds_errors(storage: Storage, form: str, status: int, code: str) -> None:
    assert call_rds(storage, form) == (status, code)


def test_rds_needs_a_post(storage: Storage) -> None:
    assert call_rds(storage, "", "GET") == (501, "NotImplemented")


def test_requests_for_other_services_are_refused(storage: Storage) -> None:
    status, body = call_signed(storage, "GET", "/", service="sqs")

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
def test_bulk_delete_asks_about_each_object(storage: Storage, tmp_path: Path, quiet: str) -> None:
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
        identity=OnlyPublicObjects(ADMIN, tmp_path / "identity"),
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
    storage: Storage, tmp_path: Path, method: str, path: str, action: str, resource: str
) -> None:
    """https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html#mpuAndPermissions"""
    asked = []

    class RefuseEverything(Identity):
        def is_allowed(self, caller: AccessKey, action: str, resource: str) -> bool:
            asked.append((action, resource))
            return False

    status, _ = call_signed(
        storage, method, path, identity=RefuseEverything(ADMIN, tmp_path / "identity")
    )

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


# IAM


@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    [
        ("POST", "/", b"", 400, "MissingAction"),
        ("POST", "/", b"Version=2010-05-08", 400, "MissingAction"),
        ("POST", "/", b"Action", 400, "ValidationError"),
        ("POST", "/", b"Action=ListUsers&Version=2010-05-08&Marker=%FF", 400, "ValidationError"),
        ("POST", "/", b"Action=ListUsers&Action=DeleteUser", 400, "ValidationError"),
        ("POST", "/", b"&".join([b"a=b"] * 1000), 400, "ValidationError"),
        ("POST", "/", b"Action=ListUsers", 501, "NotImplemented"),
        ("POST", "/", b"Action=CreateUser&Version=2010-05-08", 400, "ValidationError"),
        (
            "POST",
            "/",
            b"Action=PutUserPolicy&Version=2010-05-08&UserName=u&PolicyName=p",
            400,
            "ValidationError",
        ),
        ("POST", "/", b"Action=ListUsers&Version=2010-05-08&MaxItems=0", 400, "ValidationError"),
        ("POST", "/", b"Action=ListUsers&Version=2010-05-08&MaxItems=1001", 400, "ValidationError"),
        ("POST", "/", b"Action=ListUsers&Version=2010-05-08&MaxItems=x", 400, "ValidationError"),
        # A name that XML can't hold must not make the response unreadable.
        ("POST", "/", b"Action=ListUsers&Version=2010-05-08&%01=x", 501, "NotImplemented"),
        ("GET", "/?Action=ListUsers&Version=2010-05-08", b"", 501, "NotImplemented"),
        ("POST", "/bucket", b"Action=ListUsers&Version=2010-05-08", 501, "NotImplemented"),
    ],
)
def test_malformed_iam_request_is_refused(
    storage: Storage, method: str, path: str, body: bytes, status: int, code: str
) -> None:
    got, document = call_signed(storage, method, path, body, service="iam")

    assert (got, code in document) == (status, True)
    [error, _request_id] = parse(document.encode(), "ErrorResponse")
    assert [child.value for child in error if child.name == "Code"] == [code]


def test_oversized_iam_request_is_refused(storage: Storage) -> None:
    status, body = call_signed(storage, "POST", "/", b"x" * (1024 * 1024 + 1), service="iam")

    assert status == 400
    assert "<Code>ValidationError</Code>" in body


def test_internal_error_is_reported_as_iam_does(storage: Storage, identity: Identity) -> None:
    identity.close()

    status, body = call_signed(
        storage,
        "POST",
        "/",
        b"Action=ListUsers&Version=2010-05-08",
        service="iam",
        identity=identity,
    )

    assert status == 500
    assert "<Code>ServiceFailure</Code>" in body
    assert "sqlite" not in body


@pytest.mark.parametrize("authorization", ["AWS admin:signature", "AWS4-HMAC-SHA256 nonsense"])
def test_iam_request_with_malformed_authorization_is_refused(
    storage: Storage, identity: Identity, authorization: str
) -> None:
    """Without a credential scope, only the shape of the request says that it is for IAM."""

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    with make_gateway(identity, storage) as gateway:
        status, _, body = call(gateway, "POST", "/", {"Authorization": authorization}, receive)

    assert status == 400
    [error, _request_id] = parse(body.encode(), "ErrorResponse")
    assert ("Code", "IncompleteSignature") in [(child.name, child.text) for child in error]


# Notifications


@pytest.mark.parametrize(
    ("configuration", "expected"),
    [
        ("<Event>s3:ObjectCreated:*</Event>", "MalformedXML"),
        ("<CloudFunction>x</CloudFunction>", "MalformedXML"),
        ("<Id>a</Id><Id>b</Id>", "MalformedXML"),
        ("<Surprise/>", "NotImplemented"),
        ("<Filter><Surprise/></Filter>", "NotImplemented"),
        ("<Filter><S3Key><FilterRule/></S3Key></Filter>", "MalformedXML"),
        (
            # Everything else is there, so that only the second name is wrong.
            "<CloudFunction>arn:aws:lambda:home-1:000000000000:function:x</CloudFunction>"
            "<Event>s3:ObjectCreated:*</Event>"
            "<Filter><S3Key><FilterRule><Name>suffix</Name><Name>prefix</Name><Value>a</Value>"
            "</FilterRule></S3Key></Filter>",
            "MalformedXML",
        ),
        (
            "<Filter><S3Key><FilterRule><Name>infix</Name><Value>a</Value></FilterRule></S3Key>"
            "</Filter>",
            "InvalidArgument",
        ),
        (
            "<CloudFunction>arn:aws:sns:home-1:000000000000:x</CloudFunction>"
            "<Event>s3:ObjectCreated:*</Event>",
            "InvalidArgument",
        ),
    ],
)
def test_malformed_notifications_are_refused(
    storage: Storage, configuration: str, expected: str
) -> None:
    element = "CloudFunctionConfiguration"
    body = f"<NotificationConfiguration><{element}>{configuration}</{element}>"
    status, text = call_signed(
        storage, "PUT", "/bucket?notification", f"{body}</NotificationConfiguration>".encode()
    )
    assert status in (400, 501)
    assert f"<Code>{expected}</Code>" in text


def test_notification_parameter_is_never_ignored(storage: Storage) -> None:
    """DELETE would otherwise delete the bucket."""
    for method, path in (("DELETE", "/bucket"), ("PUT", "/bucket/key"), ("POST", "/bucket")):
        status, _ = call_signed(storage, method, f"{path}?notification")
        assert status == 501
    assert stored_keys(storage) == []
