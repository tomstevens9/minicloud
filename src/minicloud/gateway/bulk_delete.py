"""DeleteObjects. https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html"""

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.gateway.call import Call, xml_response
from minicloud.gateway.errors import S3Error
from minicloud.gateway.xml import Element, parse

_MAX_KEYS = 1000


async def delete_objects(call: Call) -> Response:
    if call.header("content-md5") is None and call.header("x-amz-checksum-crc32") is None:
        raise S3Error("InvalidRequest", "A Content-MD5 or x-amz-checksum-crc32 header is required.")
    keys, quiet = _parse(await call.read_document())
    await run_in_threadpool(call.storage.delete_objects, call.bucket, keys)
    return xml_response(
        "DeleteResult", [] if quiet else [("Deleted", [("Key", key)]) for key in keys]
    )


def _parse(document: bytes) -> tuple[list[str], bool]:
    keys = []
    quiet = False
    for element in parse(document, "Delete"):
        match element.name:
            case "Object":
                keys.append(_parse_key(element))
            case "Quiet":
                quiet = element.text == "true"
            case _:
                raise S3Error("MalformedXML")
    if not 1 <= len(keys) <= _MAX_KEYS:
        raise S3Error("MalformedXML")
    return keys, quiet


def _parse_key(element: Element) -> str:
    key = ""
    for child in element:
        if child.name != "Key":
            # Ignoring a VersionId, or a condition such as ETag, could delete the wrong thing.
            raise S3Error("NotImplemented", f"{child.name} is not implemented.")
        key = child.text
    if not key:
        raise S3Error("MalformedXML")
    return key
