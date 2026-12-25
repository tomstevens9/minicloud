"""The scripts in README.md do what it says."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conftest import Installation

README = Path(__file__).parents[2] / "README.md"

# The client from the quickstart. Small pages make the script fetch more than one.
PREPARE = """
import boto3

s3 = boto3.client("s3", **{settings!r})
s3.meta.events.register(
    "provide-client-params.s3.ListMultipartUploads",
    lambda params, **_: params.update(MaxUploads=2),
)
"""


def test_cleaning_up_abandoned_uploads(installation: Installation) -> None:
    section = README.read_text().split("## Cleaning up abandoned uploads")[1]
    found = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert found is not None
    # The uploads below have only just been started.
    script = found[1].replace("timedelta(days=1)", "timedelta(0)")
    assert script != found[1]

    # Some of these can't be in an XML response, or sort differently once they are URL-encoded.
    keys = ["a\x01b", "a b", "a!", "a+b", "a%20b", "plain", "plain", "caf\u00e9/\U0001f600", "~"]

    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="photos")
        for key in keys:
            s3.create_multipart_upload(Bucket="photos", Key=key)
        settings = {
            "endpoint_url": server.endpoint_url,
            "region_name": s3.meta.region_name,
            "aws_access_key_id": server.access_key_id,
            "aws_secret_access_key": server.secret_access_key,
        }
        prepare = PREPARE.format(settings=settings)
        subprocess.run([sys.executable, "-c", prepare + script], check=True, timeout=30)

        left = s3.list_multipart_uploads(Bucket="photos", EncodingType="url")
        assert left.get("Uploads", []) == []
