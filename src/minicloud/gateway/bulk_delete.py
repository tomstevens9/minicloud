"""DeleteObjects. https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html"""

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.gateway.call import Call, arn, xml_response
from minicloud.gateway.errors import S3Error
from minicloud.gateway.xml import Content, Element, parse

_MAX_KEYS = 1000
# https://www.w3.org/TR/xmlschema-2/#boolean
_BOOLEANS = {"true": True, "1": True, "false": False, "0": False}


async def delete_objects(call: Call) -> Response:
    if call.header("content-md5") is None and call.header("x-amz-checksum-crc32") is None:
        raise S3Error("InvalidRequest", "A Content-MD5 or x-amz-checksum-crc32 header is required.")
    keys, quiet = _parse(await call.read_document())
    allowed, refused = await run_in_threadpool(_ask_about_each, call, keys)
    await run_in_threadpool(call.storage.delete_objects, call.bucket, allowed)

    result: list[tuple[str, Content]] = []
    if not quiet:
        result += [("Deleted", [("Key", key)]) for key in allowed]
    denied = S3Error("AccessDenied")
    result += [
        ("Error", [("Key", key), ("Code", denied.code), ("Message", denied.message)])
        for key in refused
    ]
    return xml_response("DeleteResult", result)


def _ask_about_each(call: Call, keys: list[str]) -> tuple[list[str], list[str]]:
    """Split the keys into those that the caller may delete, and the rest."""
    allowed: list[str] = []
    refused: list[str] = []
    for key in keys:
        may_delete = call.is_allowed("s3:DeleteObject", arn(call.bucket, key))
        (allowed if may_delete else refused).append(key)
    return allowed, refused


def _parse(document: bytes) -> tuple[list[str], bool]:
    keys = []
    quiet: bool | None = None
    for element in parse(document, "Delete"):
        match element.name:
            case "Object":
                keys.append(_parse_key(element))
            case "Quiet":
                if quiet is not None or element.value not in _BOOLEANS:
                    raise S3Error("MalformedXML")
                quiet = _BOOLEANS[element.value]
            case _:
                raise S3Error("MalformedXML")
    if not 1 <= len(keys) <= _MAX_KEYS:
        raise S3Error("MalformedXML")
    return keys, bool(quiet)


def _parse_key(element: Element) -> str:
    keys = []
    for child in element:
        if child.name != "Key":
            # Ignoring a VersionId, or a condition such as ETag, could delete the wrong thing.
            raise S3Error("NotImplemented", f"{child.name} is not implemented.")
        keys.append(child.value)
    if len(keys) != 1 or not keys[0]:
        raise S3Error("MalformedXML")
    return keys[0]
