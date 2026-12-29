"""Starts a real minicloud server and points unmodified boto3 clients at it.

The server is launched the way a user would launch it, so this file defines the command line
the implementation has to provide:

    python -m minicloud --data-dir DIR --port PORT --management-port PORT [--min-free-mib MIB]
        [--max-functions COUNT] [--retry-delay SECONDS] [--docs-dir DIR]
        [--max-database-memory MIB] [--unused-layer-delay SECONDS] [--max-service-memory MIB]

The admin key comes from MINICLOUD_ADMIN_ACCESS_KEY_ID and MINICLOUD_ADMIN_SECRET_ACCESS_KEY.
Environment variables keep the secret out of the process list. MINICLOUD_REGION optionally
replaces the default region.

Functions also need Podman, and an image that this command builds once for each user of the machine:

    python -m minicloud build-runtime

The same command builds the image that databases run in. Each running database has a container with
the label `minicloud.database`, set to the instance's name.

Every container that runs a function has the label `minicloud.function`, set to the function's
name. The tests use it to check that none are left behind.

Events that have failed for the last time are kept. This command lists them, whether or not a
server is running, as one JSON object on each line with at least `function`, `attempts` and
`event`, which is what the function was given:

    python -m minicloud failed-events --data-dir DIR

The management port also serves the console, and the doc site if --docs-dir names a directory that
`make docs` has built. Tests of the console use Chromium, in a container with the same version of
Playwright as this environment. They find things as a person does, by their labels and roles, so
these are part of the contract:

    /console/                      The buckets, or the sign-in page
    /console/buckets/              A link to each bucket
    /console/buckets/NAME/         A table row for each folder and object, up to 100 on a page
    /console/users/                A link to each user, and the same for /console/roles/
    /console/users/NAME/           Access key IDs and policies. /console/roles/NAME/ is similar
    /console/functions/            A link to each function
    /console/functions/NAME/       Settings, and a table row for each recent invocation
    /console/failed-events/        A table row for each event
    /docs/                         The doc site

- Signed out, every console page is the sign-in page: the fields "Access key ID" and "Secret access
  key", and the button "Sign in".
- Signed in, every page has the links "Buckets", "Users", "Roles", "Functions", "Failed events" and
  "Documentation", and the button "Sign out". Its main heading says what it is about.
- Lists that don't fit on one page have the link "Next page".
- A page about something that went wrong has an element with the role "alert".
- A bucket's page has the file input "File" and the button "Upload".
- The rows of objects and failed events have the button "Delete". It leads to a page with the
  button "Delete" and the link "Cancel". Rows of failed events also have the button "Retry".
"""

from __future__ import annotations

import base64
import fcntl
import io
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from importlib.metadata import version
from ipaddress import IPv4Address
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, unquote_plus

import boto3
import psycopg
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_ecr import ECRClient
from mypy_boto3_ecs import ECSClient
from mypy_boto3_iam import IAMClient
from mypy_boto3_lambda import LambdaClient
from mypy_boto3_rds import RDSClient
from mypy_boto3_s3 import S3Client
from mypy_boto3_scheduler import EventBridgeSchedulerClient
from mypy_boto3_ssm import SSMClient
from playwright.sync_api import Browser, Locator, Page, Response, expect, sync_playwright

HOST = "127.0.0.1"
# The server's default region. See "Decisions made" in SPEC.md.
REGION = "home-1"
ADMIN_ACCESS_KEY_ID = "AKIAMINICLOUDADMIN00"
ADMIN_SECRET_ACCESS_KEY = "minicloud-acceptance-test-secret-key"

TRUST_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ],
}

SCHEDULER_TRUST_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": "scheduler.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ],
}

# A function calls wait() to tell the test that it has started, and to wait for its permission to
# continue. They talk through objects in a bucket, because a function can reach nothing else.
WAITING_MODULE = """
import json, time
import boto3
from botocore.exceptions import ClientError

def wait(event, message=None):
    s3 = boto3.client("s3")
    bucket, id = event["bucket"], event["id"]
    s3.put_object(Bucket=bucket, Key=f"{id}/started", Body=json.dumps(message))
    for _ in range(300):
        try:
            s3.get_object(Bucket=bucket, Key=f"{id}/continue")
            return
        except ClientError:
            time.sleep(0.1)
    raise TimeoutError("the test did not let the function continue")
"""
WAITING = """
import waiting

def handler(event, context):
    waiting.wait(event)
    return "finished"
"""

