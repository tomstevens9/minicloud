# Mini cloud

AWS-compatible object storage that runs on one Linux machine. You use it with AWS's own tools, such as `boto3`, pointed at your own server. Identity, functions and a web console are planned: see [SPEC.md](SPEC.md) for the scope and [PROGRESS.md](PROGRESS.md) for what works today.

It is still being built. There is no safe way to back up a running server yet, and it must not be exposed to the internet.

## Quickstart

You need Linux and [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs Python 3.12 or later if you don't have it.

Install the dependencies, from the root of this repository:

```bash
make setup
```

Choose an access key and a secret. The server and its clients must use the same ones, so save them in a file that only you can read:

```bash
(umask 077; printf 'export MINICLOUD_ADMIN_ACCESS_KEY_ID=admin\nexport MINICLOUD_ADMIN_SECRET_ACCESS_KEY=%s\n' "$(openssl rand -hex 32)" > .env)
```

Start the server. It keeps everything in `data`, and runs until you press Ctrl+C:

```bash
. ./.env && uv run python -m minicloud --data-dir data
```

In another terminal, save this as `example.py`:

```python
import os

import boto3

s3 = boto3.client(
    "s3",
    endpoint_url="http://127.0.0.1:9000",
    region_name="home-1",
    aws_access_key_id=os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
)

s3.create_bucket(Bucket="photos")
s3.upload_file("README.md", "photos", "documents/readme.md")
for entry in s3.list_objects_v2(Bucket="photos")["Contents"]:
    print(entry["Key"], entry["Size"])
s3.download_file("photos", "documents/readme.md", "copy.md")
```

Then run it:

```bash
. ./.env && uv run python example.py
```

It prints `documents/readme.md` and the file's size, and saves a copy as `copy.md`.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `--data-dir` | Required | Where everything is stored. Only one server can use it at a time |
| `--host` | `127.0.0.1` | Address to listen on. Traffic is not encrypted, so think before changing it |
| `--port` | `9000` | Port to listen on |
| `MINICLOUD_ADMIN_ACCESS_KEY_ID` | Required | The admin's access key |
| `MINICLOUD_ADMIN_SECRET_ACCESS_KEY` | Required | The admin's secret |
| `MINICLOUD_REGION` | `home-1` | The region that clients must use |

The names starting with `MINICLOUD_` are environment variables, which keeps the secret out of the list of processes.

A newer server upgrades the data directory when it starts. After that, older servers can't use it.

## Supported operations

Only S3 is supported so far. Anything not listed here returns an error, and never silently succeeds.

| Operations | Notes |
|---|---|
| CreateBucket, HeadBucket, ListBuckets, DeleteBucket | |
| PutObject | With content type, content encoding and user metadata. Up to 5 GiB |
| GetObject | With a single `Range`, and `If-Match` |
| HeadObject, DeleteObject, DeleteObjects | |
| ListObjectsV2, ListObjects | With prefix, delimiter and pagination |
| CreateMultipartUpload, UploadPart, ListParts, CompleteMultipartUpload, AbortMultipartUpload | `upload_file` and `download_file` use these for large files |
| ListMultipartUploads | With prefix and pagination, but not delimiter |

CRC32 is the only additional checksum supported, and it is what `boto3` sends by default. "Differences from AWS" in [SPEC.md](SPEC.md#differences-from-aws) lists where the behaviour is deliberately different.

## Cleaning up abandoned uploads

If a client stops partway through a large upload, the parts it sent stay on disk. This aborts every upload in a bucket that was started more than a day ago, using the client from the quickstart:

```python
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

position = {}
while True:
    page = s3.list_multipart_uploads(Bucket="photos", EncodingType="url", **position)
    for upload in page.get("Uploads", []):
        if datetime.now(UTC) - upload["Initiated"] > timedelta(days=1):
            s3.abort_multipart_upload(
                Bucket="photos", Key=unquote(upload["Key"]), UploadId=upload["UploadId"]
            )
    if not page["IsTruncated"]:
        break
    position = {
        "KeyMarker": unquote(page["NextKeyMarker"]),
        "UploadIdMarker": page["NextUploadIdMarker"],
    }
```

Keys are URL-encoded in the listing because some characters can't appear in an XML response. `boto3`'s paginator doesn't decode them for this operation, so the loop does it.

## Development

`make check` runs the formatter, linter, type checker, other static checks and all tests. GitHub runs it on every pull request. The rules for contributing are in [CLAUDE.md](CLAUDE.md).
