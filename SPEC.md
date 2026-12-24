# Mini cloud: v1 spec

A small, AWS-compatible cloud that runs on one Linux machine: object storage, identity and functions.

## Finish line

One acceptance test, using unmodified `boto3` with only the endpoint, region and credentials set:

1. An admin creates a user, a function role, and two buckets, `photos` and `thumbnails`.
2. The admin deploys a Python function and configures `photos` to trigger it on upload.
3. The user uploads an image to `photos`.
4. Within 30 seconds, a thumbnail made by the function appears in `thumbnails`.
5. The user is refused when writing to `thumbnails`, and the function is refused when writing to `photos`.

v1 is done when this passes from a clean checkout, and still passes after the server is restarted between steps 2 and 3.

## Architecture

| Component | Owns |
|---|---|
| **Gateway** | HTTP, request signatures, routing, turning errors into AWS responses |
| **Identity** | Users, access keys, roles, policies, allow/deny decisions |
| **Storage** | Buckets, objects, multipart uploads, notification settings |
| **Functions** | Function code, containers, invocation, logs |
| **Events** | Durable queue between storage and functions, with retries |

- v1 is one process with one public port. Components are separate Python packages, so they can be split out later.
- A component calls another only through that component's public interface. It never reads another's tables or files.
- The gateway authenticates every request and asks identity for a decision before calling a component.
- The gateway routes on the service name in the signature's credential scope: `s3`, `iam` or `lambda`.
- Metadata lives in SQLite. Object data and function code live on the filesystem. Everything sits under one data directory.

## Requirements for every milestone

- **Compatibility:** AWS's documentation and `boto3`'s behaviour are the reference. Any deliberate difference is listed under "Differences from AWS".
- **Errors:** return AWS's error code and HTTP status, so `boto3` raises the usual exception.
- **Authentication:** Signature Version 4 in the `Authorization` header. Reject unsigned requests, bad signatures and clocks more than 15 minutes out.
- **Durability:** an acknowledged write survives killing the process. A failed or interrupted write never leaves a partial object visible.
- **Memory:** object bodies are streamed. Memory use doesn't grow with object size.
- **Paths:** bucket names, keys and function names never become filesystem paths directly.
- **Network:** the server listens on `127.0.0.1` by default. It is not safe to expose to the internet.
- **Logs:** one structured line per request, with a request ID. Never log secrets, signatures or object contents.

## Milestones

Each one starts with acceptance tests, reviewed by a human before implementation begins.

### 1. Object storage

- Create, head, list and delete buckets.
- Put, get, head and delete objects, including content type, content encoding, user metadata and byte ranges.
- DeleteObjects, for up to 1,000 keys at once.
- ListObjectsV2 and the older ListObjects, with prefix, delimiter and pagination.
- One admin access key, supplied by configuration.

**Done when:** objects round-trip byte for byte, including empty objects and keys with spaces, Unicode and `../`. Wrong credentials are refused. Data survives a restart. A 1 GB upload and download stays under 200 MB of server memory.

### 2. Multipart uploads

- Create, upload part, list parts, complete and abort.

**Done when:** `upload_file` and `download_file` work on a 100 MB file with `boto3`'s default settings. An aborted upload leaves nothing on disk.

### 3. Identity

- Create, get, list and delete users, access keys and roles.
- Inline policies on users and roles: `Effect`, `Action` and `Resource`, with `*` wildcards.
- Explicit deny beats allow, and no match means deny.
- The configured admin key remains, for setup only.

**Done when:** a table of policy cases passes, and a deleted access key stops working immediately. A policy containing an unsupported element is rejected, not ignored.

### 4. Functions

- Create, get, list, update the code of, delete and synchronously invoke functions.
- Python handlers deployed as zip files, one container per invocation.
- Limits on time, memory, CPU and process count. Not root, and no access to the host filesystem.
- Temporary credentials for the function's role, and an endpoint setting so `boto3` works inside the handler.
- Containers can reach the gateway but not the internet.

**Done when:** a handler can read a bucket its role allows and not one it doesn't. An infinite loop, a memory hog and a crash each return the right error and leave no container behind.

### 5. Events

- Bucket notifications for `s3:ObjectCreated:*`, with prefix and suffix filters.
- The event is recorded durably with the object write, then delivered at least once.
- Three attempts with increasing delays. After that, the event is kept and marked failed.

**Done when:** the finish line test passes, and an event queued before the server is killed is delivered after it restarts.

## Out of scope for v1

Web console, multiple machines, multiple accounts, HTTPS, presigned URLs, bucket policies and ACLs, versioning, encryption settings, policy conditions, managed policies, function versions and layers, warm containers, and languages other than Python.

An unsupported operation or setting returns an error. It never silently succeeds.

## Differences from AWS

- There is one account, `000000000000`.
- There is one region, `home-1` by default, which is not an AWS region.
- CreateBucket without a location creates the bucket in that region. AWS takes a missing location to mean `us-east-1`.
- A request signed for another region gets AWS's `AuthorizationHeaderMalformed` error without its `Region` element. Given that element, `boto3` silently retries S3 calls with the right region, which would hide the mistake.
- CreateBucket returns `/bucket` as the location. Outside `us-east-1`, AWS returns a URL on `amazonaws.com`.
- A bucket can trigger any function in the account without a separate Lambda permission.

## Facts to build on

Observed from `boto3` 1.45.8 against a plain HTTP endpoint on `localhost`:

- S3 requests use path-style URLs (`/bucket/key`).
- S3 requests send the body's real SHA-256 in `X-Amz-Content-SHA256`, so the signature protects the body. Verify it before acknowledging the write. Over HTTPS, `boto3` can send `UNSIGNED-PAYLOAD` instead.
- After a refusal sent before the body is read, `boto3` reuses the connection unless the response has `Connection: close`, and its next request fails.
- `put_object` sends an `x-amz-checksum-crc32` header by default. Verify it before acknowledging the write.
- `put_object` sends `Expect: 100-continue`.
- `delete_objects` sends `x-amz-checksum-crc32`, not the `Content-MD5` that AWS's documentation asks for. Accept either.
- `bucket.objects.all()` uses ListObjects, and `.delete()` on it uses DeleteObjects.
- IAM uses form-encoded POST requests. Lambda uses REST paths with JSON.

Signature Version 4 needs the original secret key, so access keys can't be stored as hashes. Restrict the data directory to the server's user.

## Decisions made

- **HTTP framework: Starlette on uvicorn.** uvicorn sends `100 Continue` only when the app starts reading the body, so a bad signature can be refused before the upload. Both are small and pure Python, and the ASGI interface lets the server be replaced. Route on `raw_path`, because Starlette's normal path is already decoded.
- **Region: `home-1`, configurable.** There is only one region, so its name should say where it is. `boto3` accepts any name for S3, IAM and Lambda, but clients must set it. `MINICLOUD_REGION` changes it. Requests signed for another region are rejected. Where AWS treats `us-east-1` specially, follow the other regions: re-creating a bucket you own returns 409 `BucketAlreadyOwnedByYou`.

## Decisions still open

Record each one here, with the reason, when it's made.

- Docker or rootless Podman (before milestone 4). Access to the Docker socket is equivalent to root on the host.
