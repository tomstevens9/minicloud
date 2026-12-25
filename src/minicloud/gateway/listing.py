"""ListObjectsV2 and the older ListObjects, which differ mainly in how they continue."""

import base64
import binascii
from collections.abc import Callable
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.gateway.call import Call, xml_response
from minicloud.gateway.errors import S3Error
from minicloud.gateway.times import iso8601
from minicloud.gateway.xml import Content
from minicloud.storage import Listing, ObjectInfo

_MAX_KEYS = 1000

type _Fields = list[tuple[str, Content]]


async def list_objects_v2(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html"""
    if call.query["list-type"] != "2":
        raise S3Error("InvalidArgument", "The list type must be 2.")
    start_after = call.query.get("start-after")
    token = call.query.get("continuation-token")
    after = start_after or "" if token is None else _decode_token(token)
    encode = _key_encoder(call)
    listing = await _list(call, after)

    fields: _Fields = [("KeyCount", len(listing.entries))]
    if start_after is not None:
        fields.append(("StartAfter", encode(start_after)))
    if token is not None:
        fields.append(("ContinuationToken", token))
    if listing.truncated:
        fields.append(("NextContinuationToken", _encode_token(_name(listing.entries[-1]))))
    return _response(call, listing, fields)


async def list_objects(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjects.html"""
    marker = call.query.get("marker")
    encode = _key_encoder(call)
    listing = await _list(call, marker or "")

    fields: _Fields = []
    if marker is not None:
        fields.append(("Marker", encode(marker)))
    # Without a delimiter, callers are expected to continue from the last key.
    if listing.truncated and call.query.get("delimiter"):
        fields.append(("NextMarker", encode(_name(listing.entries[-1]))))
    return _response(call, listing, fields)


async def _list(call: Call, after: str) -> Listing:
    return await run_in_threadpool(
        call.storage.list_objects,
        call.bucket,
        prefix=call.query.get("prefix", ""),
        delimiter=call.query.get("delimiter", ""),
        after=after,
        limit=_max_keys(call),
    )


def _response(call: Call, listing: Listing, fields: _Fields) -> Response:
    encode = _key_encoder(call)
    content: _Fields = [
        ("Name", call.bucket),
        ("Prefix", encode(call.query.get("prefix", ""))),
        ("MaxKeys", _max_keys(call)),
        ("IsTruncated", listing.truncated),
        *fields,
    ]
    if call.query.get("delimiter"):
        content.append(("Delimiter", encode(call.query["delimiter"])))
    if "encoding-type" in call.query:
        content.append(("EncodingType", "url"))
    for entry in listing.entries:
        if isinstance(entry, str):
            content.append(("CommonPrefixes", [("Prefix", encode(entry))]))
        else:
            content.append(
                (
                    "Contents",
                    [
                        ("Key", encode(entry.key)),
                        ("LastModified", iso8601(entry.modified_at)),
                        ("ETag", f'"{entry.md5}"'),
                        ("Size", entry.size),
                        ("StorageClass", "STANDARD"),
                    ],
                )
            )
    return xml_response("ListBucketResult", content)


def _max_keys(call: Call) -> int:
    value = call.query.get("max-keys", str(_MAX_KEYS))
    # The length limit avoids converting absurdly long numbers.
    if not (value.isascii() and value.isdecimal() and len(value) <= 10):
        raise S3Error("InvalidArgument", "max-keys must be a whole number, and not negative.")
    return min(int(value), _MAX_KEYS)


def _key_encoder(call: Call) -> Callable[[str], str]:
    """Keys can hold characters that XML can't, so clients may ask for them to be URL-encoded."""
    match call.query.get("encoding-type"):
        case None:
            return str
        case "url":
            return quote
        case _:
            raise S3Error("InvalidArgument", "The encoding type must be 'url'.")


def _name(entry: ObjectInfo | str) -> str:
    return entry if isinstance(entry, str) else entry.key


def _encode_token(name: str) -> str:
    return base64.urlsafe_b64encode(name.encode()).decode()


def _decode_token(token: str) -> str:
    try:
        return base64.b64decode(token, altchars=b"-_", validate=True).decode()
    except (binascii.Error, ValueError):
        raise S3Error("InvalidArgument", "The continuation token is not valid.") from None
