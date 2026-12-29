# Mini cloud

AWS-compatible object storage, functions and PostgreSQL databases, with users and permissions, that run on one Linux machine. You use it with AWS's own tools, such as `boto3`, pointed at your own server, or with [OpenTofu and Terraform](docs/terraform.md). New objects and schedules can trigger functions, and a small [web console](#console) shows what is there. See [SPEC.md](SPEC.md) for the scope and [PROGRESS.md](PROGRESS.md) for what works today.

It is still being built, and must not be exposed to the internet. To run it as a service, back it up and upgrade it, follow the [operations guide](docs/operations.md). The [changelog](CHANGELOG.md) says what each release changes.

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

## Functions

A function is Python code that the server runs when you ask it to, in a container of its own. This is like AWS Lambda.

You need [Podman](https://podman.io/docs/installation) 5 or later, set up to run without root, which is usual when a distribution installs it. Build the image that functions run in, once. It needs the internet:

```bash
uv run python -m minicloud build-runtime
```

This deploys a function that counts the objects in the `photos` bucket from the quickstart, and runs it. Save it as `function.py`, and run it like `example.py`:

```python
import io
import json
import os
import zipfile

import boto3

settings = {
    "endpoint_url": "http://127.0.0.1:9000",
    "region_name": "home-1",
    "aws_access_key_id": os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    "aws_secret_access_key": os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
}
iam = boto3.client("iam", **settings)
functions = boto3.client("lambda", **settings)

# The function may do only what this role allows.
trust = {
    "Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"},
    "Action": "sts:AssumeRole",
}
allow = {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::photos"}
role = iam.create_role(
    RoleName="count-objects",
    AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [trust]}),
)
iam.put_role_policy(
    RoleName="count-objects",
    PolicyName="list-photos",
    PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [allow]}),
)

code = """
import boto3

def handler(event, context):
    s3 = boto3.client("s3")
    return s3.list_objects_v2(Bucket=event["bucket"])["KeyCount"]
"""
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, "w") as archive:
    archive.writestr("main.py", code)
functions.create_function(
    FunctionName="count-objects",
    Runtime="python3.14",
    Role=role["Role"]["Arn"],
    Handler="main.handler",
    Timeout=10,
    Code={"ZipFile": buffer.getvalue()},
)

response = functions.invoke(FunctionName="count-objects", Payload=json.dumps({"bucket": "photos"}))
print(response["Payload"].read().decode())
```

It prints `1`.

- In a function, `boto3` needs no settings. It uses temporary credentials for the function's role, which stop working when the invocation ends.
- A function can reach this server's API and nothing else: not the internet, nor other programs on the machine. Put any packages it needs, other than `boto3`, in the zip file.
- If the handler fails, the response still has status 200. Check whether it has `FunctionError`. With `LogType="Tail"`, it also has the end of the function's log. The [console](#console) shows the same part of the log for recent invocations.
- Each invocation starts a new container, which takes about half a second. Nothing is left in memory or in `/tmp` for the next one.
- `Timeout` is 3 seconds unless you set it, and can be up to 1,800. Your client may give up sooner: `boto3` waits 60 seconds.
- `MemorySize` is 128 MB unless you set it. Files in `/tmp` count towards it, and may have 512 MB in total.
- Someone who may create functions also needs `iam:PassRole` for the function's role. Someone who may update a function's code can do whatever its role allows.
- Environment variables are stored unencrypted, like access keys, and anyone who may use `lambda:GetFunction` can read them.

### Triggers

A bucket can run a function for every new object. AWS calls this event notifications. This makes a copy of everything uploaded to `photos` in a second bucket. Save it as `trigger.py`, and run it like `example.py`:

```python
import io
import json
import os
import zipfile

import boto3

settings = {
    "endpoint_url": "http://127.0.0.1:9000",
    "region_name": "home-1",
    "aws_access_key_id": os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    "aws_secret_access_key": os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
}
s3 = boto3.client("s3", **settings)
iam = boto3.client("iam", **settings)
functions = boto3.client("lambda", **settings)

s3.create_bucket(Bucket="copies")
trust = {
    "Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"},
    "Action": "sts:AssumeRole",
}
allow = [
    {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::photos/*"},
    {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::copies/*"},
]
role = iam.create_role(
    RoleName="copy-photos",
    AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [trust]}),
)
iam.put_role_policy(
    RoleName="copy-photos",
    PolicyName="copy",
    PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": allow}),
)

code = """
from urllib.parse import unquote_plus
import boto3

def handler(event, context):
    s3 = boto3.client("s3")
    for record in event["Records"]:
        bucket = record["s3"]["bucket"]["name"]
        key = unquote_plus(record["s3"]["object"]["key"])
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        s3.put_object(Bucket="copies", Key=key, Body=body)
"""
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, "w") as archive:
    archive.writestr("main.py", code)
function = functions.create_function(
    FunctionName="copy-photos",
    Runtime="python3.14",
    Role=role["Role"]["Arn"],
    Handler="main.handler",
    Timeout=30,
    Code={"ZipFile": buffer.getvalue()},
)
trigger = {"LambdaFunctionArn": function["FunctionArn"], "Events": ["s3:ObjectCreated:*"]}
s3.put_bucket_notification_configuration(
    Bucket="photos", NotificationConfiguration={"LambdaFunctionConfigurations": [trigger]}
)

s3.put_object(Bucket="photos", Key="new photo.txt", Body=b"hello")
s3.get_waiter("object_exists").wait(Bucket="copies", Key="new photo.txt")
print(s3.get_object(Bucket="copies", Key="new photo.txt")["Body"].read().decode())
```

It prints `hello`, a few seconds later.

- The upload doesn't wait for the function. The event is stored together with the object, so it isn't lost if the server stops.
- **The function may run more than once for the same object**, for example after a crash, and events can arrive in any order. As in AWS, write functions so that this does no harm.
- **Don't let a function write to the bucket that triggers it**, unless a filter leaves out what it writes. Otherwise it triggers itself for ever.
- To choose objects by key, add `"Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "images/"}]}}` to the trigger, or a rule named `suffix`, or both. As in AWS, the values and the keys in events are URL-encoded, with `+` for a space, and two triggers of a bucket can't match the same key.
- If the function fails, it is tried again after one minute, and then after two more. After three failures the event is kept, but not tried again. This prints those events, each with the error and the end of the function's log:

```bash
uv run python -m minicloud failed-events --data-dir data
```

### Schedules

A schedule runs a function at a fixed interval or at set times. This is like AWS's EventBridge Scheduler. This runs `count-objects` from [Functions](#functions) every morning at 8:00 in London. Save it as `schedule.py`, and run it like `example.py`:

```python
import json
import os

import boto3

settings = {
    "endpoint_url": "http://127.0.0.1:9000",
    "region_name": "home-1",
    "aws_access_key_id": os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    "aws_secret_access_key": os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
}
iam = boto3.client("iam", **settings)
scheduler = boto3.client("scheduler", **settings)
function = "arn:aws:lambda:home-1:000000000000:function:count-objects"

# The schedule may run only the functions that this role allows.
trust = {
    "Effect": "Allow",
    "Principal": {"Service": "scheduler.amazonaws.com"},
    "Action": "sts:AssumeRole",
}
allow = {"Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": function}
role = iam.create_role(
    RoleName="run-count-objects",
    AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [trust]}),
)
iam.put_role_policy(
    RoleName="run-count-objects",
    PolicyName="invoke",
    PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [allow]}),
)

scheduler.create_schedule(
    Name="count-every-morning",
    ScheduleExpression="cron(0 8 * * ? *)",
    ScheduleExpressionTimezone="Europe/London",
    FlexibleTimeWindow={"Mode": "OFF"},
    Target={
        "Arn": function,
        "RoleArn": role["Role"]["Arn"],
        "Input": json.dumps({"bucket": "photos"}),
    },
)
print(scheduler.get_schedule(Name="count-every-morning")["State"])
```

It prints `ENABLED`.

- There are three kinds of `ScheduleExpression`, and [AWS's guide](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html) describes them all:
  - `rate(5 minutes)` runs at once, and then at that interval. The units are minutes, hours and days.
  - `cron(0 8 ? * MON-FRI *)` runs at set times. The fields are minutes, hours, day of month, month, day of week and year. This isn't the same as in crontab: exactly one of the two days must be `?`, and Sunday is 1.
  - `at(2027-01-31T08:00:00)` runs once, or at once if that time has passed. The schedule stays afterwards, unless you set `ActionAfterCompletion="DELETE"`.
- Times are in UTC unless you set `ScheduleExpressionTimezone`. When the clocks go forward, times that they skip don't run. When they go back, times that happen twice run only the second time. So a schedule that runs every few minutes pauses for that hour: use `rate` or UTC for those.
- **After the server has been down, each schedule that missed any runs makes up for them with one,** as soon as the server is back. If it matters when a run was due, put `<aws.scheduler.scheduled-time>` in `Input`. The function gets the time instead. `<aws.scheduler.schedule-arn>`, `<aws.scheduler.execution-id>` and `<aws.scheduler.attempt-number>` work too.
- Runs are tried up to three times and kept if they fail, like the events of [triggers](#triggers). They can also run more than once.
- Nothing checks that the function exists when you create a schedule. If it doesn't, or the role doesn't allow it, the runs are among the failed events.
- To pause a schedule, call `update_schedule` with `State="DISABLED"`. This replaces every setting, so pass the others again too. Runs that it misses while it is disabled are not made up for, except that of an `at` schedule.
- Deleting or disabling a schedule doesn't stop a run that is already waiting or being retried.
- A run doesn't wait for the one before it to finish. If functions can't run for a long time, for example without Podman, the runs of that time all wait in the queue.
- Someone who may create or update schedules also needs `iam:PassRole` for the schedule's role.

### Limitations

Know these before you rely on functions. "Differences from AWS" in [SPEC.md](SPEC.md) has the full list of where they differ from Lambda.

- **Ten run at once,** unless you set `--max-functions`. Each may use its whole `MemorySize`, so make sure that the machine has enough memory for that many. Above the limit, Invoke returns `TooManyRequestsException`, and events wait their turn. Many waiting events can keep Invoke from getting a turn.
- **Failed events are kept until you retry or delete them** in the [console](#console). Nothing warns you about them.
- **Slow imports always fail.** A function's modules must be imported within 10 seconds, and a longer `Timeout` doesn't help. AWS would try again.
- **At most one CPU, and 256 processes and threads,** whatever the function's memory.
- **Most logs aren't kept.** Only the last 4 KB of each invocation can be had, for a function's last 50 invocations.
- **Only `python3.14`, with the code in the request.** There are no layers, versions or asynchronous invocations.
- **Zip files** can't contain symbolic links, and must be stored or compressed with deflate, as nearly all are.
- **Stopping the server** gives functions that were invoked about 5 seconds to finish. After that they are stopped, and nothing runs them again. Those running for an event are stopped at once, and run again when the server starts.
- **Uploads use memory before they are checked.** Someone who knows the ID of an access key, even without its secret, can make the server hold about 70 MB for each connection. This is one more reason not to expose the port to the internet.
- **Tried on few systems:** Ubuntu 26.04 with Podman 5.7, and Debian 13 with Podman 5.4. Podman 4, which Ubuntu 24.04 has, and SELinux, which Fedora uses, are untested.
- **Not compared with a real AWS account.** Some error codes are a best guess, because AWS's documentation doesn't give them.

## Databases

The server also runs PostgreSQL, managed through part of Amazon RDS's API, or with OpenTofu and Terraform. Each database has a container and a port of its own, and any PostgreSQL client can use it. The [guide to databases](docs/databases.md) shows how.

## Parameters

Settings and secrets for programs, such as API keys, can be kept in the server, through part of Parameter Store's API, or with OpenTofu and Terraform. The [guide to parameters](docs/parameters.md) shows how.

## Images

Container images that you build can be kept in the server too, through part of Amazon ECR's API. Docker and Podman push and pull them. The [guide to images](docs/images.md) shows how.

## Services

The server can keep containers running, such as a web app with its database and a secret, through part of Amazon ECS's API, or with OpenTofu and Terraform. The [guide to services](docs/services.md) shows how, and [another](docs/moving.md) how to move an app from Docker Compose.

## Console

The console is a few plain web pages, on a port of its own. While the server from the quickstart runs, open <http://127.0.0.1:9001/console/>, and sign in with an access key and its secret: the admin's, or those of a user. You can:

- browse buckets, and upload, download and delete objects
- look at users, roles and their policies
- look at functions, and the end of the log of each one's last 50 invocations
- retry or delete failed events, which are those that a function failed to handle three times
- look at services, why their last tasks stopped, and the end of each container's log

Changing users, roles, functions and services needs the API. Uploads can have up to 5 GiB, less a little for the form around them.

A session lasts for 12 hours, or until the server restarts. Deleting the access key ends it too.

Every page needs the same permissions as the API would, and says which one is missing. The API has nothing for logs and failed events, so these need the permissions that Amazon CloudWatch Logs would, on `arn:aws:logs:home-1:000000000000:log-group:/aws/lambda/NAME`:

| To | Action | Resource |
|---|---|---|
| See a function's logs and its failed events | `logs:FilterLogEvents` | The ARN above |
| Retry a failed event | `lambda:InvokeFunction` | The function |
| Delete a failed event | `logs:DeleteLogStream` | The ARN above, followed by `:log-stream:*` |
| See the logs of a service | `logs:FilterLogEvents` | The same, but ending with `/ecs/FAMILY`, for the family of its task definition |

`make docs` turns these documents into a web site in the directory `site`. Start the server with `--docs-dir site` to have it at <http://127.0.0.1:9001/docs/>.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `--data-dir` | Required | Where everything is stored. Only one server can use it at a time |
| `--host` | `127.0.0.1` | Address to listen on. Traffic is not encrypted, so think before changing it |
| `--port` | `9000` | Port for AWS requests |
| `--management-port` | `9001` | Port for the [console](#console), the doc site and the health check, `GET /health` |
| `--docs-dir` | None | Where `make docs` built the doc site. Without it, `/docs/` says how to build it |
| `--min-free-mib` | `1024` | Uploads that would leave less than this many MiB of the disk free are refused, with a 507 `InsufficientStorage` error |
| `--max-functions` | `10` | How many functions may run at once |
| `--max-database-memory` | `2048` | How many MiB of memory all running [databases](docs/databases.md) may have together |
| `--max-service-memory` | `1024` | How many MiB of memory the containers of all [services](docs/services.md) may have together |
| `--retry-delay` | `60` | Seconds to wait after a function first fails to handle an event. The second wait is twice as long |
| `--unused-layer-delay` | `3600` | Seconds after the last push to a repository until layers that no [image](docs/images.md) uses are removed |
| `MINICLOUD_ADMIN_ACCESS_KEY_ID` | Required | The admin's access key |
| `MINICLOUD_ADMIN_SECRET_ACCESS_KEY` | Required | The admin's secret |
| `MINICLOUD_REGION` | `home-1` | The region that clients must use. [OpenTofu and Terraform](docs/terraform.md#choosing-a-region) need the name of a real one |

The names starting with `MINICLOUD_` are environment variables, which keeps the secret out of the list of processes. `python -m minicloud --version` prints the version.

A newer server upgrades the data directory when it starts. After that, older servers can't use it, so [make a backup](docs/operations.md#backing-up) first.

## Supported operations

S3, IAM, Lambda, EventBridge Scheduler, RDS, Parameter Store, ECR and ECS are supported so far. Anything not listed here returns an error, and never silently succeeds.

### S3

| Operations | Notes |
|---|---|
| CreateBucket, HeadBucket, ListBuckets, DeleteBucket | The only ACL is `private` |
| PutObject | With content type, content encoding, user metadata and `If-None-Match: *`. The only storage class is `STANDARD`. Up to 5 GiB |
| GetObject | With a single `Range`, and `If-Match` |
| HeadObject, DeleteObject, DeleteObjects | |
| ListObjectsV2, ListObjects | With prefix, delimiter and pagination |
| CreateMultipartUpload, UploadPart, ListParts, CompleteMultipartUpload, AbortMultipartUpload | `upload_file` and `download_file` use these for large files |
| PutBucketNotificationConfiguration, GetBucketNotificationConfiguration | Only functions, and only for `s3:ObjectCreated:*`. With prefix and suffix filters. Up to 100 for each bucket |
| ListMultipartUploads | With prefix and pagination, but not delimiter |

CRC32 is supported as an additional checksum, and is what `boto3` sends by default. PutObject also checks a SHA-256. "Differences from AWS" in [SPEC.md](SPEC.md#differences-from-aws) lists where the behaviour is deliberately different.

### IAM

| Operations | Notes |
|---|---|
| CreateUser, GetUser, ListUsers, DeleteUser | Delete a user's access keys and policies first |
| CreateAccessKey, ListAccessKeys, DeleteAccessKey | Up to two for each user |
| CreateRole, GetRole, ListRoles, UpdateAssumeRolePolicy, DeleteRole | Only `lambda.amazonaws.com` and `scheduler.amazonaws.com` can be trusted |
| PutUserPolicy, GetUserPolicy, ListUserPolicies, DeleteUserPolicy | Up to 2,048 characters in total for each user |
| PutRolePolicy, GetRolePolicy, ListRolePolicies, DeleteRolePolicy | Up to 10,240 characters in total for each role |
| ListAttachedRolePolicies, ListInstanceProfilesForRole, ListGroupsForUser | Always empty, because there are no managed policies, instance profiles or groups |

### Lambda

| Operations | Notes |
|---|---|
| CreateFunction | For `python3.14`, with a zip file of up to 50 MB in the request, and 250 MB unpacked. With `Handler`, `Role`, `Timeout`, `MemorySize` and `Environment` |
| GetFunction, GetFunctionConfiguration, ListFunctions, DeleteFunction | The code can't be downloaded again |
| UpdateFunctionCode | |
| UpdateFunctionConfiguration | With `Handler`, `Role`, `Timeout`, `MemorySize` and `Environment`. What is left out stays as it is |
| ListVersionsByFunction, GetFunctionCodeSigningConfig | There is only `$LATEST`, and no code signing |
| Invoke | Waits for the result. Up to 6 MB each way |

### EventBridge Scheduler

| Operations | Notes |
|---|---|
| CreateSchedule, UpdateSchedule | Only for functions. With `ScheduleExpression`, `ScheduleExpressionTimezone`, `State`, `Description`, `ActionAfterCompletion`, and the target's `Arn`, `RoleArn` and `Input`. `FlexibleTimeWindow` must be `OFF` |
| GetSchedule, DeleteSchedule | |
| ListSchedules | With name prefix, state and pagination |

The only schedule group is `default`.

### RDS

| Operations | Notes |
|---|---|
| CreateDBInstance | Only for `postgres`, version 18. With `DBInstanceClass`, `AllocatedStorage`, `MasterUsername`, `MasterUserPassword`, `DBName` and `Port` |
| DescribeDBInstances | With pagination, and the filter `dbi-resource-id` |
| ModifyDBInstance | With `MasterUserPassword`, `DBInstanceClass` and `AllocatedStorage`. The last two need `ApplyImmediately` |
| DeleteDBInstance | Needs `SkipFinalSnapshot` |
| StartDBInstance, StopDBInstance, RebootDBInstance | |

### Parameter Store

| Operations | Notes |
|---|---|
| PutParameter | For the types `String` and `SecureString`. With `Overwrite` and `Description` |
| GetParameter, GetParameters | By name or ARN, with `WithDecryption` |
| DescribeParameters | With pagination, and the filter `Name` with `Equals` |
| DeleteParameter | |
| ListTagsForResource | The list is always empty |

### ECR

| Operations | Notes |
|---|---|
| CreateRepository | With `imageTagMutability` and `imageScanningConfiguration`, but only for tags that can move, and no scanning |
| DescribeRepositories, ListImages | With pagination |
| DescribeImages | By tag or digest, or all of them with pagination |
| DeleteRepository | With `force` |
| BatchDeleteImage | |
| GetAuthorizationToken | For `docker login` and `podman login` |
| ListTagsForResource | The list is always empty |

Docker and Podman can push and pull, but not list or delete images. Mounting a layer from another repository isn't supported, so clients send it again.

### ECS

| Operations | Notes |
|---|---|
| CreateCluster, DescribeClusters, ListClusters, DeleteCluster | |
| RegisterTaskDefinition | Only for the network mode `awsvpc`. [SPEC.md](SPEC.md#13-services) lists the settings of containers and volumes |
| DescribeTaskDefinition, ListTaskDefinitions, DeregisterTaskDefinition | |
| CreateService, UpdateService | With one task or none, and a `deploymentConfiguration` of 0% and 100% |
| DescribeServices, ListServices, DeleteService | |
| ListTasks, DescribeTasks, StopTask | Also for the last 10 tasks of each service that have stopped, until the server stops |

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

`make check` runs the formatter, linter, type checker, other static checks and all tests. Some of them need [Podman](https://podman.io/docs/installation), `curl` and the internet. GitHub runs it on every pull request. `make quick` runs only the static checks and most unit tests, in about 2 minutes. The rules for contributing are in [CLAUDE.md](CLAUDE.md).
