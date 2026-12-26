"""Multipart uploads: an object is sent in parts, which are joined at the end.

https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html
"""

from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.gateway.call import Call, xml_response
from minicloud.gateway.errors import S3Error
from minicloud.gateway.objects import object_properties, receive_upload
from minicloud.gateway.times import iso8601
from minicloud.gateway.xml import Content, Element, can_hold, parse
from minicloud.storage import CompletedPart

_MAX_PARTS = 10_000
# A page of ListParts or ListMultipartUploads.
_MAX_PAGE = 1000

# The root, and each part with its number, ETag and checksum.
_MAX_ELEMENTS = 1 + 4 * _MAX_PARTS

type _Fields = list[tuple[str, Content]]


async def create_multipart_upload(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateMultipartUpload.html"""
    algorithm = call.header("x-amz-checksum-algorithm")
    checksum_type = call.header("x-amz-checksum-type")
    if algorithm not in (None, "CRC32"):
        raise S3Error("NotImplemented", "The only checksum algorithm implemented is CRC32.")
    if checksum_type is not None and algorithm is None:
        raise S3Error("InvalidRequest", "A checksum type needs a checksum algorithm.")
    if checksum_type not in (None, "COMPOSITE"):
        raise S3Error("NotImplemented", "The only checksum type implemented is COMPOSITE.")

    properties = object_properties(call, keep_crc32=algorithm is not None)
    upload = await run_in_threadpool(call.storage.start_upload, call.bucket, call.key, properties)
    response = xml_response(
        "InitiateMultipartUploadResult", [*_target(call), ("UploadId", upload.id)]
    )
    if upload.keep_crc32:
        response.headers["x-amz-checksum-algorithm"] = "CRC32"
        response.headers["x-amz-checksum-type"] = "COMPOSITE"
    return response


async def upload_part(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_UploadPart.html"""
    number = call.whole_number("partNumber")
    if number is None or not 1 <= number <= _MAX_PARTS:
        raise S3Error("InvalidArgument", f"partNumber must be from 1 to {_MAX_PARTS}.")
    digests = await receive_upload(
        call,
        lambda size: call.storage.create_part(
            call.bucket, call.key, call.query["uploadId"], number, size
        ),
    )
    headers = {"ETag": f'"{digests.md5}"'}
    if call.header("x-amz-checksum-crc32") is not None:
        headers["x-amz-checksum-crc32"] = digests.crc32
    return Response(headers=headers)


async def list_parts(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListParts.html"""
    marker = call.whole_number("part-number-marker") or 0
    limit = call.page_size("max-parts", _MAX_PAGE)
    listing = await run_in_threadpool(
        call.storage.list_parts,
        call.bucket,
        call.key,
        call.query["uploadId"],
        after=min(marker, _MAX_PARTS),
        limit=limit,
    )
    content: _Fields = [
        *_target(call),
        ("UploadId", listing.upload.id),
        ("StorageClass", "STANDARD"),
        ("PartNumberMarker", marker),
        ("MaxParts", limit),
        ("IsTruncated", listing.truncated),
    ]
    if listing.truncated:
        content.append(("NextPartNumberMarker", listing.parts[-1].number))
    if listing.upload.keep_crc32:
        content += [("ChecksumAlgorithm", "CRC32"), ("ChecksumType", "COMPOSITE")]
    for part in listing.parts:
        fields: _Fields = [
            ("PartNumber", part.number),
            ("LastModified", iso8601(part.modified_at)),
            ("ETag", f'"{part.md5}"'),
            ("Size", part.size),
        ]
        if listing.upload.keep_crc32:
            fields.append(("ChecksumCRC32", part.crc32))
        content.append(("Part", fields))
    return xml_response("ListPartsResult", content)


async def complete_multipart_upload(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_CompleteMultipartUpload.html"""
    parts = _parse_parts(await call.read_document())
    info = await run_in_threadpool(
        call.storage.complete_upload,
        call.bucket,
        call.key,
        call.query["uploadId"],
        parts,
        await call.origin(),
    )
    # Encoded as in a URL, so XML can hold it whatever the key is.
    location = f"/{call.bucket}/{quote(call.key)}"
    content = [("Location", location), *_target(call), ("ETag", f'"{info.etag}"')]
    if info.crc32 is not None:
        content += [("ChecksumCRC32", info.crc32), ("ChecksumType", "COMPOSITE")]
    return xml_response("CompleteMultipartUploadResult", content)


async def abort_multipart_upload(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_AbortMultipartUpload.html"""
    await run_in_threadpool(
        call.storage.abort_upload, call.bucket, call.key, call.query["uploadId"]
    )
    return Response(status_code=204)


async def list_multipart_uploads(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListMultipartUploads.html"""
    encode = call.key_encoder()
    prefix = call.query.get("prefix", "")
    key_marker = call.query.get("key-marker", "")
    # Without a key marker, AWS ignores this.
    id_marker = call.query.get("upload-id-marker") if key_marker else None
    limit = call.page_size("max-uploads", _MAX_PAGE)
    if limit == 0:
        raise S3Error("InvalidArgument", "max-uploads must be at least 1.")
    listing = await run_in_threadpool(
        call.storage.list_uploads,
        call.bucket,
        prefix=prefix,
        after=(key_marker, id_marker or None),
        limit=limit,
    )
    content: _Fields = [
        ("Bucket", call.bucket),
        ("KeyMarker", encode(key_marker)),
        ("UploadIdMarker", id_marker or ""),
        ("Prefix", encode(prefix)),
        ("MaxUploads", limit),
        ("IsTruncated", listing.truncated),
    ]
    if listing.truncated:
        last = listing.uploads[-1]
        content += [("NextKeyMarker", encode(last.key)), ("NextUploadIdMarker", last.id)]
    if "encoding-type" in call.query:
        content.append(("EncodingType", "url"))
    for upload in listing.uploads:
        fields: _Fields = [
            ("Key", encode(upload.key)),
            ("UploadId", upload.id),
            ("StorageClass", "STANDARD"),
            ("Initiated", iso8601(upload.started_at)),
        ]
        if upload.keep_crc32:
            fields += [("ChecksumAlgorithm", "CRC32"), ("ChecksumType", "COMPOSITE")]
        content.append(("Upload", fields))
    return xml_response("ListMultipartUploadsResult", content)


def _target(call: Call) -> _Fields:
    """The bucket and key that a response repeats.

    Some characters that a key may have are impossible in XML. Such a key is left out, because
    otherwise the client could not read the rest of the response, such as the upload's ID.
    """
    fields: _Fields = [("Bucket", call.bucket)]
    if can_hold(call.key):
        fields.append(("Key", call.key))
    return fields


def _parse_parts(document: bytes) -> list[CompletedPart]:
    parts = []
    for element in parse(document, "CompleteMultipartUpload", _MAX_ELEMENTS):
        if element.name != "Part":
            raise S3Error("MalformedXML")
        parts.append(_parse_part(element))
    if not 1 <= len(parts) <= _MAX_PARTS:
        raise S3Error("MalformedXML")
    return parts


def _parse_part(element: Element) -> CompletedPart:
    fields: dict[str, str] = {}
    for child in element:
        if child.name in fields:
            raise S3Error("MalformedXML")
        if child.name not in ("PartNumber", "ETag", "ChecksumCRC32"):
            raise S3Error("NotImplemented", f"{child.name} is not implemented.")
        fields[child.name] = child.value
    number = fields.get("PartNumber", "").strip()
    # The length limit avoids converting absurdly long numbers.
    if "ETag" not in fields or not (number.isascii() and number.isdecimal() and len(number) <= 10):
        raise S3Error("MalformedXML")
    return CompletedPart(int(number), fields["ETag"].strip('"'), fields.get("ChecksumCRC32"))
