"""The registry component, and its passwords, where time or another process matters."""

import hashlib
import json
import os
import resource
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from minicloud.gateway import registry_token
from minicloud.identity import AccessKey, Identity
from minicloud.registry import (
    ImageId,
    LayerNotFound,
    MissingContent,
    Registry,
    UploadInUse,
    UploadNotFound,
    snapshot,
)

ADMIN = AccessKey("admin", "secret")
NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"


def digest_of(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def open_registry(directory: Path, delay: float) -> Registry:
    return Registry(directory, "home-1", "127.0.0.1:9000", unused_layer_delay=delay)


def push_layer(registry: Registry, content: bytes) -> str:
    upload = registry.start_upload("app")
    with registry.using(upload):
        upload.write(content)
        registry.finish_upload("app", upload, digest_of(content))
    return digest_of(content)


def push_image(registry: Registry, content: bytes, tag: str) -> str:
    """One whose configuration is all that it has."""
    config = {"mediaType": "application/json", "digest": push_layer(registry, content)}
    manifest = json.dumps({"schemaVersion": 2, "config": config, "layers": []})
    return registry.put_manifest("app", tag, manifest.encode(), MEDIA_TYPE)


def files_in(directory: Path) -> int:
    return len(list(directory.iterdir()))


def wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.fixture
def identity(tmp_path: Path) -> Iterator[Identity]:
    with closing(Identity(ADMIN, tmp_path / "identity")) as identity:
        yield identity


def test_password_expires_after_12_hours(identity: Identity) -> None:
    password, expires_at = registry_token.issue(ADMIN, NOW)
    assert expires_at == NOW + timedelta(hours=12)

    def works(password: str, at: datetime) -> bool:
        return registry_token.find_access_key("AWS", password, identity, at) == ADMIN

    assert works(password, expires_at - timedelta(seconds=1))
    assert not works(password, expires_at)
    # One for later isn't made by changing the time in it.
    with_another_secret, _ = registry_token.issue(AccessKey("admin", "guess"), NOW)
    assert not works(with_another_secret, NOW)


def test_files_wait_for_a_backup(tmp_path: Path) -> None:
    data, scratch = tmp_path / "data", tmp_path / "scratch"
    scratch.mkdir()
    # With the short delay, a slow machine could lose the layer before the image is complete.
    with closing(open_registry(data, 60)) as registry:
        registry.create_repository("app")
        push_image(registry, b"deleted", "old")
    with closing(open_registry(data, 0.1)) as registry:
        with snapshot(data, scratch) as files:
            registry.delete_images("app", [ImageId(tag="old")])

            def is_gone() -> bool:
                try:
                    registry.open_layer("app", digest_of(b"deleted"))[1].close()
                except LayerNotFound:
                    return True
                return False

            wait_until(is_gone)
            [layer] = [path for name, (path, _) in files.items() if name.startswith("layers/")]
            assert layer.read_bytes() == b"deleted"
        wait_until(lambda: files_in(data / "layers") == 0)


def test_layer_can_be_read_while_it_is_removed(tmp_path: Path) -> None:
    with closing(open_registry(tmp_path, 60)) as registry:
        registry.create_repository("app")
        digest = push_layer(registry, b"content")
        _, file = registry.open_layer("app", digest)
        with file:
            registry.delete_repository("app", force=True)
            assert files_in(tmp_path / "layers") == 0
            assert file.read() == b"content"


def test_upload_that_stopped_is_forgotten(tmp_path: Path) -> None:
    with closing(open_registry(tmp_path, 0.2)) as registry:
        registry.create_repository("app")
        used, stopped = registry.start_upload("app"), registry.start_upload("app")
        with registry.using(used):
            wait_until(lambda: files_in(tmp_path / "uploads") == 1)
            # However long a request takes, its upload stays.
            used.write(b"content")
            registry.finish_upload("app", used, digest_of(b"content"))
        with pytest.raises(UploadNotFound):
            registry.find_upload("app", stopped.id)


def test_upload_is_used_by_one_request_at_a_time(tmp_path: Path) -> None:
    with closing(open_registry(tmp_path, 60)) as registry:
        registry.create_repository("app")
        upload = registry.start_upload("app")
        with registry.using(upload), pytest.raises(UploadInUse), registry.using(upload):
            pass
        with registry.using(upload):
            registry.cancel_upload(upload)
        with pytest.raises(UploadNotFound), registry.using(upload):
            pass


def test_part_that_was_written_only_partly_is_no_part_of_the_layer(tmp_path: Path) -> None:
    """As when the disk fills in the middle of it, and there is space again later."""
    first, second = os.urandom(1000), os.urandom(1000)
    with closing(open_registry(tmp_path, 60)) as registry:
        registry.create_repository("app")
        upload = registry.start_upload("app")
        with registry.using(upload):
            upload.write(first)
            limits = resource.getrlimit(resource.RLIMIT_FSIZE)
            resource.setrlimit(resource.RLIMIT_FSIZE, (1300, limits[1]))
            try:
                with pytest.raises(OSError, match="too large"):
                    upload.write(second)
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, limits)
            upload.write(second[:200])
            digest = digest_of(first + second[:200])
            registry.finish_upload("app", upload, digest)
        size, file = registry.open_layer("app", digest)
        with file:
            assert file.read() == first + second[:200]
        assert size == 1200


def test_layers_stay_while_the_last_one_is_flushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That can take long, and so can sending it."""
    delay = 0.3
    with closing(open_registry(tmp_path, delay)) as registry:
        registry.create_repository("app")
        first = push_layer(registry, b"first")
        upload = registry.start_upload("app")
        flush = os.fsync

        def flush_slowly(file: int) -> None:
            time.sleep(delay)
            flush(file)

        with registry.using(upload):
            time.sleep(2 * delay)
            upload.write(b"second")
            monkeypatch.setattr(os, "fsync", flush_slowly)
            registry.finish_upload("app", upload, digest_of(b"second"))
        assert registry.layer_size("app", first) == 5


def test_pushing_while_unused_layers_are_removed(tmp_path: Path) -> None:
    """Once a push has been told that a layer is there, an image can use it."""
    delay = 0.2
    removed = 0
    with closing(open_registry(tmp_path, delay)) as registry:
        registry.create_repository("app")
        digest = push_layer(registry, b"shared")
        manifest = json.dumps({"schemaVersion": 2, "config": {"digest": digest}, "layers": []})
        for step in range(20):
            registry.delete_images("app", [ImageId(tag="app")])
            # About when the layer goes, sometimes just before that and sometimes just after.
            time.sleep(delay - 0.02 + step * 0.005)
            told_at = time.monotonic()
            try:
                registry.layer_size("app", digest)
            except LayerNotFound:
                removed += 1
                push_layer(registry, b"shared")
            try:
                registry.put_manifest("app", "app", manifest.encode(), MEDIA_TYPE)
            except MissingContent:
                # Only a push that pauses for longer than that may fail.
                assert time.monotonic() - told_at > delay
    assert removed