# A function for events calls record() to tell the test what it was given. It returns how many
# invocations have been recorded in the bucket, including this one.
RECORDING_MODULE = """
import json, os, time, uuid
import boto3

def record(event, note=None):
    s3 = boto3.client("s3")
    now = time.time()
    body = json.dumps({"event": event, "time": now, "note": note})
    # The keys sort by time.
    key = f"records/{now:020.6f}-{uuid.uuid4().hex}"
    s3.put_object(Bucket=os.environ["RECORDS"], Key=key, Body=body)
    return s3.list_objects_v2(Bucket=os.environ["RECORDS"], Prefix="records/")["KeyCount"]
"""
RECORDING = """
import recording

def handler(event, context):
    recording.record(event)
"""

BROWSER_CONTAINERFILE = f"""
FROM docker.io/library/python:3.14-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \\
    && pip install --no-cache-dir playwright=={version("playwright")} \\
    && playwright install --with-deps --only-shell chromium \\
    && rm -rf /var/lib/apt/lists/*
"""

START_TIMEOUT_SECONDS = 15
STOP_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Server:
    endpoint_url: str
    management_url: str
    process_id: int
    data_dir: Path
    log_path: Path
    access_key_id: str = ADMIN_ACCESS_KEY_ID
    secret_access_key: str = ADMIN_SECRET_ACCESS_KEY

    def client(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> S3Client:
        """A new boto3 client with only the endpoint, region and credentials set."""
        return boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def iam(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> IAMClient:
        """The same as client(), but for IAM."""
        return boto3.client(
            "iam",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def functions(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> LambdaClient:
        """The same as client(), but for Lambda."""
        return boto3.client(
            "lambda",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def scheduler(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> EventBridgeSchedulerClient:
        """The same as client(), but for EventBridge Scheduler."""
        return boto3.client(
            "scheduler",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def rds(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> RDSClient:
        """The same as client(), but for RDS."""
        return boto3.client(
            "rds",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def ssm(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> SSMClient:
        """The same as client(), but for Parameter Store."""
        return boto3.client(
            "ssm",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def ecr(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> ECRClient:
        """The same as client(), but for the image registry."""
        return boto3.client(
            "ecr",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def ecs(
        self,
        *,
        region: str = REGION,
        access_key_id: str = ADMIN_ACCESS_KEY_ID,
        secret_access_key: str = ADMIN_SECRET_ACCESS_KEY,
    ) -> ECSClient:
        """The same as client(), but for services."""
        return boto3.client(
            "ecs",
            endpoint_url=self.endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )

    def create_repository(self) -> str:
        """The name of a new, empty repository."""
        name = f"test/{uuid.uuid4().hex}"
        self.ecr().create_repository(repositoryName=name)
        return name

    def create_database(self, *, wait: bool = True, **settings: Any) -> Database:
        """A new PostgreSQL instance on a free port, which is available unless told not to wait.

        `settings` are more parameters for CreateDBInstance.
        """
        password = secrets.token_hex(16)
        port, _ = _free_ports()
        given: Any = {
            "DBInstanceIdentifier": f"db-{uuid.uuid4().hex}",
            "DBInstanceClass": "db.t4g.micro",
            "Engine": "postgres",
            "AllocatedStorage": 20,
            "MasterUsername": "master",
            "MasterUserPassword": password,
            "Port": port,
            **settings,
        }
        self.rds().create_db_instance(**given)
        name, password = given["DBInstanceIdentifier"], given["MasterUserPassword"]
        database = Database(self, name, given["Port"], given["MasterUsername"], password)
        if wait:
            database.wait_for("available")
        return database

    def create_role(
        self,
        *statements: Mapping[str, object],
        trust: Mapping[str, object] = MappingProxyType(TRUST_POLICY),
    ) -> str:
        """The name of a new role, which allows only what the statements do.

        It is for functions, unless `trust` is another trust policy.
        """
        name = f"role-{uuid.uuid4().hex}"
        self.iam().create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(dict(trust)))
        if statements:
            document = {"Version": "2012-10-17", "Statement": statements}
            self.iam().put_role_policy(
                RoleName=name, PolicyName="policy", PolicyDocument=json.dumps(document)
            )
        return name

    def create_scheduler_role(self, function: str = "*") -> str:
        """The name of a new role that lets a schedule invoke the function, or any function."""
        invoke = {
            "Effect": "Allow",
            "Action": "lambda:InvokeFunction",
            "Resource": function_arn(function),
        }
        return self.create_role(invoke, trust=SCHEDULER_TRUST_POLICY)

    def schedule(
        self, function: Function, expression: str, event: object = None, **settings: Any
    ) -> str:
        """The name of a new schedule that gives the function `event`.

        It has a role of its own. `settings` are more parameters for CreateSchedule.
        """
        name = f"schedule-{uuid.uuid4().hex}"
        self.scheduler().create_schedule(
            Name=name,
            ScheduleExpression=expression,
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": function_arn(function.name),
                "RoleArn": role_arn(self.create_scheduler_role(function.name)),
                "Input": json.dumps(event),
            },
            **settings,
        )
        return name

    def deploy(
        self,
        source: str,
        *statements: Mapping[str, object],
        files: Mapping[str, str] = MappingProxyType({}),
        role: str | None = None,
        **settings: Any,
    ) -> Function:
        """A new function whose handler is `handler` in `source`, with a role of its own
        unless `role` names another.

        `files` go in the zip file too, and `settings` are more parameters for CreateFunction.
        """
        name = f"function-{uuid.uuid4().hex}"
        role = role or self.create_role(*statements)
        self.functions().create_function(
            FunctionName=name,
            Runtime="python3.14",
            Role=role_arn(role),
            Code={"ZipFile": zip_files({"main.py": source, **files})},
            **{"Handler": "main.handler", **settings},
        )
        return Function(self, name, role)

    def deploy_waiting(self, bucket: str, source: str = WAITING, **settings: Any) -> Function:
        """A function for Function.start(), which waits in the middle of an invocation."""
        access = {
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:PutObject"],
            "Resource": f"arn:aws:s3:::{bucket}/*",
        }
        settings = {"Timeout": 40, **settings}
        return self.deploy(source, access, files={"waiting.py": WAITING_MODULE}, **settings)

    def deploy_recording(self, records: str, source: str = RECORDING, **settings: Any) -> Function:
        """A function that stores every event it is given in the bucket `records`."""
        statements: list[Mapping[str, object]] = [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:PutObject"],
                "Resource": f"arn:aws:s3:::{records}/*",
            },
            {
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": f"arn:aws:s3:::{records}",
            },
        ]
        settings = {
            "Timeout": 40,
            "Environment": {"Variables": {"RECORDS": records}},
            **settings,
        }
        return self.deploy(
            source, *statements, files={"recording.py": RECORDING_MODULE}, **settings
        )

    def notify(self, bucket: str, function: Function, **filters: str) -> None:
        """Make every new object in the bucket trigger the function, and nothing else.

        `filters` may have a `prefix` and a `suffix`, which must be URL-encoded.
        """
        rules = [{"Name": name, "Value": value} for name, value in filters.items()]
        configuration: Any = {
            "LambdaFunctionArn": function_arn(function.name),
            "Events": ["s3:ObjectCreated:*"],
        }
        if rules:
            configuration["Filter"] = {"Key": {"FilterRules": rules}}
        self.client().put_bucket_notification_configuration(
            Bucket=bucket,
            NotificationConfiguration={"LambdaFunctionConfigurations": [configuration]},
        )

    def records(self, bucket: str) -> list[Record]:
        """What functions from deploy_recording() have stored, oldest first."""
        s3 = self.client()
        listing = s3.list_objects_v2(Bucket=bucket, Prefix="records/")
        found = []
        for entry in listing.get("Contents", []):
            stored = json.loads(s3.get_object(Bucket=bucket, Key=entry["Key"])["Body"].read())
            found.append(Record(stored["event"], stored["time"], stored["note"]))
        return found

    def wait_for_records(self, bucket: str, count: int, within_seconds: float = 30) -> list[Record]:
        """Wait until there are at least `count`. There may be more, as an event can be repeated."""
        deadline = time.monotonic() + within_seconds
        while len(found := self.records(bucket)) < count:
            if time.monotonic() > deadline:
                pytest.fail(f"{len(found)} of {count} invocations in {within_seconds} seconds")
            time.sleep(0.1)
        return found

    def create_user(self, name: str | None = None) -> User:
        """A new user with one access key and no permissions."""
        admin = self.iam()
        name = name or f"user-{uuid.uuid4().hex}"
        admin.create_user(UserName=name)
        key = admin.create_access_key(UserName=name)["AccessKey"]
        return User(self, name, key["AccessKeyId"], key["SecretAccessKey"])

    def kill(self) -> None:
        """Stop the server at once, with no chance to clean up."""
        os.kill(self.process_id, signal.SIGKILL)


@dataclass(frozen=True)
class User:
    """An IAM user, with an access key of its own."""

    server: Server
    name: str
    access_key_id: str
    secret_access_key: str

    def s3(self) -> S3Client:
        return self.server.client(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def iam(self) -> IAMClient:
        return self.server.iam(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def functions(self) -> LambdaClient:
        return self.server.functions(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def scheduler(self) -> EventBridgeSchedulerClient:
        return self.server.scheduler(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def rds(self) -> RDSClient:
        return self.server.rds(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def ssm(self) -> SSMClient:
        return self.server.ssm(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def ecr(self) -> ECRClient:
        return self.server.ecr(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def ecs(self) -> ECSClient:
        return self.server.ecs(
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key
        )

    def set_policy(self, *statements: Mapping[str, object], name: str = "policy") -> None:
        """Create or replace one of the user's inline policies."""
        document = {"Version": "2012-10-17", "Statement": statements}
        self.server.iam().put_user_policy(
            UserName=self.name, PolicyName=name, PolicyDocument=json.dumps(document)
        )


@dataclass(frozen=True)
class Record:
    """One invocation of a function from Server.deploy_recording()."""

    event: Any
    time: float
    """When the function was running, in seconds since 1970."""
    note: Any

    @property
    def key(self) -> str:
        """The key of the object that the event is about."""
        [entry] = self.event["Records"]
        return unquote_plus(entry["s3"]["object"]["key"])


@dataclass(frozen=True)
class Outcome:
    """What an invocation returned."""

    payload: Any
    failed: bool
    log: str
    """The last 4 KB of what the function wrote."""
    request_id: str


@dataclass(frozen=True)
class Function:
    server: Server
    name: str
    role: str

    def invoke(self, event: object = None) -> Outcome:
        response = self.server.functions().invoke(
            FunctionName=self.name, Payload=json.dumps(event), LogType="Tail"
        )
        assert response["StatusCode"] == 200
        return Outcome(
            json.loads(response["Payload"].read()),
            "FunctionError" in response,
            base64.b64decode(response["LogResult"]).decode(),
            response["ResponseMetadata"]["RequestId"],
        )

    def update(self, source: str, files: Mapping[str, str] = MappingProxyType({})) -> None:
        """Replace the function's code."""
        self.server.functions().update_function_code(
            FunctionName=self.name, ZipFile=zip_files({"main.py": source, **files})
        )

    def result(self, event: object = None) -> Any:
        """What the handler returned. It must not fail."""
        outcome = self.invoke(event)
        assert not outcome.failed, f"{outcome.payload}\n{outcome.log}"
        return outcome.payload

    def error(self, event: object = None) -> Any:
        """The error that the invocation ended with. It must fail."""
        outcome = self.invoke(event)
        assert outcome.failed, outcome.payload
        return outcome.payload

    @contextmanager
    def start(self, bucket: str) -> Iterator[Invocation]:
        """Invoke a function from deploy_waiting(), and continue once it is waiting."""
        event = {"bucket": bucket, "id": uuid.uuid4().hex}
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(self.invoke, event)
            yield Invocation(self, event, future, _wait_for_object(self.server, event, future))

    def containers(self) -> list[str]:
        """The IDs of this function's containers, including stopped ones."""
        listing = run_podman(
            "ps", "--all", "--quiet", "--filter", f"label=minicloud.function={self.name}"
        )
        return listing.split()

    def assert_no_containers(self, within_seconds: float = 5) -> None:
        """Removing a container may take a moment longer than answering the request."""
        deadline = time.monotonic() + within_seconds
        while self.containers():
            assert time.monotonic() < deadline, "a container was left behind"
            time.sleep(0.1)


@dataclass(frozen=True)
class Database:
    """A PostgreSQL instance."""

    server: Server
    name: str
    port: int
    user: str
    password: str

    def on(self, server: Server) -> Database:
        """The same instance, once another server runs on its data."""
        return replace(self, server=server)

    def describe(self) -> Any:
        [found] = self.server.rds().describe_db_instances(DBInstanceIdentifier=self.name)[
            "DBInstances"
        ]
        return found

    def wait_for(self, status: str, within_seconds: float = 45) -> None:
        """boto3's waiters ask only every 30 seconds."""
        deadline = time.monotonic() + within_seconds
        while (current := self.describe()["DBInstanceStatus"]) != status:
            assert current != "failed", self.server.log_path.read_text()[-3000:]
            assert time.monotonic() < deadline, f"it is still {current}, not {status}"
            time.sleep(0.1)

    def connect(self, **settings: Any) -> psycopg.Connection:
        """A connection to the database `postgres` as the master user, without transactions."""
        given: Any = {
            "host": HOST,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "dbname": "postgres",
            "autocommit": True,
            "connect_timeout": 10,
            **settings,
        }
        return psycopg.connect(**given)

    def query(self, statement: str, **settings: Any) -> list[Any]:
        """The rows that a statement returns, on a connection of its own."""
        with self.connect(**settings) as connection:
            cursor = connection.execute(statement.encode())
            return cursor.fetchall() if cursor.description else []

    def delete(self) -> None:
        """Delete it, and wait until it has gone."""
        rds = self.server.rds()
        rds.delete_db_instance(DBInstanceIdentifier=self.name, SkipFinalSnapshot=True)
        deadline = time.monotonic() + 45
        while True:
            try:
                self.describe()
            except rds.exceptions.DBInstanceNotFoundFault:
                return
            assert time.monotonic() < deadline, "it was not deleted"
            time.sleep(0.1)

    def containers(self) -> list[str]:
        """The IDs of its containers, including stopped ones."""
        label = f"label=minicloud.database={self.name}"
        return run_podman("ps", "--all", "--quiet", "--filter", label).split()


@dataclass(frozen=True)
class Invocation:
    """An invocation of a function that is waiting until the test lets it continue."""

    function: Function
    event: Mapping[str, str]
    future: Future[Outcome]
    message: Any
    """What the function passed to wait()."""

    def finish(self) -> Outcome:
        """Let the function continue, and return what it returned."""
        s3 = self.function.server.client()
        s3.put_object(Bucket=self.event["bucket"], Key=f"{self.event['id']}/continue", Body=b"")
        return self.future.result()


@dataclass(frozen=True)
class Console:
    """The console in a browser of its own, which shares no cookies with any other."""

    server: Server
    page: Page

    def open(self, *path: str) -> Response:
        """Go to a page of the console, such as `open("buckets", name)`."""
        parts = "".join(f"{quote(part, safe='')}/" for part in path)
        response = self.page.goto(f"{self.server.management_url}/console/{parts}")
        assert response
        return response

    def sign_in(self, user: User | None = None) -> None:
        """Sign in as the user, or as the admin."""
        self.open()
        self.submit_key(
            user.access_key_id if user else ADMIN_ACCESS_KEY_ID,
            user.secret_access_key if user else ADMIN_SECRET_ACCESS_KEY,
        )
        expect(self.page.get_by_role("button", name="Sign out")).to_be_visible()

    def submit_key(self, access_key_id: str, secret_access_key: str) -> None:
        """Fill in the sign-in page, whether or not that will work."""
        self.page.get_by_label("Access key ID").fill(access_key_id)
        self.page.get_by_label("Secret access key").fill(secret_access_key)
        self.page.get_by_role("button", name="Sign in").click()

    def expect_signed_out(self) -> None:
        expect(self.page.get_by_role("button", name="Sign in")).to_be_visible()
        expect(self.page.get_by_role("button", name="Sign out")).to_have_count(0)

    def expect_refusal(self, action: str) -> None:
        """The page says that the person needs permission for the action."""
        expect(self.page.get_by_role("alert")).to_contain_text(action)

    def link(self, name: str) -> Locator:
        return self.page.get_by_role("link", name=name, exact=True)

    def button(self, name: str) -> Locator:
        return self.page.get_by_role("button", name=name, exact=True)

    def row(self, text: str) -> Locator:
        """The table row that has this text, which may be only part of it."""
        return self.page.get_by_role("row").filter(has_text=text)

    def delete(self, text: str) -> None:
        """Delete what is in the row with this text, and confirm it."""
        self.row(text).get_by_role("button", name="Delete").click()
        # The page that asks has only this one.
        expect(self.link("Cancel")).to_be_visible()
        self.button("Delete").click()

    def upload(self, name: str, body: bytes, content_type: str = "text/plain") -> None:
        """Upload a file to the bucket or folder that the page shows."""
        self.page.get_by_label("File", exact=True).set_input_files(
            {"name": name, "mimeType": content_type, "buffer": body}
        )
        self.button("Upload").click()

    def download(self, name: str) -> bytes:
        """What the browser saves after a click on the object's link."""
        with self.page.expect_download() as caught:
            self.link(name).click()
        with tempfile.TemporaryDirectory() as folder:
            # The browser runs in a container, so its own copy can't be read directly.
            path = Path(folder) / "download"
            caught.value.save_as(path)
            return path.read_bytes()


@dataclass(frozen=True)
class Installation:
    """A data directory that outlives the servers started on it."""

    data_dir: Path
    log_path: Path

    def run(
        self,
        *,
        region: str | None = None,
        min_free_mib: int | None = None,
        max_functions: int | None = None,
        retry_delay: int | None = None,
        docs_dir: Path | None = None,
        max_database_memory: int | None = None,
        unused_layer_delay: int | None = None,
        max_service_memory: int | None = None,
        everywhere: bool = False,
    ) -> AbstractContextManager[Server]:
        """Start a server on this data directory, and stop it when the block ends.

        It refuses uploads that would leave less than `min_free_mib` free on the disk, and runs up
        to `max_functions` functions at once. The second attempt to deliver an event comes
        `retry_delay` seconds after the first fails, and the third after twice as long again. The
        doc site is in `docs_dir`. Running databases may have `max_database_memory` MiB in total.
        Layers that no image uses are removed `unused_layer_delay` seconds after the last push.
        The containers of running services may have `max_service_memory` MiB in total. With
        `everywhere`, the server listens on every address of the machine, not only on 127.0.0.1.
        """
        settings = {} if region is None else {"MINICLOUD_REGION": region}
        options = {
            "--min-free-mib": min_free_mib,
            "--max-functions": max_functions,
            "--retry-delay": retry_delay,
            "--docs-dir": docs_dir,
            "--max-database-memory": max_database_memory,
            "--unused-layer-delay": unused_layer_delay,
            "--max-service-memory": max_service_memory,
            "--host": IPv4Address(0) if everywhere else None,
        }
        arguments = []
        for name, value in options.items():
            if value is not None:
                arguments += [name, str(value)]
        return _run_server(self.data_dir, self.log_path, settings, arguments)

    def failed_events(self) -> list[Any]:
        """The events that have failed for the last time."""
        command = [sys.executable, "-m", "minicloud", "failed-events"]
        result = subprocess.run(
            [*command, "--data-dir", str(self.data_dir)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    def wait_for_failed_event(self, within_seconds: float = 30) -> Any:
        """Wait until an event has failed for the last time. There must be only one."""
        deadline = time.monotonic() + within_seconds
        while not (found := self.failed_events()):
            assert time.monotonic() < deadline, "no event was marked failed"
            time.sleep(0.2)
        [event] = found
        return event


def role_arn(name: str) -> str:
    return f"arn:aws:iam::000000000000:role/{name}"


def function_arn(name: str) -> str:
    return f"arn:aws:lambda:{REGION}:000000000000:function:{name}"


def zip_files(files: Mapping[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
    return buffer.getvalue()


def run_podman(*arguments: str) -> str:
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    result = subprocess.run([program, *arguments], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _wait_for_object(server: Server, event: Mapping[str, str], future: Future[Outcome]) -> Any:
    """Wait until the function has started, and return its message."""
    s3 = server.client()
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if future.done():
            pytest.fail(f"the function ended before it could wait: {future.result()}")
        try:
            got = s3.get_object(Bucket=event["bucket"], Key=f"{event['id']}/started")
            return json.loads(got["Body"].read())
        except ClientError:
            time.sleep(0.05)
    pytest.fail("the function did not start")


def _free_ports() -> tuple[int, int]:
    # Both are held at once, so that they are different.
    with socket.socket() as first, socket.socket() as second:
        first.bind((HOST, 0))
        second.bind((HOST, 0))
        return first.getsockname()[1], second.getsockname()[1]


def _wait_until_listening(process: subprocess.Popen[bytes], port: int, log_path: Path) -> None:
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(
                f"minicloud exited with status {process.returncode} before accepting "
                f"connections. Its output:\n{log_path.read_text()}",
                pytrace=False,
            )
        try:
            with socket.create_connection((HOST, port), timeout=1):
                return
        except OSError:
            time.sleep(0.05)
    pytest.fail(
        f"minicloud did not accept connections on port {port} within "
        f"{START_TIMEOUT_SECONDS} seconds. Its output:\n{log_path.read_text()}",
        pytrace=False,
    )


@contextmanager
def _run_server(
    data_dir: Path,
    log_path: Path,
    settings: Mapping[str, str] = MappingProxyType({}),
    arguments: Sequence[str] = (),
) -> Iterator[Server]:
    port, management_port = _free_ports()
    command = [sys.executable, "-m", "minicloud", "--data-dir", str(data_dir)]
    command += ["--port", str(port), "--management-port", str(management_port), *arguments]
    env = os.environ | {
        "MINICLOUD_ADMIN_ACCESS_KEY_ID": ADMIN_ACCESS_KEY_ID,
        "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": ADMIN_SECRET_ACCESS_KEY,
        **settings,
    }
    with log_path.open("ab") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        _wait_until_listening(process, port, log_path)
        _wait_until_listening(process, management_port, log_path)
        yield Server(
            f"http://{HOST}:{port}",
            f"http://{HOST}:{management_port}",
            process.pid,
            data_dir,
            log_path,
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


# By the name of the file. `make test` runs several workers, each with a server of its own. Tests of
# one group run one after the other in the same worker, because they share something that is
# expensive to start, or because two of them at once need too much memory. The others go to
# whichever worker is free.
GROUPS = {
    # A container that runs systemd.
    "test_installation": "machines",
    "test_deployment_scripts": "machines",
    "test_function_installation": "machines",
    "test_database_installation": "machines",
    "test_service_installation": "machines",
    # Chromium.
    "test_console": "browser",
    "test_console_buckets": "browser",
    "test_console_functions": "browser",
    "test_console_services": "browser",
    "test_doc_site": "browser",
    # Docker in a container.
    "test_image_tools": "docker",
    # Each has a server with databases of its own.
    "test_databases": "databases",
    "test_database_use": "database use",
    "test_database_durability": "database durability",
    "test_terraform": "terraform",
}


# Most of these look at how much of the disk is free, and other tests change that. One compares how
# long containers take to start. `make test` runs them before the others, with nothing beside them.
ALONE = {
    "test_object_that_would_not_fit_is_refused",
    "test_program_that_always_fails_is_started_ever_more_slowly",
    "test_push_without_enough_space",
    "test_simultaneous_uploads_do_not_fill_the_disk_together",
    "test_space_runs_out_during_an_upload",
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.name.split("[")[0] in ALONE:
            item.add_marker(pytest.mark.alone)
        group = GROUPS.get(Path(item.path).stem)
        # The provider spends minutes waiting in these, while others can run.
        if group == "terraform" and item.name.startswith(
            ("test_databases[", "test_services[", "test_moving_an_app_in[")
        ):
            group = "terraform waits"
        if group:
            item.add_marker(pytest.mark.xdist_group(group))


@pytest.fixture(scope="session", autouse=True)
def _ignore_developer_aws_config() -> Iterator[None]:
    """Stop AWS settings on the developer's machine from changing how boto3 behaves."""
    with pytest.MonkeyPatch.context() as patch:
        for name in list(os.environ):
            if name.startswith("AWS_"):
                patch.delenv(name)
        patch.setenv("AWS_CONFIG_FILE", os.devnull)
        patch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
        yield


@pytest.fixture(scope="session")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    """One server with an empty data directory, shared by the whole test run."""
    root = tmp_path_factory.mktemp("minicloud")
    data_dir = root / "data"
    data_dir.mkdir()
    with _run_server(data_dir, root / "server.log") as running:
        yield running


@pytest.fixture(scope="session")
def s3(server: Server) -> S3Client:
    """A boto3 client with only the endpoint, region and credentials set."""
    return boto3.client(
        "s3",
        endpoint_url=server.endpoint_url,
        region_name=REGION,
        aws_access_key_id=ADMIN_ACCESS_KEY_ID,
        aws_secret_access_key=ADMIN_SECRET_ACCESS_KEY,
    )


@pytest.fixture(scope="session")
def iam(server: Server) -> IAMClient:
    """A boto3 client for IAM, signed in as the admin."""
    return server.iam()


@pytest.fixture(scope="session")
def functions(server: Server, function_runtime: None) -> LambdaClient:
    """A boto3 client for Lambda, signed in as the admin."""
    return server.functions()


@pytest.fixture(scope="session")
def scheduler(server: Server) -> EventBridgeSchedulerClient:
    """A boto3 client for EventBridge Scheduler, signed in as the admin."""
    return server.scheduler()


@pytest.fixture(scope="session")
def ssm(server: Server) -> SSMClient:
    """A boto3 client for Parameter Store, signed in as the admin."""
    return server.ssm()


@pytest.fixture(scope="session")
def ecr(server: Server) -> ECRClient:
    """A boto3 client for the image registry, signed in as the admin."""
    return server.ecr()


@pytest.fixture(scope="session")
def ecs(server: Server) -> ECSClient:
    """A boto3 client for services, signed in as the admin."""
    return server.ecs()


@pytest.fixture
def repository(server: Server) -> str:
    """The name of a new, empty repository."""
    return server.create_repository()


@pytest.fixture(scope="module")
def database_server(
    tmp_path_factory: pytest.TempPathFactory, function_runtime: None
) -> Iterator[Server]:
    """A server for tests of databases, which may have more of them than by default."""
    root = tmp_path_factory.mktemp("databases")
    data_dir = root / "data"
    data_dir.mkdir()
    options = ["--max-database-memory", "16384"]
    try:
        with _run_server(data_dir, root / "server.log", arguments=options) as running:
            yield running
    finally:
        _remove_data(data_dir)


@pytest.fixture(scope="module")
def database(database_server: Server) -> Iterator[Database]:
    """An available instance that the tests of a module share."""
    yield database_server.create_database()


def _remove_data(data_dir: Path) -> None:
    """pytest keeps temporary directories from recent runs, and these can hold a gigabyte."""
    # The files of databases and volumes belong to users that only Podman can act for.
    for component in ("databases", "services"):
        if any((data_dir / component).glob("*/*")):
            run_podman("unshare", "rm", "-rf", str(data_dir / component))
    shutil.rmtree(data_dir)


@pytest.fixture(scope="session")
def podman() -> Callable[..., str]:
    """Runs a command of Podman that must succeed, and returns what it prints."""
    return run_podman


@pytest.fixture(scope="session")
def runtime_image(function_runtime: None) -> str:
    """The name of the image that functions run in, which has Python."""
    listing = run_podman("images", "--format={{.Repository}}:{{.Tag}}")
    [name] = [line for line in listing.splitlines() if "minicloud-python" in line]
    return name


@pytest.fixture(scope="session")
def function_runtime() -> None:
    """The images of functions and databases. Building them the first time needs the internet."""
    command = [sys.executable, "-m", "minicloud", "build-runtime"]
    # Several workers may get here at once, and only the first may build them.
    with (Path(tempfile.gettempdir()) / f"minicloud-tests-{os.getuid()}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = subprocess.run(command, check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.fixture
def user(server: Server) -> User:
    """A new user with one access key and no permissions."""
    return server.create_user()


@pytest.fixture
def installation(tmp_path: Path) -> Iterator[Installation]:
    """An empty data directory for tests that stop, restart or inspect their own server."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    yield Installation(data_dir, tmp_path / "server.log")
    _remove_data(data_dir)


@pytest.fixture
def bucket_name() -> str:
    """A valid name that no other test uses. The bucket does not exist yet."""
    return f"test-{uuid.uuid4().hex}"


@pytest.fixture
def bucket(s3: S3Client, bucket_name: str) -> str:
    """The name of a new, empty bucket."""
    s3.create_bucket(Bucket=bucket_name)
    return bucket_name


@pytest.fixture(scope="session")
def browser_address() -> Iterator[str]:
    """Where Playwright runs in a container. Building it the first time needs the internet."""
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    image = f"localhost/minicloud-test-browser:{version('playwright')}"
    built = subprocess.run(
        [program, "build", "--tag", image, "-"],
        check=False,
        input=BROWSER_CONTAINERFILE,
        capture_output=True,
        text=True,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    port, _ = _free_ports()
    name = f"minicloud-test-browser-{uuid.uuid4().hex}"
    # Anyone who knows the path can control the browser.
    path = f"/{secrets.token_hex(16)}"
    # It shares this machine's network, because the servers listen only on 127.0.0.1.
    options = ["--detach", "--rm", "--init", "--network=host", "--shm-size=512m", "--name", name]
    command = ["playwright", "run-server", "--host", HOST, "--port", str(port), "--path", path]
    run_podman("run", *options, image, *command)
    try:
        deadline = time.monotonic() + 30
        while "Listening on" not in run_podman("logs", name):
            assert time.monotonic() < deadline, "the browser did not start"
            time.sleep(0.1)
        yield f"ws://{HOST}:{port}{path}"
    finally:
        run_podman("rm", "--force", "--time", "1", name)


@pytest.fixture(scope="module")
def browser(browser_address: str) -> Iterator[Browser]:
    """Not shared by the whole run, because asyncio can't be used while Playwright is running."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect(browser_address)
        yield browser
        browser.close()


@pytest.fixture
def open_console(browser: Browser) -> Iterator[Callable[..., Console]]:
    """Opens the console of a server in a new browser, signed out.

    The keyword arguments are for Playwright's new_context().
    """
    contexts = []

    def open_console(server: Server, **options: Any) -> Console:
        context = browser.new_context(**options)
        context.set_default_timeout(10_000)
        contexts.append(context)
        return Console(server, context.new_page())

    yield open_console
    for context in contexts:
        context.close()


@pytest.fixture
def console(open_console: Callable[..., Console], server: Server) -> Console:
    """The console of the shared server, signed in as the admin."""
    console = open_console(server)
    console.sign_in()
    return console
