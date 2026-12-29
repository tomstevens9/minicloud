"""Receives a file from a form, and stores it as it arrives.

This is the format that browsers use: https://html.spec.whatwg.org/#multipart-form-data
"""

import re
from collections.abc import AsyncIterator
from contextlib import ExitStack
from dataclasses import dataclass

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.console.buckets import arn, folder_address
from minicloud.console.errors import BadRequest, TooLarge
from minicloud.console.pages import redirect
from minicloud.console.visit import Visit
from minicloud.storage import ObjectProperties, Origin, Upload

# The same limit as PutObject has.
_MAX_UPLOAD = 5 * 1024 * 1024 * 1024
# Moving work to a thread has a cost, so the file is handled in pieces of about this size.
_CHUNK = 1024 * 1024
_FIELD = "file"
_DEFAULT_TYPE = "binary/octet-stream"
_NO_FILE = "Choose a file to upload."


@dataclass(frozen=True)
class _Start:
    """What a part of the form says about itself."""

    field: str
    file_name: str
    content_type: str


@dataclass(frozen=True)
class _End:
    """Everything in a part has arrived."""


class _Form:
    """Splits a form into its parts while it arrives."""

    def __init__(self, boundary: str) -> None:
        self._found: list[_Start | _End | bytes] = []
        self._headers: dict[str, bytes] = {}
        self._name = self._value = b""
        self._parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self._headers.clear,
                "on_header_field": self._add_to_name,
                "on_header_value": self._add_to_value,
                "on_header_end": self._end_header,
                "on_headers_finished": self._start_part,
                "on_part_data": lambda data, start, end: self._found.append(data[start:end]),
                "on_part_end": lambda: self._found.append(_End()),
            },
        )

    def parse(self, data: bytes) -> list[_Start | _End | bytes]:
        """What was in the next piece of the form."""
        self._found = []
        try:
            self._parser.write(data)
        except MultipartParseError as error:
            raise BadRequest("The form is damaged.") from error
        return self._found

    def _add_to_name(self, data: bytes, start: int, end: int) -> None:
        self._name += data[start:end]

    def _add_to_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def _end_header(self) -> None:
        self._headers[self._name.decode("latin-1").lower()] = self._value
        self._name = self._value = b""

    def _start_part(self) -> None:
        disposition = self._headers.get("content-disposition", b"")
        content_type = self._headers.get("content-type", b"").decode("latin-1")
        # It is sent back in a header whenever the object is fetched.
        if not re.fullmatch(r"[\x20-\x7e]{1,255}", content_type):
            content_type = _DEFAULT_TYPE
        self._found.append(
            _Start(
                _parameter(disposition, b"name"), _parameter(disposition, b"filename"), content_type
            )
        )


def _parameter(disposition: bytes, name: bytes) -> str:
    # Browsers write names in UTF-8, and replace only these three characters.
    found = re.search(rb';\s*%s="([^"]*)"' % name, disposition)
    try:
        value = found[1].decode() if found else ""
    except UnicodeDecodeError:
        raise BadRequest("The file's name isn't valid.") from None
    return value.replace("%22", '"').replace("%0D", "\r").replace("%0A", "\n")


async def upload(visit: Visit) -> Response:
    """Store the file under its own name, in the folder that the page showed."""
    body = visit.request.stream()
    try:
        key = await _receive(visit, body)
    except Exception:
        # Browsers show the answer only once they have sent everything.
        async for _ in body:
            pass
        raise
    return redirect(folder_address(visit.names[0], key))


async def _receive(visit: Visit, body: AsyncIterator[bytes]) -> str:
    headers = visit.request.headers
    boundary = re.fullmatch(
        r'multipart/form-data;\s*boundary="?([^\s"]{1,70})"?', headers.get("content-type", "")
    )
    if boundary is None:
        raise BadRequest(_NO_FILE)
    length = headers.get("content-length", "")
    if not length.isdecimal():
        raise BadRequest("The browser didn't say how large the file is.")
    if int(length) > _MAX_UPLOAD:
        raise TooLarge("A file may have up to 5 GiB. Use boto3's upload_file for larger ones.")

    form = _Form(boundary[1])
    key = ""
    file: Upload | None = None
    waiting = bytearray()
    # Leaving this without committing discards the file.
    with ExitStack() as opened:
        async for chunk in body:
            for found in form.parse(chunk):
                match found:
                    case _Start(field, file_name, content_type):
                        if field == _FIELD and file_name:
                            key = visit.query.get("prefix", "") + file_name
                            file = opened.enter_context(
                                await run_in_threadpool(
                                    _create, visit, key, content_type, int(length)
                                )
                            )
                    case _End():
                        if file is not None:
                            await run_in_threadpool(file.write, waiting)
                            await run_in_threadpool(file.commit)
                            async for _ in body:
                                pass
                            return key
                    case data if file is not None:
                        waiting += data
                        if len(waiting) >= _CHUNK:
                            await run_in_threadpool(file.write, waiting)
                            waiting = bytearray()
                    case _:
                        # The content of a field that isn't the file.
                        pass
    raise BadRequest(_NO_FILE if file is None else "The file didn't arrive completely.")


def _create(visit: Visit, key: str, content_type: str, size: int) -> Upload:
    [bucket] = visit.names
    visit.require("s3:PutObject", arn(bucket, key))
    client = visit.request.client
    origin = Origin(
        visit.identity.principal_id(visit.key), client.host if client else "", visit.request_id
    )
    return visit.storage.create_upload(bucket, key, ObjectProperties(content_type), size, origin)
