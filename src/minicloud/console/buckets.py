"""Browsing buckets, and downloading and deleting objects. uploads.py has the rest."""

from collections.abc import Iterator
from urllib.parse import quote, unquote

from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from minicloud.console.errors import BadRequest, NotAllowed
from minicloud.console.pages import address, page, protect, redirect
from minicloud.console.visit import PAGE_SIZE, Visit
from minicloud.storage import ObjectInfo, ObjectNotFound, ObjectReader

_CHUNK = 1024 * 1024


def arn(bucket: str, key: str = "") -> str:
    return f"arn:aws:s3:::{bucket}/{key}" if key else f"arn:aws:s3:::{bucket}"


def folder_address(bucket: str, key: str) -> str:
    """The page with the folder that a key is in."""
    return address("buckets", bucket, query={"prefix": _folder(key)})


def show_buckets(visit: Visit) -> Response:
    visit.require("s3:ListAllMyBuckets", arn("*"))
    names = [bucket.name for bucket in visit.storage.list_buckets()]
    return page("names.html", title="Buckets", kind="buckets", names=names, next_page=None)


def show_objects(visit: Visit) -> Response:
    [bucket] = visit.names
    visit.require("s3:ListBucket", arn(bucket))
    prefix = visit.query.get("prefix", "")
    listing = visit.storage.list_objects(
        bucket, prefix=prefix, delimiter="/", after=visit.query.get("after", ""), limit=PAGE_SIZE
    )
    folders, objects = [], []
    for entry in listing.entries:
        if isinstance(entry, ObjectInfo):
            objects.append(
                {
                    "name": entry.key.removeprefix(prefix),
                    "size": entry.size,
                    "modified_at": entry.modified_at,
                    "download": address("buckets", bucket, "download", query={"key": entry.key}),
                    # A browser changes line breaks in the fields of a form, but not these.
                    "quoted_key": quote(entry.key, safe=""),
                }
            )
        else:
            folders.append((entry.removeprefix(prefix), _open_folder(bucket, entry)))
    next_page = None
    if listing.truncated:
        last = listing.entries[-1]
        after = last.key if isinstance(last, ObjectInfo) else last
        next_page = address("buckets", bucket, query={"prefix": prefix, "after": after})
    parts = prefix.split("/")[:-1]
    parents = [
        (f"{part}/", _open_folder(bucket, "/".join(parts[: number + 1]) + "/"))
        for number, part in enumerate(parts)
    ]
    return page(
        "bucket.html",
        bucket=bucket,
        parents=parents,
        folders=folders,
        objects=objects,
        upload=_open_folder(bucket, prefix),
        next_page=next_page,
    )


def download(visit: Visit) -> Response:
    [bucket] = visit.names
    key = visit.query.get("key", "")
    visit.require("s3:GetObject", arn(bucket, key))
    try:
        info, file = visit.storage.open_object(bucket, key)
    except ObjectNotFound:
        # As in S3, only someone who could list the bucket is told.
        if not visit.allows("s3:ListBucket", arn(bucket)):
            raise NotAllowed("s3:ListBucket") from None
        raise
    name = quote(key.rstrip("/").rpartition("/")[2] or "download", safe="")
    # Never the type that the object says it has, so that no browser displays it.
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(info.size),
        "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
    }
    return protect(_Download(file, headers))


def ask_to_delete(visit: Visit) -> Response:
    bucket, key = _chosen_object(visit)
    return page(
        "delete.html",
        title="Delete object",
        what=key,
        where=bucket,
        action=address("buckets", bucket, "delete", query={"quoted-key": quote(key, safe="")}),
        cancel=folder_address(bucket, key),
    )


def delete(visit: Visit) -> Response:
    bucket, key = _chosen_object(visit)
    visit.storage.delete_objects(bucket, [key])
    return redirect(folder_address(bucket, key))


def _chosen_object(visit: Visit) -> tuple[str, str]:
    """The object to delete, if the person may."""
    [bucket] = visit.names
    key = unquote(visit.query.get("quoted-key", ""))
    if not key:
        raise BadRequest("No object was chosen.")
    visit.require("s3:DeleteObject", arn(bucket, key))
    return bucket, key


def _folder(key: str) -> str:
    return key[: key.rfind("/") + 1]


def _open_folder(bucket: str, prefix: str) -> str:
    return address("buckets", bucket, query={"prefix": prefix})


class _Download(StreamingResponse):
    """Sends an open file, and always closes it, even if the browser goes away."""

    def __init__(self, file: ObjectReader, headers: dict[str, str]) -> None:
        super().__init__(_read(file), headers=headers)
        self._file = file

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._file.close()


def _read(file: ObjectReader) -> Iterator[bytes]:
    while chunk := file.read(_CHUNK):
        yield chunk
