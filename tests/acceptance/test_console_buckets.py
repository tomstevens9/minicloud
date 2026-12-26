"""Browsing buckets, and uploading, downloading and deleting objects in the console.

SPEC.md: "Object contents are untrusted. They are always downloaded, never displayed", and "A user
sees and does only what their policies allow".

AWS says which permissions its own console needs:
https://docs.aws.amazon.com/AmazonS3/latest/userguide/walkthrough1.html
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from playwright.sync_api import Error, expect

if TYPE_CHECKING:
    from conftest import Console, Installation, Server, User

MIB = 1024 * 1024
# Shows whether a script in a page has run, by changing its title.
SCRIPT = "document.title = 'hacked'"
ODD_KEYS = [
    "a?b#c",
    "100%25",
    "a%2Fb",
    "a+b&c=d",
    "caf\u00e9 \U0001f600.txt",
    'it\'s "quoted"',
    "back\\slash",
    f'<img src=x onerror="{SCRIPT}">',
    "{{ 7 * 7 }}",
]

# Long, because the first test also builds the browser's image.
pytestmark = pytest.mark.timeout(400)


def body_of(s3: S3Client, bucket: str, key: str) -> bytes:
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


def keys_in(s3: S3Client, bucket: str) -> set[str]:
    return {entry["Key"] for entry in s3.list_objects_v2(Bucket=bucket).get("Contents", [])}


# Browsing


def test_bucket_is_found_from_the_first_page(s3: S3Client, bucket: str, console: Console) -> None:
    s3.put_object(Bucket=bucket, Key="key.txt", Body=b"12345")
    console.link("Buckets").click()
    console.link(bucket).click()
    expect(console.page.get_by_role("heading", level=1)).to_contain_text(bucket)
    expect(console.row("key.txt")).to_contain_text("5 B")


def test_folders_are_opened_one_at_a_time(s3: S3Client, bucket: str, console: Console) -> None:
    for key in ("top.txt", "holiday/beach 1.png", "holiday/2026/july.png"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"")

    console.open("buckets", bucket)
    expect(console.link("top.txt")).to_be_visible()
    expect(console.page.get_by_text("beach 1.png")).to_have_count(0)

    console.link("holiday/").click()
    expect(console.link("beach 1.png")).to_be_visible()
    expect(console.link("top.txt")).to_have_count(0)
    expect(console.page.get_by_text("july.png")).to_have_count(0)

    console.link("2026/").click()
    expect(console.link("july.png")).to_be_visible()

    # The way back up.
    console.link("holiday/").click()
    expect(console.link("beach 1.png")).to_be_visible()
    console.link(bucket).click()
    expect(console.link("top.txt")).to_be_visible()


def test_long_list_has_several_pages(s3: S3Client, bucket: str, console: Console) -> None:
    """Every object is on exactly one of them."""
    keys = [f"key-{number:03}" for number in range(205)]
    with ThreadPoolExecutor(8) as executor:
        list(executor.map(lambda key: s3.put_object(Bucket=bucket, Key=key, Body=b""), keys))

    found = []
    console.open("buckets", bucket)
    for page in range(3):
        found += console.page.get_by_role("link", name=re.compile(r"^key-\d+$")).all_inner_texts()
        if page < 2:
            assert len(found) == 100 * (page + 1)
            console.link("Next page").click()
            expect(console.link(keys[len(found)])).to_be_visible()

    assert found == keys
    expect(console.link("Next page")).to_have_count(0)


def test_names_are_shown_as_text(s3: S3Client, bucket: str, console: Console) -> None:
    """Anyone who can upload chooses them, so they must not become part of the page."""
    for key in ODD_KEYS:
        s3.put_object(Bucket=bucket, Key=key, Body=b"")
    console.open("buckets", bucket)
    for key in ODD_KEYS:
        expect(console.link(key)).to_be_visible()
    assert console.page.title() != "hacked"
    expect(console.page.locator("img[src=x]")).to_have_count(0)


# Downloading


@pytest.mark.parametrize("key", ODD_KEYS)
def test_object_with_an_odd_name_can_be_downloaded_and_deleted(
    s3: S3Client, bucket: str, console: Console, key: str
) -> None:
    # Is deleted instead if the name is mixed up.
    others = {"a", "a?b", "100%", "a/b"} - {key}
    for other in others:
        s3.put_object(Bucket=bucket, Key=other, Body=b"other")
    s3.put_object(Bucket=bucket, Key=key, Body=key.encode())

    console.open("buckets", bucket)
    assert console.download(key) == key.encode()

    row = console.page.get_by_role("row").filter(has=console.link(key))
    row.get_by_role("button", name="Delete").click()
    expect(console.page.get_by_text(key)).to_be_visible()
    console.button("Delete").click()
    expect(console.link("a/")).to_be_visible()
    assert keys_in(s3, bucket) == others


@pytest.mark.parametrize(
    ("name", "content_type", "body"),
    [
        ("page.html", "text/html", f"<script>{SCRIPT}</script>"),
        (
            "image.svg",
            "image/svg+xml",
            f'<svg xmlns="http://www.w3.org/2000/svg" onload="{SCRIPT}"/>',
        ),
        ("page", "", f"<script>{SCRIPT}</script>"),
    ],
    ids=["html", "svg", "no-type"],
)
def test_uploaded_page_is_downloaded_and_never_displayed(
    s3: S3Client, bucket: str, console: Console, name: str, content_type: str, body: str
) -> None:
    """Its scripts could otherwise do anything that the person who opens it may do."""
    console.open("buckets", bucket)
    console.upload(name, body.encode(), content_type)
    expect(console.link(name)).to_be_visible()

    before = console.page.url
    with console.page.expect_response(lambda response: response.url != before) as caught:
        assert console.download(name) == body.encode()
    headers = caught.value.all_headers()
    assert headers["content-disposition"].startswith("attachment")
    assert headers["x-content-type-options"] == "nosniff"
    assert console.page.url == before
    assert console.page.title() != "hacked"

    # Nor when someone is sent straight to its address.
    with pytest.raises(Error, match="Download is starting"):
        console.page.goto(caught.value.url)
    assert console.page.title() != "hacked"


def test_download_has_the_name_of_the_object(s3: S3Client, bucket: str, console: Console) -> None:
    """Without the folders that it is in."""
    s3.put_object(Bucket=bucket, Key="holiday/caf\u00e9 1.txt", Body=b"body")
    console.open("buckets", bucket)
    console.link("holiday/").click()
    with console.page.expect_download() as caught:
        console.link("caf\u00e9 1.txt").click()
    assert caught.value.suggested_filename == "caf\u00e9 1.txt"


# Uploading


def test_upload_goes_to_the_folder_that_is_open(
    s3: S3Client, bucket: str, console: Console
) -> None:
    s3.put_object(Bucket=bucket, Key="holiday/first.txt", Body=b"")
    console.open("buckets", bucket)
    console.upload("top.txt", b"top")
    expect(console.link("top.txt")).to_be_visible()
    console.link("holiday/").click()
    console.upload("caf\u00e9 1.png", b"\x89PNG\r\n\x1a\n\0\xff", "image/png")
    # Afterwards, the same folder is shown.
    expect(console.link("caf\u00e9 1.png")).to_be_visible()
    expect(console.link("first.txt")).to_be_visible()

    assert keys_in(s3, bucket) == {"top.txt", "holiday/first.txt", "holiday/caf\u00e9 1.png"}
    stored = s3.get_object(Bucket=bucket, Key="holiday/caf\u00e9 1.png")
    assert stored["Body"].read() == b"\x89PNG\r\n\x1a\n\0\xff"
    assert stored["ContentType"] == "image/png"


def test_empty_file_can_be_uploaded(s3: S3Client, bucket: str, console: Console) -> None:
    console.open("buckets", bucket)
    console.upload("empty", b"")
    expect(console.link("empty")).to_be_visible()
    assert body_of(s3, bucket, "empty") == b""


def test_upload_without_choosing_a_file_stores_nothing(
    s3: S3Client, bucket: str, console: Console
) -> None:
    console.open("buckets", bucket)
    # Without the browser's own check, as another client could send this.
    console.page.locator("form").evaluate_all("forms => forms.forEach(f => f.noValidate = true)")
    console.button("Upload").click()
    expect(console.page.get_by_role("alert")).to_be_visible()
    assert keys_in(s3, bucket) == set()


def test_everything_works_without_javascript(
    server: Server, s3: S3Client, bucket: str, open_console: Callable[..., Console]
) -> None:
    console = open_console(server, java_script_enabled=False)
    console.sign_in()
    console.open("buckets", bucket)
    console.upload("key.txt", b"body")
    expect(console.link("key.txt")).to_be_visible()
    assert console.download("key.txt") == b"body"
    console.delete("key.txt")
    expect(console.link("key.txt")).to_have_count(0)
    assert keys_in(s3, bucket) == set()


@pytest.mark.usefixtures("function_runtime")
def test_upload_in_the_console_triggers_functions(
    server: Server, s3: S3Client, bucket: str, console: Console
) -> None:
    records = f"{bucket}-records"
    s3.create_bucket(Bucket=records)
    server.notify(bucket, server.deploy_recording(records))
    console.open("buckets", bucket)
    console.upload("key.txt", b"12345")
    [record] = server.wait_for_records(records, 1)
    assert record.key == "key.txt"
    assert record.event["Records"][0]["s3"]["object"]["size"] == 5


def test_large_file_uses_under_200_mb_of_memory(
    installation: Installation, open_console: Callable[..., Console], tmp_path: Path
) -> None:
    original, copy = tmp_path / "original.bin", tmp_path / "copy.bin"
    try:
        with original.open("wb") as file:
            for number in range(256):
                file.write(hashlib.shake_128(number.to_bytes(8, "big")).digest(MIB))
        with installation.run() as server:
            s3 = server.client()
            s3.create_bucket(Bucket="bucket")
            console = open_console(server)
            console.page.context.set_default_timeout(120_000)
            console.sign_in()
            console.open("buckets", "bucket")
            console.page.get_by_label("File", exact=True).set_input_files(original)
            console.button("Upload").click()
            expect(console.link("original.bin")).to_be_visible(timeout=120_000)
            with console.page.expect_download() as caught:
                console.link("original.bin").click()
            caught.value.save_as(copy)
            status = Path(f"/proc/{server.process_id}/status").read_text()
            [peak] = re.findall(r"^VmHWM:\s+(\d+) kB$", status, re.M)

        with original.open("rb") as first, copy.open("rb") as second:
            assert (
                hashlib.file_digest(first, "sha256").digest()
                == hashlib.file_digest(second, "sha256").digest()
            )
        assert int(peak) * 1024 < 200 * MIB
    finally:
        original.unlink(missing_ok=True)
        copy.unlink(missing_ok=True)


def test_upload_is_refused_when_the_disk_is_nearly_full(
    installation: Installation, open_console: Callable[..., Console]
) -> None:
    disk = shutil.disk_usage(installation.data_dir).total // MIB
    with installation.run(min_free_mib=disk + 1) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        console = open_console(server)
        console.sign_in()
        console.open("buckets", "bucket")
        with console.page.expect_response(
            lambda response: response.request.method == "POST"
        ) as caught:
            console.upload("key.txt", b"body")
        assert caught.value.status == 507
        expect(console.page.get_by_role("alert")).to_be_visible()
        assert keys_in(s3, "bucket") == set()


# Deleting


def test_object_is_deleted_only_after_confirming(
    s3: S3Client, bucket: str, console: Console
) -> None:
    for key in ("folder/kept.txt", "folder/deleted.txt"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"")
    console.open("buckets", bucket)
    console.link("folder/").click()

    console.row("deleted.txt").get_by_role("button", name="Delete").click()
    expect(console.page.get_by_text("folder/deleted.txt")).to_be_visible()
    assert "folder/deleted.txt" in keys_in(s3, bucket)
    console.link("Cancel").click()
    expect(console.link("deleted.txt")).to_be_visible()

    console.delete("deleted.txt")
    expect(console.link("kept.txt")).to_be_visible()
    expect(console.link("deleted.txt")).to_have_count(0)
    assert keys_in(s3, bucket) == {"folder/kept.txt"}


# Permissions


def test_user_without_permissions_sees_no_buckets(
    server: Server, user: User, bucket: str, open_console: Callable[..., Console]
) -> None:
    console = open_console(server)
    console.sign_in(user)
    assert console.open("buckets").status == 403
    console.expect_refusal("s3:ListAllMyBuckets")
    assert bucket not in console.page.content()
    assert console.open("buckets", bucket).status == 403
    console.expect_refusal("s3:ListBucket")


def test_user_may_open_only_the_buckets_that_the_policy_allows(
    server: Server,
    s3: S3Client,
    user: User,
    bucket: str,
    open_console: Callable[..., Console],
) -> None:
    """Without permission to list the buckets, someone can still go straight to theirs."""
    s3.create_bucket(Bucket=f"{bucket}-other")
    s3.put_object(Bucket=bucket, Key="key.txt", Body=b"")
    allow = {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": f"arn:aws:s3:::{bucket}"}
    user.set_policy(allow)
    console = open_console(server)
    console.sign_in(user)

    assert console.open("buckets", bucket).status == 200
    expect(console.link("key.txt")).to_be_visible()
    assert console.open("buckets", f"{bucket}-other").status == 403

    # A change applies to someone who is signed in already.
    user.set_policy({**allow, "Effect": "Deny"})
    assert console.open("buckets", bucket).status == 403


def test_user_does_only_what_the_policy_allows(
    server: Server,
    s3: S3Client,
    user: User,
    bucket: str,
    open_console: Callable[..., Console],
) -> None:
    """The permissions are for one folder, and are given one after the other."""
    for key in ("mine/key.txt", "theirs/key.txt"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"original")
    browse = {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": f"arn:aws:s3:::{bucket}"}
    user.set_policy(browse, name="browse")
    console = open_console(server)
    console.sign_in(user)

    def open_folder(name: str) -> None:
        console.open("buckets", bucket)
        console.link(f"{name}/").click()
        expect(console.link("key.txt")).to_be_visible()

    def try_everything(folder: str) -> None:
        open_folder(folder)
        console.link("key.txt").click()
        console.expect_refusal("s3:GetObject")
        open_folder(folder)
        console.upload("key.txt", b"replaced")
        console.expect_refusal("s3:PutObject")
        open_folder(folder)
        row = console.row("key.txt")
        row.get_by_role("button", name="Delete").click()
        # Refusing before asking is as good as after.
        if console.link("Cancel").count():
            console.button("Delete").click()
        console.expect_refusal("s3:DeleteObject")
        assert body_of(s3, bucket, f"{folder}/key.txt") == b"original"

    try_everything("mine")

    everything = {
        "Effect": "Allow",
        "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
        "Resource": f"arn:aws:s3:::{bucket}/mine/*",
    }
    user.set_policy(everything, name="objects")
    try_everything("theirs")
    open_folder("mine")
    assert console.download("key.txt") == b"original"
    console.upload("key.txt", b"replaced")
    expect(console.link("key.txt")).to_be_visible()
    assert body_of(s3, bucket, "mine/key.txt") == b"replaced"
    console.delete("key.txt")
    expect(console.link("key.txt")).to_have_count(0)
    with pytest.raises(ClientError):
        s3.head_object(Bucket=bucket, Key="mine/key.txt")
