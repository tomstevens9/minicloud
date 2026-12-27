"""Repositories and images in SQLite, with the layers in files.

Clients push an image's layers first, and then the manifest that lists them. Until then, nothing in
the database needs those layers. Clients also skip layers that are there already. So a layer that no
image uses is removed only when nobody has pushed anything to its repository for a while.
"""

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from minicloud.database import Database
from minicloud.identity import ACCOUNT
from minicloud.registry import schema
from minicloud.registry.errors import (
    ImageNotFound,
    InvalidDigest,
    InvalidManifest,
    LayerNotFound,
    MissingContent,
    NoSpaceForImages,
    RepositoryExists,
    RepositoryNotEmpty,
    RepositoryNotFound,
    UploadNotFound,
)
from minicloud.registry.files import LayerFiles, Upload, full_disk_refused, warn
from minicloud.registry.manifests import read_manifest
from minicloud.registry.models import (
    Deletion,
    Failure,
    Image,
    ImageId,
    Manifest,
    Page,
    Repository,
)
from minicloud.registry.names import check_name, is_digest, is_tag
from minicloud.registry.snapshot import DATABASE

# All of them if the names or digests are null.
_REPOSITORIES = """
SELECT name, created_at FROM repositories
WHERE name > :after AND (:names IS NULL OR name IN (SELECT value FROM json_each(:names)))
ORDER BY name LIMIT :limit
"""
_IMAGES = """
SELECT digest, size, media_type, artifact_media_type, pushed_at,
    (SELECT json_group_array(tag) FROM tags
     WHERE tags.repository = images.repository AND tags.image = digest)
FROM images
WHERE repository = :repository AND digest > :after
    AND (:digests IS NULL OR digest IN (SELECT value FROM json_each(:digests)))
ORDER BY digest LIMIT :limit
"""
# One for each tag, and one for an image without any.
_IMAGE_IDS = """
SELECT digest, tag FROM images
LEFT JOIN tags ON tags.repository = images.repository AND tags.image = digest
WHERE images.repository = :repository AND digest || ' ' || coalesce(tag, '') > :after
ORDER BY digest || ' ' || coalesce(tag, '') LIMIT :limit
"""
_IMAGE_SIZE = "SELECT size FROM images WHERE repository = ? AND digest = ?"
_LAYER_SIZE = "SELECT size FROM layers WHERE repository = ? AND digest = ?"
_UNUSED_LAYERS = """
SELECT repository, digest, file FROM layers WHERE NOT EXISTS (
    SELECT 1 FROM image_layers
    WHERE image_layers.repository = layers.repository AND layer = digest
)
"""


