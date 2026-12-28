"""Finds out what a server has, through its API and by looking at its files."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

from botocore.exceptions import BotoCoreError, ClientError

from crashing.operations import Key, Refused, policy_document, trust_policy
from crashing.server import Clients, Problem, Server, Unanswered

_DATABASE = "metadata.sqlite3"
_COMPONENTS = (
    "databases",
    "events",
    "functions",
    "identity",
    "parameters",
    "registry",
    "services",
    "storage",
)
# The directories that hold files, and the query for those that should be there, with their sizes.
_FILES = {
    "storage/objects": "SELECT file, size FROM object_files UNION ALL SELECT file, size FROM parts",
    "functions/code": "SELECT code_file, code_size FROM functions",
    "registry/layers": "SELECT file, size FROM layers",
    "registry/uploads": "SELECT '', 0 WHERE false",
}
# What else may be there. All of it is made by the server when it starts, or by SQLite.
_OTHERS = {
    *(f"{component}/{_DATABASE}{end}" for component in _COMPONENTS for end in ("", "-wal", "-shm")),
    *(f"{component}/backup-lock" for component in ("functions", "registry", "storage")),
    *(f"{component}/backup-socket" for component in ("databases", "services")),
    *(f"{component}/lock" for component in ("databases", "services", "storage")),
    "functions/used-containers",
}


def observe(server: Server, clients: Clients) -> dict[Key, Any]:
    """Everything that the server has, in the form of operations.visible().

    An upload or access key that the client was never told about has a label that starts with ?.
    """
    _wait_until_settled(server.data_dir)
    try:
        return dict(
            entry
            for part in (_storage, _identity, _parameters, _registry, _schedules, _functions)
            for entry in part(server, clients)
        ) | _events(server)
    except (ClientError, BotoCoreError, HTTPException, OSError, Refused, Unanswered) as error:
        raise Problem(f"what the server has can't be read: {error!r}") from error


def rows(data_dir: Path, component: str, query: str) -> list[tuple[Any, ...]]:
    path = data_dir / component / _DATABASE
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as database:
        return database.execute(query).fetchall()


def check_files(data_dir: Path, *, postponed: bool = False, patience: float = 15) -> None:
    """Every row has its file, and there are no others. With `postponed`, there may be others in the
    registry, which removes what it had to keep for a backup only once a minute."""
    for component in _COMPONENTS:
        for check in ("integrity_check", "foreign_key_check"):
            found = rows(data_dir, component, f"PRAGMA {check}")
            if found not in ([], [("ok",)]):
                raise Problem(f"{check} of {component}: {found}")
    # Some are removed just after an answer has been sent.
    _wait_for(lambda: _wrong_files(data_dir, postponed=postponed), "the files are wrong", patience)


def _wrong_files(data_dir: Path, *, postponed: bool) -> list[str]:
    wrong = []
    expected = set(_OTHERS)
    for directory, query in _FILES.items():
        for name, size in rows(data_dir, directory.partition("/")[0], query):
            path = data_dir / directory / name
            expected.add(f"{directory}/{name}")
            if not path.is_file():
                wrong.append(f"{directory}/{name} is missing")
            elif path.stat().st_size != size:
                wrong.append(f"{directory}/{name} should have {size} bytes")
    unpacked = {
        f"functions/unpacked/{name}"
        for (name,) in rows(data_dir, "functions", "SELECT code_file FROM functions")
    }
    for path in data_dir.rglob("*"):
        name = str(path.relative_to(data_dir))
        if name.startswith("functions/unpacked/"):
            if "/".join(name.split("/")[:3]) not in unpacked:
                wrong.append(f"{name} is left over")
        elif not (path.is_dir() or name in expected):
            if postponed and name.startswith("registry/layers/"):
                continue
            wrong.append(f"{name} is left over")
    return wrong


def _wait_until_settled(data_dir: Path) -> None:
    _wait_for(lambda: unsettled(data_dir), "events or runs of schedules aren't queued", 15)


def unsettled(data_dir: Path) -> list[Any]:
    """Events that have yet to move to the queue, and schedules whose runs do."""
    now = time.time_ns() // 1_000_000
    schedules = rows(data_dir, "events", "SELECT name, next_due FROM schedules")
    due = [name for name, next_due in schedules if next_due is not None and next_due <= now]
    return rows(data_dir, "storage", "SELECT id FROM events") + due


def _wait_for(problems: Callable[[], list[Any]], message: str, patience: float) -> None:
    deadline = time.monotonic() + patience
    while found := problems():
        if time.monotonic() > deadline:
            raise Problem(f"{message}: {found}")
        time.sleep(0.02)


# What the API says

type _Entries = Iterator[tuple[Key, Any]]


def _storage(_: Server, clients: Clients) -> _Entries:
    s3 = clients.s3
    labels = {upload_id: label for label, (_, _, upload_id) in clients.uploads.items()}
    for bucket in [each["Name"] for each in s3.list_buckets()["Buckets"]]:
        configuration = s3.get_bucket_notification_configuration(Bucket=bucket)
        notification = None
        for entry in configuration.get("LambdaFunctionConfigurations", []):
            [rule] = entry["Filter"]["Key"]["FilterRules"]
            function = entry["LambdaFunctionArn"].rpartition(":")[2]
            notification = [entry["Id"], function, rule["Value"]]
        yield ("bucket", bucket), notification
        for listed in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
            got = s3.get_object(Bucket=bucket, Key=listed["Key"])
            body = got["Body"].read()
            if not listed["Size"] == got["ContentLength"] == len(body):
                raise Problem(f"the size of {listed['Key']} is wrong")
            yield (
                ("object", bucket, listed["Key"]),
                {
                    "etag": got["ETag"].strip('"'),
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "note": got["Metadata"]["note"],
                },
            )
        for upload in s3.list_multipart_uploads(Bucket=bucket).get("Uploads", []):
            key, upload_id = upload["Key"], upload["UploadId"]
            listing = s3.list_parts(Bucket=bucket, Key=key, UploadId=upload_id)
            parts = {
                str(part["PartNumber"]): part["ETag"].strip('"')
                for part in listing.get("Parts", [])
            }
            label = labels.get(upload_id, f"?{upload_id}")
            yield ("upload", label), {"bucket": bucket, "key": key, "parts": parts}


def _identity(_: Server, clients: Clients) -> _Entries:
    iam = clients.iam
    labels = {key_id: label for label, (key_id, _) in clients.access_keys.items()}
    for user in [each["UserName"] for each in iam.list_users()["Users"]]:
        yield ("user", user), True
        for policy in iam.list_user_policies(UserName=user)["PolicyNames"]:
            document = iam.get_user_policy(UserName=user, PolicyName=policy)["PolicyDocument"]
            yield ("policy", "user", user, policy), _token(document)
        for key in iam.list_access_keys(UserName=user)["AccessKeyMetadata"]:
            label = labels.get(key["AccessKeyId"], f"?{key['AccessKeyId']}")
            if label in clients.access_keys and not _is_accepted(clients, label):
                raise Problem(f"the secret of the access key {label} doesn't work")
            yield ("access_key", label), user
    services = {trust_policy(service): service for service in ("lambda", "scheduler")}
    for role in iam.list_roles()["Roles"]:
        name, trust = role["RoleName"], json.dumps(role["AssumeRolePolicyDocument"])
        yield ("role", name), services[trust]
        for policy in iam.list_role_policies(RoleName=name)["PolicyNames"]:
            document = iam.get_role_policy(RoleName=name, PolicyName=policy)["PolicyDocument"]
            yield ("policy", "role", name, policy), _token(document)


def _token(document: Any) -> str:
    token: str = document["Statement"]["Resource"].rpartition(":")[2]
    if document != json.loads(policy_document(token)):
        raise Problem(f"a policy has changed: {document}")
    return token


def _is_accepted(clients: Clients, label: str) -> bool:
    try:
        clients.client("s3", clients.access_keys[label]).list_buckets()
    except ClientError as error:
        # Its user may not do this, but the signature was right.
        return error.response["Error"]["Code"] == "AccessDenied"
    return True


def _parameters(_: Server, clients: Clients) -> _Entries:
    for entry in clients.ssm.describe_parameters()["Parameters"]:
        name = entry["Name"]
        found = clients.ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]
        secret = found["Type"] == "SecureString"
        yield (
            ("parameter", name),
            {"value": found["Value"], "secret": secret, "version": found["Version"]},
        )


def _registry(_: Server, clients: Clients) -> _Entries:
    for repository in clients.ecr.describe_repositories()["repositories"]:
        name = repository["repositoryName"]
        yield ("repository", name), True
        for entry in clients.ecr.describe_images(repositoryName=name)["imageDetails"]:
            digest = entry["imageDigest"]
            manifest = _pull(clients, f"{name}/manifests/{digest}", digest)
            document = json.loads(manifest)
            listed = [each["digest"] for each in document.get("manifests", [])]
            for each in listed:
                _pull(clients, f"{name}/manifests/{each}", each)
            for blob in [*document.get("layers", []), *filter(None, [document.get("config")])]:
                _pull(clients, f"{name}/blobs/{blob['digest']}", blob["digest"])
            tags = sorted(entry.get("imageTags", []))
            yield ("image", name, digest), {"tags": tags, "lists": sorted(listed)}


def _pull(clients: Clients, path: str, digest: str) -> bytes:
    body = clients.registry("GET", path).body
    if f"sha256:{hashlib.sha256(body).hexdigest()}" != digest:
        raise Problem(f"{path} has the wrong contents")
    return body


def _schedules(server: Server, clients: Clients) -> _Entries:
    ran = dict(rows(server.data_dir, "events", "SELECT name, last_due FROM schedules"))
    for entry in clients.scheduler.list_schedules()["Schedules"]:
        found = clients.scheduler.get_schedule(Name=entry["Name"])
        yield (
            ("schedule", entry["Name"]),
            {
                "expression": found["ScheduleExpression"],
                "token": json.loads(found["Target"]["Input"])["token"],
                "enabled": found["State"] == "ENABLED",
                "delete": found["ActionAfterCompletion"] == "DELETE",
                "has_run": ran[entry["Name"]] is not None,
            },
        )


def _functions(_: Server, clients: Clients) -> _Entries:
    for entry in clients.functions.list_functions()["Functions"]:
        name = entry["FunctionName"]
        yield ("function", name), {"memory": entry["MemorySize"], "sha256": entry["CodeSha256"]}


# Events


def _events(server: Server) -> dict[Key, Any]:
    """Those that are waiting, have failed or were delivered. None may just disappear."""
    # In the order in which events move, so that none is missed on its way.
    query = "SELECT id, payload FROM events"
    waiting = {
        event_id: json.loads(payload)
        for event_id, payload in rows(server.data_dir, "events", query)
    }
    ids: defaultdict[Key, set[str]] = defaultdict(set)
    for event_id, event in [*waiting.items(), *delivered(server.delivered)]:
        ids[_event_key(event)].add(event_id)
    if repeated := {key: found for key, found in ids.items() if len(found) > 1}:
        raise Problem(f"there is more than one event for the same thing: {repeated}")
    return dict.fromkeys(ids, True)


def delivered(log: Path) -> list[tuple[str, Any]]:
    """The events that functions got, with their IDs."""
    if not log.exists():
        return []
    entries = [json.loads(line) for line in log.read_bytes().splitlines()]
    return [(entry["id"], entry["event"]) for entry in entries]


def delivered_keys(log: Path) -> set[Key]:
    return {_event_key(event) for _, event in delivered(log)}


def _event_key(event: Any) -> Key:
    if "schedule" in event:
        return ("run", event["schedule"], event["token"])
    [record] = event["Records"]
    stored = record["s3"]["object"]
    key = unquote_plus(stored["key"])
    return ("event", record["s3"]["bucket"]["name"], key, stored["eTag"])


def access_key(data_dir: Path, key_id: str) -> tuple[str, str]:
    """The ID and secret of one whose secret the client never got."""
    query = "SELECT id, secret FROM access_keys"
    return key_id, dict(rows(data_dir, "identity", query))[key_id]
