# Mini cloud

AWS-compatible object storage, with users and permissions, that runs on one Linux machine. You use it with AWS's own tools, such as `boto3`, pointed at your own server. Functions and a web console are planned: see [SPEC.md](SPEC.md) for the scope and [PROGRESS.md](PROGRESS.md) for what works today.

It is still being built, and must not be exposed to the internet. To run it as a service, back it up and upgrade it, follow the [operations guide](docs/operations.md).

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

## Users and permissions

The admin's key may do everything, so keep it for setting things up. Give each person or program a user with only the permissions it needs. This creates a user who can read the `photos` bucket from the quickstart, but not change it. Save it as `reader.py`, and run it like `example.py`:

```python
import json
import os

import boto3

iam = boto3.client(
    "iam",
    endpoint_url="http://127.0.0.1:9000",
    region_name="home-1",
    aws_access_key_id=os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
)

policy = {
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::photos"},
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::photos/*"},
    ],
}
iam.create_user(UserName="reader")
iam.put_user_policy(UserName="reader", PolicyName="read-photos", PolicyDocument=json.dumps(policy))
key = iam.create_access_key(UserName="reader")["AccessKey"]
print(key["AccessKeyId"], key["SecretAccessKey"])
```

It prints the user's access key and secret. The secret can't be shown again. Changes to policies and keys take effect immediately.

- A new user has no permissions. A request is allowed if some statement allows it and none denies it.
- `*` matches any text and `?` any one character, in actions and in ARNs.
- Policies can contain `Version`, `Statement`, `Sid`, `Effect`, `Action` and `Resource`. One with anything else, such as `Condition`, is refused.
- Check the spelling of each `Action`. As in AWS, a policy with one that doesn't exist is stored but that action matches nothing, so a misspelt `Deny` has no effect. Some differ from the operation's name: DeleteObjects needs `s3:DeleteObject`, and ListObjectsV2 needs `s3:ListBucket`. The [list of S3 actions](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html) has them all.
- Someone who may read objects but not list the bucket gets "access denied" for an object that doesn't exist.
- Access keys are stored unencrypted, because checking signatures needs the secret. Only the server's user can read the data directory and its backups. Keep it that way for any copies.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `--data-dir` | Required | Where everything is stored. Only one server can use it at a time |
| `--host` | `127.0.0.1` | Address to listen on. Traffic is not encrypted, so think before changing it |
| `--port` | `9000` | Port for AWS requests |
| `--management-port` | `9001` | Port for the health check, `GET /health` |
| `--min-free-mib` | `1024` | Uploads that would leave less than this many MiB of the disk free are refused, with a 507 `InsufficientStorage` error |
| `MINICLOUD_ADMIN_ACCESS_KEY_ID` | Required | The admin's access key |
| `MINICLOUD_ADMIN_SECRET_ACCESS_KEY` | Required | The admin's secret |
| `MINICLOUD_REGION` | `home-1` | The region that clients must use |

The names starting with `MINICLOUD_` are environment variables, which keeps the secret out of the list of processes.

A newer server upgrades the data directory when it starts. After that, older servers can't use it, so [make a backup](docs/operations.md#backing-up) first.

## Supported operations

S3 and IAM are supported so far. Anything not listed here returns an error, and never silently succeeds.

### S3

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

### IAM

| Operations | Notes |
|---|---|
| CreateUser, GetUser, ListUsers, DeleteUser | Delete a user's access keys and policies first |
| CreateAccessKey, ListAccessKeys, DeleteAccessKey | Up to two for each user |
| CreateRole, GetRole, ListRoles, DeleteRole | Only `lambda.amazonaws.com` can be trusted. Nothing can use a role until functions are supported |
| PutUserPolicy, GetUserPolicy, ListUserPolicies, DeleteUserPolicy | Up to 2,048 characters in total for each user |
| PutRolePolicy, GetRolePolicy, ListRolePolicies, DeleteRolePolicy | Up to 10,240 characters in total for each role |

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

`make check` runs the formatter, linter, type checker, other static checks and all tests. Some of them need [Podman](https://podman.io/docs/installation) and the internet. GitHub runs it on every pull request. The rules for contributing are in [CLAUDE.md](CLAUDE.md).