class Registry:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(
        self,
        directory: Path,
        region: str,
        address: str,
        min_free: int = 0,
        unused_layer_delay: float = 3600,
    ) -> None:
        """`address` is what the names of images start with.

        Layers that no image uses are removed when nothing has been pushed to their repository for
        `unused_layer_delay` seconds. So are the parts of layers whose upload has stopped.
        """
        self._region = region
        self.address = address
        self._delay = unused_layer_delay
        directory.mkdir(parents=True, exist_ok=True)
        self._database = Database(directory / DATABASE, schema.STEPS)
        self._files = LayerFiles(directory, min_free)
        with self._database.transaction() as rows:
            known = {file for (file,) in rows.execute("SELECT file FROM layers")}
        self._files.remove_all_except(known)

        # When something was last pushed to each repository, by its ID. It changes only during a
        # transaction, so that a layer can't be removed after a client was told that it is there.
        # A push that the last server saw may still go on, so all start from now.
        self._pushed_at: dict[int, float] = {}
        self._started_at = time.monotonic()
        # Protects the uploads. Each has the ID of its repository.
        self._lock = threading.Lock()
        self._uploads: dict[str, tuple[int, Upload]] = {}

        self._stopping = threading.Event()
        self._cleaner = threading.Thread(target=self._clean_up_regularly, daemon=True)
        self._cleaner.start()

    def close(self) -> None:
        self._stopping.set()
        self._cleaner.join()
        self._database.close()

    def check(self) -> None:
        """Raise an exception unless this component can work."""
        self._database.check()

    def arn(self, repository: str) -> str:
        return f"arn:aws:ecr:{self._region}:{ACCOUNT}:repository/{repository}"

    # Repositories

    def create_repository(self, name: str) -> Repository:
        check_name(name)
        created_at = _now()
        with self._database.transaction() as rows:
            if rows.execute("SELECT 1 FROM repositories WHERE name = ?", (name,)).fetchone():
                raise RepositoryExists(f"There is already a repository {name}.")
            rows.execute(
                "INSERT INTO repositories (name, created_at) VALUES (?, ?)", (name, created_at)
            )
        return Repository(name, _to_datetime(created_at))

    def list_repositories(
        self, *, names: Sequence[str] | None = None, after: str = "", limit: int
    ) -> Page[Repository]:
        """List repositories whose names sort after `after`, or only those with certain names.

        All of those must exist.
        """
        values = {
            "names": None if names is None else json.dumps(names),
            "after": after,
            "limit": limit + 1,
        }
        with self._database.transaction() as rows:
            found = [
                Repository(name, _to_datetime(created_at))
                for name, created_at in rows.execute(_REPOSITORIES, values)
            ]
        missing = set(names or ()) - {repository.name for repository in found}
        if missing:
            raise _repository_not_found(min(missing))
        return Page(found[:limit], len(found) > limit)

    def delete_repository(self, name: str, *, force: bool = False) -> Repository:
        """With `force`, its images are deleted too."""
        with self._database.transaction() as rows:
            repository = _find_repository(rows, name)
            [created_at] = rows.execute(
                "SELECT created_at FROM repositories WHERE id = ?", (repository,)
            ).fetchone()
            if (
                not force
                and rows.execute(
                    "SELECT 1 FROM images WHERE repository = ?", (repository,)
                ).fetchone()
            ):
                raise RepositoryNotEmpty(f"The repository {name} still has images.")
            rows.execute("DELETE FROM images WHERE repository = ?", (repository,))
            files = rows.execute(
                "DELETE FROM layers WHERE repository = ? RETURNING file", (repository,)
            ).fetchall()
            rows.execute("DELETE FROM repositories WHERE id = ?", (repository,))
            self._pushed_at.pop(repository, None)
        self._files.remove(file for (file,) in files)
        # Its uploads are found by nobody now, and removed with the others that have stopped.
        return Repository(name, _to_datetime(created_at))

    # Images

    def list_image_ids(self, repository: str, *, after: str = "", limit: int) -> Page[ImageId]:
        """Every image with each of its tags, from after what position() says of the last one."""
        with self._database.transaction() as rows:
            values = {
                "repository": _find_repository(rows, repository),
                "after": after,
                "limit": limit + 1,
            }
            found = [ImageId(digest, tag) for digest, tag in rows.execute(_IMAGE_IDS, values)]
        return Page(found[:limit], len(found) > limit)

    def list_images(
        self,
        repository: str,
        *,
        ids: Sequence[ImageId] | None = None,
        after: str = "",
        limit: int,
    ) -> Page[Image]:
        """List images whose digests sort after `after`, or only certain ones, which must exist."""
        with self._database.transaction() as rows:
            key = _find_repository(rows, repository)
            digests = None if ids is None else [_find_image(rows, key, each) for each in ids]
            values = {
                "repository": key,
                "digests": None if digests is None else json.dumps(digests),
                "after": after,
                "limit": limit + 1,
            }
            found = [
                Image(
                    digest,
                    sorted(json.loads(tags)),
                    size,
                    media_type,
                    artifact_media_type,
                    _to_datetime(pushed_at),
                )
                for digest, size, media_type, artifact_media_type, pushed_at, tags in rows.execute(
                    _IMAGES, values
                )
            ]
        return Page(found[:limit], len(found) > limit)

    def delete_images(self, repository: str, ids: Sequence[ImageId]) -> Deletion:
        """Delete images by digest, or only tags of them. An image goes with its last tag.

        One that is in a list stays, unless the list is deleted at the same time.
        """
        failures: list[tuple[ImageId, Failure]] = []
        with self._database.transaction() as rows:
            key = _find_repository(rows, repository)
            wanted: dict[ImageId, str] = {}
            for image_id in dict.fromkeys(ids):
                found = _find_for_deletion(rows, key, image_id)
                if isinstance(found, Failure):
                    failures.append((image_id, found))
                else:
                    wanted[image_id] = found
            while True:
                removed = _removed_with(rows, key, wanted)
                in_a_list = {
                    image for image in removed if _lists_of(rows, key, image) - removed.keys()
                }
                if not in_a_list:
                    break
                for image_id in [each for each, image in wanted.items() if image in in_a_list]:
                    failures.append((image_id, Failure.IN_A_LIST))
                    del wanted[image_id]

            deleted = []
            for image, tags in removed.items():
                deleted += [ImageId(image, tag) for tag in tags] or [ImageId(image)]
            for image_id, image in wanted.items():
                if image not in removed:
                    deleted.append(ImageId(image, image_id.tag))
                    rows.execute(
                        "DELETE FROM tags WHERE repository = ? AND tag = ?", (key, image_id.tag)
                    )
            for image in removed:
                rows.execute("DELETE FROM images WHERE repository = ? AND digest = ?", (key, image))
        self._remove_unused_layers()
        return Deletion(deleted, failures)

    # Manifests

    def get_manifest(self, repository: str, reference: str) -> Manifest:
        """Find one by a tag or digest."""
        image_id = ImageId(digest=reference) if ":" in reference else ImageId(tag=reference)
        with self._database.transaction() as rows:
            key = _find_repository(rows, repository)
            digest = _find_image(rows, key, image_id)
            media_type, content = rows.execute(
                "SELECT media_type, manifest FROM images WHERE repository = ? AND digest = ?",
                (key, digest),
            ).fetchone()
        return Manifest(digest, media_type, content)

    def put_manifest(self, repository: str, reference: str, content: bytes, media_type: str) -> str:
        """Store an image, whose layers must be there already, by its digest or with a tag.

        A tag moves if another image has it. Return the digest.
        """
        digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
        if ":" in reference and reference != digest:
            raise InvalidDigest("The manifest does not have this digest.")
        if ":" not in reference and not is_tag(reference):
            raise InvalidManifest("A tag may have 128 letters, digits and the symbols . - and _.")
        contents = read_manifest(content, media_type)
        self._files.check_space(len(content))
        with full_disk_refused(), self._database.transaction() as rows:
            key = _find_repository(rows, repository)
            self._pushed_at[key] = time.monotonic()
            if contents.images:
                size = max(_sizes(rows, _IMAGE_SIZE, key, contents.images))
            else:
                size = sum(_sizes(rows, _LAYER_SIZE, key, contents.layers))
            # An image that is pushed again stays as it is.
            added = rows.execute(
                "INSERT INTO images VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (
                    key,
                    digest,
                    media_type,
                    contents.artifact_media_type,
                    content,
                    size,
                    _now(),
                ),
            )
            if added.rowcount:
                rows.executemany(
                    "INSERT INTO image_layers VALUES (?, ?, ?)",
                    [(key, digest, layer) for layer in contents.layers],
                )
                rows.executemany(
                    "INSERT INTO listed_images VALUES (?, ?, ?)",
                    [(key, digest, image) for image in contents.images],
                )
            if reference != digest:
                rows.execute(
                    "INSERT INTO tags VALUES (?, ?, ?) "
                    "ON CONFLICT DO UPDATE SET image = excluded.image",
                    (key, reference, digest),
                )
        return digest

    # Layers

    def layer_size(self, repository: str, digest: str) -> int:
        """Tell a push whether a layer is there, so that it stays until the push has finished."""
        with self._database.transaction() as rows:
            key = _find_repository(rows, repository)
            self._pushed_at[key] = time.monotonic()
            size, _ = _find_layer(rows, key, digest)
        return size

    def open_layer(self, repository: str, digest: str) -> tuple[int, BinaryIO]:
        """The size of a layer, and a file to read it from, which the caller must close."""
        with self._database.transaction() as rows:
            size, file = _find_layer(rows, _find_repository(rows, repository), digest)
            # Before anything can remove it.
            return size, self._files.open(file)

    # Uploads of layers

    def start_upload(self, repository: str) -> Upload:
        with self._database.transaction() as rows:
            key = _find_repository(rows, repository)
            self._pushed_at[key] = time.monotonic()
        with full_disk_refused():
            upload = self._files.new_upload()
        with self._lock:
            self._uploads[upload.id] = (key, upload)
        return upload

    def find_upload(self, repository: str, upload_id: str) -> Upload:
        with self._database.transaction() as rows:
            key = _find_repository(rows, repository)
        with self._lock:
            found, upload = self._uploads.get(upload_id, (None, None))
        if upload is None or found != key:
            raise UploadNotFound("There is no such upload, or nothing has happened to it for long.")
        return upload

    @contextmanager
    def using(self, upload: Upload) -> Iterator[None]:
        """Continue an upload. Only one request at a time can. This never waits for long."""
        with upload.in_use():
            with self._lock:
                # It may have ended just before. From now on, nothing else ends it.
                if upload.id not in self._uploads:
                    raise UploadNotFound("The upload has ended.")
            try:
                yield
            except (OSError, NoSpaceForImages):
                # It is no longer known what is in the file.
                self.cancel_upload(upload)
                raise

    def finish_upload(self, repository: str, upload: Upload, digest: str) -> None:
        """Add the layer to the repository. This must happen while the upload is in use.

        The upload ends in any case.
        """
        with self._lock:
            self._uploads.pop(upload.id, None)
        try:
            if not is_digest(digest):
                raise InvalidDigest("A digest must be sha256: and 64 hexadecimal digits.")
            file = upload.finish(digest)
        except BaseException:
            upload.discard()
            raise
        kept = False
        try:
            with full_disk_refused(), self._database.transaction() as rows:
                key = _find_repository(rows, repository)
                self._pushed_at[key] = time.monotonic()
                added = rows.execute(
                    "INSERT INTO layers VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (key, digest, upload.size, file),
                )
            kept = bool(added.rowcount)
        finally:
            if not kept:
                self._files.remove([file])

    def cancel_upload(self, upload: Upload) -> None:
        """This must happen while the upload is in use."""
        with self._lock:
            self._uploads.pop(upload.id, None)
        upload.discard()

    # Cleaning up

    def _clean_up_regularly(self) -> None:
        while not self._stopping.wait(min(self._delay / 2, 60)):
            try:
                self._remove_stopped_uploads()
                self._remove_unused_layers()
            except (OSError, sqlite3.Error) as error:
                warn("could not clean up the registry", error)

    def _remove_stopped_uploads(self) -> None:
        with self._lock:
            stopped = [
                upload_id
                for upload_id, (_, upload) in self._uploads.items()
                if upload.idle_for() >= self._delay
            ]
            uploads = [self._uploads.pop(upload_id)[1] for upload_id in stopped]
        for upload in uploads:
            upload.discard()

    def _remove_unused_layers(self) -> None:
        with self._database.transaction() as rows:
            unused = [
                row for row in rows.execute(_UNUSED_LAYERS).fetchall() if not self._is_busy(row[0])
            ]
            rows.executemany(
                "DELETE FROM layers WHERE repository = ? AND digest = ?",
                [(repository, digest) for repository, digest, _ in unused],
            )
        # Together with those that had to wait for a backup.
        self._files.remove(file for _, _, file in unused)

    def _is_busy(self, repository: int) -> bool:
        """Whether a push to a repository may be going on. Call this during a transaction."""
        pushed_at = self._pushed_at.get(repository, self._started_at)
        if time.monotonic() - pushed_at < self._delay:
            return True
        with self._lock:
            uploads = [upload for key, upload in self._uploads.values() if key == repository]
        return any(upload.idle_for() < self._delay for upload in uploads)


