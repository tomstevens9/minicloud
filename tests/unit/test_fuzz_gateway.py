"""Properties of whole requests: whatever arrives, the answer is a success or a documented error."""

import base64
import hashlib
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlencode

import pytest
from fuzzing import Client, given, json_values, make_client, texts
from hypothesis import assume
from hypothesis import strategies as st

from minicloud.gateway import ecr, ssm
from minicloud.gateway.target_api import TargetService

keys = st.text(min_size=1, max_size=20).filter(lambda key: ".." not in key.split("/"))


@pytest.fixture(scope="module")
def client() -> Iterator[Client]:
    with make_client() as client:
        yield client


# S3


def stored_keys(client: Client) -> set[str]:
    return {
        entry.key
        for entry in client.storage.list_objects("bucket", limit=1000).entries
        if not isinstance(entry, str)
    }


def remove_leftovers(client: Client) -> None:
    """Of an example that failed. Otherwise the next ones would fail too, whatever they try."""
    client.storage.delete_objects("bucket", stored_keys(client))


@given(keys, st.binary(max_size=100), st.integers(0, 120), st.integers(0, 120))
def test_object_survives_a_round_trip(
    client: Client, key: str, body: bytes, first: int, last: int
) -> None:
    remove_leftovers(client)
    path = f"/bucket/{quote(key)}"
    assert client.send("PUT", path, body=body).status == 200
    assert stored_keys(client) == {key}
    answer = client.send("GET", path)
    assert (answer.status, answer.body) == (200, body)

    ranged = client.send("GET", path, headers={"Range": f"bytes={first}-{last}"})
    if last < first:
        assert (ranged.status, ranged.body) == (200, body)
    elif first >= len(body):
        assert ranged.status == 416
    else:
        assert (ranged.status, ranged.body) == (206, body[first : last + 1])

    listing = client.send("GET", "/bucket", "encoding-type=url&list-type=2")
    assert texts(listing.xml("ListBucketResult"), "Key") == [quote(key)]
    assert client.send("DELETE", path).status == 204
    assert not stored_keys(client)


@given(
    st.sampled_from(["STREAMING-AWS4-HMAC-SHA256-PAYLOAD", "STREAMING-UNSIGNED-PAYLOAD-TRAILER"])
    | st.none(),
    st.sampled_from(["aws-chunked", "AWS-Chunked", "gzip,aws-chunked", "aws-chunked, gzip"]),
    st.binary(max_size=50),
)
def test_chunked_body_is_never_stored(
    client: Client, sha256: str | None, encoding: str, body: bytes
) -> None:
    """Its chunk headers would end up in the object."""
    remove_leftovers(client)
    headers = {"Content-Encoding": encoding}
    if sha256:
        headers |= {"X-Amz-Content-SHA256": sha256}
    chunked = b"%x;chunk-signature=%s\r\n%s\r\n0\r\n\r\n" % (len(body), b"0" * 64, body)
    answer = client.send("PUT", "/bucket/key", body=chunked, headers=headers)
    assert 400 <= answer.status <= 501
    assert not stored_keys(client)


words = st.sampled_from(
    ["", "0", "1", "2", "-1", "99999999999", "url", "a", "/", "\u00e9", "\u0661"]
)
queries = st.dictionaries(
    st.sampled_from(
        [
            "continuation-token",
            "delimiter",
            "encoding-type",
            "key-marker",
            "list-type",
            "marker",
            "max-keys",
            "max-parts",
            "max-uploads",
            "part-number-marker",
            "partNumber",
            "prefix",
            "start-after",
            "upload-id-marker",
            "uploadId",
            "uploads",
            "delete",
            "notification",
            "versionId",
        ]
    ),
    words,
    max_size=4,
)
documents = st.lists(
    st.sampled_from(
        [
            "<Delete>",
            "</Delete>",
            "<Object>",
            "</Object>",
            "<Key>a</Key>",
            "<Quiet>1</Quiet>",
            "<CompleteMultipartUpload>",
            "</CompleteMultipartUpload>",
            "<Part>",
            "</Part>",
            "text",
            "<PartNumber>1</PartNumber>",
            "<ETag>a</ETag>",
            "<NotificationConfiguration/>",
            "<CreateBucketConfiguration/>",
            "&amp;",
            "\u00e9",
        ]
    ),
    max_size=8,
).map(lambda parts: "".join(parts).encode())


