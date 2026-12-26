"""The finish line in SPEC.md: an uploaded image becomes a thumbnail."""

from __future__ import annotations

import inspect
import struct
import time
import zlib
from contextlib import ExitStack
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import GetObjectOutputTypeDef

if TYPE_CHECKING:
    from conftest import Installation

WIDTH, HEIGHT = 64, 32
SCALE = 4
RED, BLUE = b"\xff\x00\x00", b"\x00\x00\xff"


def write_png(rows: list[bytes]) -> bytes:
    """A PNG image from rows of RGB pixels, with 3 bytes for each."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", len(rows[0]) // 3, len(rows), 8, 2, 0, 0, 0)
    # Each row starts with its filter. 0 is none.
    pixels = zlib.compress(b"".join(b"\0" + row for row in rows))
    signature = b"\x89PNG\r\n\x1a\n"
    return signature + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def read_png(image: bytes) -> list[bytes]:
    """The rows of an image from write_png()."""
    [width] = struct.unpack(">I", image[16:20])
    start = image.index(b"IDAT") + 4
    pixels = zlib.decompressobj().decompress(image[start:])
    size = 1 + 3 * width
    return [pixels[at + 1 : at + size] for at in range(0, len(pixels), size)]


# Functions have no internet access, so an image library would have to be in the zip file.
PNG_MODULE = f"import struct, zlib\n\n{inspect.getsource(write_png)}\n{inspect.getsource(read_png)}"
THUMBNAIL = f"""
from urllib.parse import unquote_plus
import boto3
from botocore.exceptions import ClientError
import png

def handler(event, context):
    s3 = boto3.client("s3")
    [record] = event["Records"]
    bucket = record["s3"]["bucket"]["name"]
    key = unquote_plus(record["s3"]["object"]["key"])
    rows = png.read_png(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    small = [
        b"".join(row[at:at + 3] for at in range(0, len(row), 3 * {SCALE}))
        for row in rows[::{SCALE}]
    ]
    try:
        s3.put_object(Bucket=bucket, Key="written-by-the-function", Body=b"")
        refusal = "none"
    except ClientError as error:
        refusal = error.response["Error"]["Code"]
    s3.put_object(
        Bucket="thumbnails",
        Key=key,
        Body=png.write_png(small),
        ContentType="image/png",
        Metadata={{"refusal": refusal}},
    )
"""


def picture(width: int, height: int) -> list[bytes]:
    """Red on the left and blue on the right."""
    return [RED * (width // 2) + BLUE * (width // 2)] * height


def wait_for_thumbnail(s3: S3Client, within_seconds: float) -> GetObjectOutputTypeDef:
    deadline = time.monotonic() + within_seconds
    while True:
        try:
            return s3.get_object(Bucket="thumbnails", Key="holiday/beach 1.png")
        except ClientError as error:
            assert error.response["Error"]["Code"] == "NoSuchKey"
            assert time.monotonic() < deadline, "no thumbnail appeared"
            time.sleep(0.1)


@pytest.mark.usefixtures("function_runtime")
@pytest.mark.timeout(120)
@pytest.mark.parametrize("restart", [False, True], ids=["same-server", "restarted"])
def test_uploaded_image_becomes_a_thumbnail(installation: Installation, restart: bool) -> None:
    with ExitStack() as running:
        server = running.enter_context(installation.run())
        # 1. The admin creates a user, a function role and two buckets.
        s3 = server.client()
        s3.create_bucket(Bucket="photos")
        s3.create_bucket(Bucket="thumbnails")
        user = server.create_user()
        # The user may write to `photos` and read both.
        user.set_policy(
            {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::photos/*"},
            {"Effect": "Allow", "Action": ["s3:GetObject", "s3:ListBucket"], "Resource": "*"},
        )
        role = server.create_role(
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::photos/*"},
            {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::thumbnails/*"},
        )
        # 2. The admin deploys the function, and `photos` triggers it.
        function = server.deploy(THUMBNAIL, files={"png.py": PNG_MODULE}, role=role, Timeout=20)
        server.notify("photos", function)

        if restart:
            running.close()
            server = running.enter_context(installation.run())
        photographer = replace(user, server=server).s3()

        # 3. The user uploads an image to `photos`.
        image = write_png(picture(WIDTH, HEIGHT))
        photographer.put_object(Bucket="photos", Key="holiday/beach 1.png", Body=image)

        # 4. Within 30 seconds, a thumbnail made by the function appears in `thumbnails`.
        thumbnail = wait_for_thumbnail(photographer, within_seconds=30)
        assert read_png(thumbnail["Body"].read()) == picture(WIDTH // SCALE, HEIGHT // SCALE)
        assert thumbnail["ContentType"] == "image/png"

        # 5. The user can't write to `thumbnails`, nor the function to `photos`.
        with pytest.raises(ClientError) as caught:
            photographer.put_object(Bucket="thumbnails", Key="mine", Body=b"")
        assert caught.value.response["Error"]["Code"] == "AccessDenied"
        assert thumbnail["Metadata"] == {"refusal": "AccessDenied"}
        photos = server.client().list_objects_v2(Bucket="photos")["Contents"]
        assert [entry["Key"] for entry in photos] == ["holiday/beach 1.png"]