def _find_repository(rows: sqlite3.Connection, name: str) -> int:
    found = rows.execute("SELECT id FROM repositories WHERE name = ?", (name,)).fetchone()
    if found is None:
        raise _repository_not_found(name)
    return int(found[0])


def _repository_not_found(name: str) -> RepositoryNotFound:
    return RepositoryNotFound(f"There is no repository {name}.")


def _find_layer(rows: sqlite3.Connection, repository: int, digest: str) -> tuple[int, str]:
    found = rows.execute(
        "SELECT size, file FROM layers WHERE repository = ? AND digest = ?", (repository, digest)
    ).fetchone()
    if found is None:
        raise LayerNotFound("The repository has no layer with this digest.")
    size, file = found
    return size, file


def _find_image(rows: sqlite3.Connection, repository: int, image_id: ImageId) -> str:
    """The digest of an image."""
    found = _find_for_deletion(rows, repository, image_id)
    if isinstance(found, Failure):
        raise ImageNotFound("The repository has no image with this tag or digest.")
    return found


def _find_for_deletion(
    rows: sqlite3.Connection, repository: int, image_id: ImageId
) -> str | Failure:
    """The digest of an image, or why there is none."""
    if image_id.digest is None and image_id.tag is None:
        return Failure.NOTHING_GIVEN
    if image_id.digest is not None and not is_digest(image_id.digest):
        return Failure.INVALID_DIGEST
    if image_id.tag is None:
        found = rows.execute(
            "SELECT digest FROM images WHERE repository = ? AND digest = ?",
            (repository, image_id.digest),
        ).fetchone()
        return Failure.NOT_FOUND if found is None else str(found[0])
    if not is_tag(image_id.tag):
        return Failure.INVALID_TAG
    found = rows.execute(
        "SELECT image FROM tags WHERE repository = ? AND tag = ?", (repository, image_id.tag)
    ).fetchone()
    if found is None:
        return Failure.NOT_FOUND
    if image_id.digest not in (None, found[0]):
        return Failure.TAG_OF_ANOTHER
    return str(found[0])