@given(
    st.sampled_from(["GET", "PUT", "POST", "DELETE", "HEAD", "PATCH"]),
    st.sampled_from(["", "bucket", "missing", "UPPER", "a", "b\u00fccher"]),
    st.none() | st.text(max_size=5),
    queries,
    documents | st.binary(max_size=20),
    st.dictionaries(
        st.sampled_from(
            [
                "Range",
                "If-Match",
                "If-None-Match",
                "Content-MD5",
                "X-Amz-Checksum-CRC32",
                "X-Amz-Checksum-SHA256",
                "X-Amz-Sdk-Checksum-Algorithm",
                "X-Amz-Meta-A",
                "X-Amz-Checksum-Algorithm",
                "X-Amz-Checksum-Type",
                "X-Amz-Acl",
                "Expires",
            ]
        ),
        st.sampled_from(["", "*", "bytes=1-", "CRC32", "COMPOSITE", "AAAA", "private", "a,b"]),
        max_size=2,
    ),
)
def test_any_s3_request_gets_an_answer(
    client: Client,
    method: str,
    bucket: str,
    key: str | None,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    path = f"/{quote(bucket)}" + ("" if key is None else f"/{quote(key)}")
    if method == "POST" and "delete" in query:
        digest = hashlib.md5(body, usedforsecurity=False).digest()
        headers = headers | {"Content-MD5": base64.b64encode(digest).decode()}
    # Otherwise it would look like a request to Docker's protocol.
    assume(bucket)
    written = "&".join(f"{name}={quote(value, safe='')}" for name, value in query.items())
    answer = client.send(method, path, written, body, headers=headers)
    answer.check()
    if answer.status >= 400:
        names = [child.name for child in answer.xml("Error")]
        assert names == ["Code", "Message", "RequestId"]


# IAM

# What a policy may have in its white space and strings.
sids = st.text("abc019", max_size=5)
spaces = st.text(" \t\r\n", max_size=3)
resource_names = st.text(st.characters(min_codepoint=32, max_codepoint=255), max_size=20).filter(
    # Variables are not supported.
    lambda name: "${" not in name
)


@given(sids, spaces, resource_names)
def test_policy_survives_a_form(client: Client, sid: str, space: str, name: str) -> None:
    if client.send("POST", body=iam("GetUser", UserName="a"), service="iam").status == 404:
        client.send("POST", body=iam("CreateUser", UserName="a"), service="iam")
    resource = f"arn:aws:s3:::{name}"
    statement = {"Sid": sid, "Effect": "Allow", "Action": "s3:*", "Resource": resource}
    document = json.dumps(
        {"Version": "2012-10-17", "Statement": [statement]},
        ensure_ascii=False,
        separators=(f",{space}", ": "),
    )
    form = iam("PutUserPolicy", UserName="a", PolicyName="p", PolicyDocument=document)
    assert client.send("POST", body=form, service="iam").status == 200
    form = iam("GetUserPolicy", UserName="a", PolicyName="p")
    answer = client.send("POST", body=form, service="iam").xml("GetUserPolicyResponse")
    assert texts(answer, "PolicyDocument") == [quote(document, safe="")]


def iam(action: str, **parameters: str) -> bytes:
    return urlencode({"Action": action, "Version": "2010-05-08", **parameters}).encode()


forms = st.dictionaries(
    st.sampled_from(["Action", "Version", "UserName", "RoleName", "PolicyName", "PolicyDocument"])
    | st.sampled_from(["Marker", "MaxItems", "AccessKeyId", "AssumeRolePolicyDocument", "Path"])
    | st.text(max_size=4),
    st.sampled_from(["2010-05-08", "CreateUser", "ListUsers", "GetRole", "PutRolePolicy", "a"])
    | st.sampled_from(["ListAccessKeys", "DeleteUser", "CreateRole", "1", "0", "/", "{}", "\u0661"])
    | st.text(max_size=5),
).map(lambda form: urlencode(form).encode())


@given(
    forms
    | st.binary(max_size=20)
    | st.lists(st.sampled_from([b"a", b"=", b"&", b"%", b"%ff", b"+", b";"])).map(b"".join)
)
def test_any_form_gets_an_answer(client: Client, body: bytes) -> None:
    answer = client.send("POST", body=body, service="iam")
    answer.check()
    if answer.status >= 400:
        assert all(texts(answer.xml("ErrorResponse"), "Code"))


# Services whose requests are JSON

likely = st.sampled_from(
    ["a", "/a/b", "app", "sha256:" + "0" * 64, "arn:aws:ssm:home-1:", "String"]
)
values = likely | json_values
entries = st.dictionaries(
    st.sampled_from(["imageDigest", "imageTag", "Key", "Option", "Values", "scanOnPush"]),
    values | st.lists(values, max_size=2),
    max_size=3,
)


@pytest.mark.parametrize("service", [ecr.SERVICE, ssm.SERVICE], ids=["ecr", "ssm"])
@given(data=st.data())
def test_any_json_gets_an_answer(
    client: Client, service: TargetService[Any], data: st.DataObject
) -> None:
    name = data.draw(st.sampled_from(sorted(service.operations)))
    known = [*sorted(service.operations[name].known), "other"]
    given_ = data.draw(
        st.dictionaries(
            st.sampled_from(known), values | entries | st.lists(values | entries, max_size=3)
        )
        | json_values
    )
    answer = client.call(service.name, f"{service.prefix}{name}", given_)
    answer.check()
    if answer.status >= 400:
        assert answer.json()["__type"] == answer.headers["x-amzn-errortype"]


schedule = st.fixed_dictionaries(
    {},
    optional={
        "ScheduleExpression": st.just("rate(1 day)") | json_values,
        "ScheduleExpressionTimezone": st.just("UTC") | json_values,
        "FlexibleTimeWindow": st.just({"Mode": "OFF"}) | json_values,
        "Target": st.just({"Arn": "arn:aws:lambda:home-1:000000000000:function:f", "RoleArn": "a"})
        | json_values,
        "State": json_values,
        "GroupName": json_values,
    },
)


@given(
    st.sampled_from(["GET", "PUT", "POST", "DELETE", "PATCH"]),
    st.sampled_from(["", "/a", "/", "/a/b", "/%ff", "/%2F", "/\u00e9"]).map(quote),
    st.dictionaries(
        st.sampled_from(["MaxResults", "NextToken", "State", "NamePrefix", "groupName"]), words
    ).map(urlencode),
    (schedule | json_values).map(lambda value: json.dumps(value).encode()) | st.binary(max_size=9),
)
def test_any_schedule_gets_an_answer(
    client: Client, method: str, path: str, query: str, body: bytes
) -> None:
    answer = client.send(method, f"/schedules{path}", query, body, service="scheduler")
    answer.check()
    if answer.status >= 400:
        assert answer.json()["message"]


@given(st.text("abc/_.-Z9", min_size=1, max_size=12), st.text(max_size=30), st.booleans())
def test_parameter_survives_a_round_trip(
    client: Client, name: str, value: str, secret: bool
) -> None:
    def call(operation: str, **given: object) -> dict[str, Any] | None:
        answer = client.call("ssm", f"AmazonSSM.{operation}", given)
        answer.check()
        found: dict[str, Any] = answer.json()
        return found if answer.status == 200 else None

    # An example that failed may have left it.
    call("DeleteParameter", Name=name)
    kind = "SecureString" if secret else "String"
    if call("PutParameter", Name=name, Value=value, Type=kind) is None:
        return
    found = call("GetParameter", Name=name, WithDecryption=True)
    assert found
    assert (found["Parameter"]["Name"], found["Parameter"]["Value"]) == (name, value)
    hidden = call("GetParameter", Name=name)
    assert hidden
    assert (hidden["Parameter"]["Value"] == value) == (not secret)
    by_arn = call("GetParameter", Name=found["Parameter"]["ARN"], WithDecryption=True)
    assert by_arn == found
    assert call("DeleteParameter", Name=name) == {}
