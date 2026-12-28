"""Whether a server that was just upgraded still does what it did before.

deploy/switch-release.sh runs this on the real server, with the admin's key in the environment:

    check_server.py note ENDPOINT [--functions]    before: print what works, as JSON
    check_server.py check ENDPOINT                 afterwards: fail unless all that still works. The
                                                   JSON is the input

It creates a bucket, and a function with a role if it is told to, and removes them again. It only
looks at databases and services. This isn't a test that pytest runs.
"""

import argparse
import io
import json
import os
import sys
import time
import uuid
import zipfile
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import boto3

if TYPE_CHECKING:
    from mypy_boto3_ecs import ECSClient
    from mypy_boto3_iam import IAMClient
    from mypy_boto3_lambda import LambdaClient
    from mypy_boto3_rds import RDSClient
    from mypy_boto3_s3 import S3Client

# Databases and services start one after the other, and only after the server.
PATIENCE = 300
HANDLER = "def handler(event, context): return event['number'] + 1\n"


class Server:
    def __init__(self, endpoint: str) -> None:
        options: dict[str, Any] = {
            "endpoint_url": endpoint,
            "region_name": os.environ.get("MINICLOUD_REGION", "home-1"),
            "aws_access_key_id": os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
            "aws_secret_access_key": os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
        }
        self._s3: S3Client = boto3.client("s3", **options)
        self._iam: IAMClient = boto3.client("iam", **options)
        self._lambda: LambdaClient = boto3.client("lambda", **options)
        self._rds: RDSClient = boto3.client("rds", **options)
        self._ecs: ECSClient = boto3.client("ecs", **options)

    def store_an_object(self) -> None:
        bucket = _new_name()
        self._s3.create_bucket(Bucket=bucket)
        try:
            self._s3.put_object(Bucket=bucket, Key="key", Body=b"content")
            try:
                found = self._s3.get_object(Bucket=bucket, Key="key")["Body"].read()
                _require(found == b"content", f"the object has {found!r} in it")
            finally:
                self._s3.delete_object(Bucket=bucket, Key="key")
        finally:
            self._s3.delete_bucket(Bucket=bucket)

    def run_a_function(self) -> None:
        name = _new_name()
        statement = {
            "Effect": "Allow",
            "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
        trust = json.dumps({"Version": "2012-10-17", "Statement": [statement]})
        role = self._iam.create_role(RoleName=name, AssumeRolePolicyDocument=trust)["Role"]
        try:
            code = io.BytesIO()
            with zipfile.ZipFile(code, "w") as archive:
                archive.writestr("main.py", HANDLER)
            self._lambda.create_function(
                FunctionName=name,
                Role=role["Arn"],
                Runtime="python3.14",
                Handler="main.handler",
                Code={"ZipFile": code.getvalue()},
                Timeout=30,
            )
            try:
                answer = self._lambda.invoke(FunctionName=name, Payload=b'{"number": 1}')
                result = answer["Payload"].read()
                _require(result == b"2", f"the function returned {result!r}")
            finally:
                self._lambda.delete_function(FunctionName=name)
        finally:
            self._iam.delete_role(RoleName=name)

    def databases(self) -> set[str]:
        """Those that can be used now."""
        pages = self._rds.get_paginator("describe_db_instances").paginate()
        return {
            instance["DBInstanceIdentifier"]
            for page in pages
            for instance in page["DBInstances"]
            if instance["DBInstanceStatus"] == "available"
        }

    def services(self) -> set[str]:
        """Those that have as many tasks as they should."""
        found = set()
        clusters = self._ecs.get_paginator("list_clusters").paginate()
        for cluster in (arn for page in clusters for arn in page["clusterArns"]):
            for page in self._ecs.get_paginator("list_services").paginate(cluster=cluster):
                # A page has at most 10, and this accepts as many.
                if arns := page["serviceArns"]:
                    described = self._ecs.describe_services(cluster=cluster, services=arns)
                    found |= {
                        service["serviceArn"]
                        for service in described["services"]
                        if service["runningCount"] == service["desiredCount"] > 0
                    }
        return found


def note(server: Server, *, functions: bool) -> dict[str, Any]:
    works: dict[str, Any] = {
        "objects": _try("storing an object", server.store_an_object),
        "functions": functions and _try("running a function", server.run_a_function),
        "databases": sorted(server.databases()),
        "services": sorted(server.services()),
    }
    return works


def check(server: Server, works: dict[str, Any]) -> bool:
    passed = True
    if works["objects"]:
        passed &= _try("storing an object", server.store_an_object)
    if works["functions"]:
        passed &= _try("running a function", server.run_a_function)
    passed &= _wait_for("databases", set(works["databases"]), server.databases)
    passed &= _wait_for("services", set(works["services"]), server.services)
    return passed


def _wait_for(kind: str, wanted: set[str], running: Callable[[], set[str]]) -> bool:
    deadline = time.monotonic() + PATIENCE
    while missing := wanted - running():
        if time.monotonic() > deadline:
            print(f"these {kind} don't run again: {', '.join(sorted(missing))}", file=sys.stderr)
            return False
        time.sleep(1)
    return True


def _try(what: str, action: Callable[[], None]) -> bool:
    try:
        action()
    except Exception as error:
        print(f"{what} doesn't work: {error!r}", file=sys.stderr)
        return False
    return True


def _require(condition: bool, problem: str) -> None:
    if not condition:
        raise RuntimeError(problem)


def _new_name() -> str:
    return f"minicloud-smoke-test-{uuid.uuid4().hex[:12]}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a server after an upgrade.")
    commands = parser.add_subparsers(dest="command", required=True)
    before = commands.add_parser("note")
    before.add_argument("endpoint")
    before.add_argument("--functions", action="store_true")
    after = commands.add_parser("check")
    after.add_argument("endpoint")
    options = parser.parse_args()
    server = Server(options.endpoint)
    if options.command == "note":
        print(json.dumps(note(server, functions=options.functions)))
    elif not check(server, json.load(sys.stdin)):
        sys.exit(1)


if __name__ == "__main__":
    main()