def _removed_with(
    rows: sqlite3.Connection, repository: int, wanted: Mapping[ImageId, str]
) -> dict[str, list[str]]:
    """The images that go if these are deleted, with all their tags."""
    removed = {}
    for image in dict.fromkeys(wanted.values()):
        tags = [
            tag
            for (tag,) in rows.execute(
                "SELECT tag FROM tags WHERE repository = ? AND image = ? ORDER BY tag",
                (repository, image),
            )
        ]
        names = {image_id.tag for image_id, found in wanted.items() if found == image}
        if None in names or names.issuperset(tags):
            removed[image] = tags
    return removed


def _lists_of(rows: sqlite3.Connection, repository: int, image: str) -> set[str]:
    found = rows.execute(
        "SELECT list FROM listed_images WHERE repository = ? AND image = ?", (repository, image)
    )
    return {digest for (digest,) in found}


def _sizes(
    rows: sqlite3.Connection, query: str, repository: int, digests: Iterable[str]
) -> list[int]:
    sizes = []
    for digest in digests:
        found = rows.execute(query, (repository, digest)).fetchone()
        if found is None:
            raise MissingContent(f"The repository does not have {digest}, which the image needs.")
        sizes.append(found[0])
    return sizes


def _now() -> int:
    return time.time_ns() // 1_000_000


def _to_datetime(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=milliseconds)
