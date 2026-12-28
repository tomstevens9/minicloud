"""What a client can do, and what must be true once it has succeeded.

A state is everything that a server should have. It is never changed, only replaced. Its keys say
what something is, such as ("object", bucket, key), and its values are plain data.

An operation is plain data too, so that a sequence of them can be printed and repeated. For each
kind, `expect` returns the state after it, or None if the server has to refuse it, and `send` does
it with a real client.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from image_client import INDEX, MANIFEST, Image, digest_of, index_of

from crashing.choices import Choices, content

if TYPE_CHECKING:
    from crashing.server import Clients

type Key = tuple[str, ...]
type State = Mapping[Key, Any]
type Operation = dict[str, Any]
type Piece = tuple[str, int]
"""The token and size of some content."""

MIB = 1024 * 1024
ACCOUNT = "000000000000"
_FUNCTION = f"arn:aws:lambda:home-1:{ACCOUNT}:function:"
_ROLE = f"arn:aws:iam::{ACCOUNT}:role/"

_BUCKETS = ("plain", "watched", "extra")
_KEYS = ("a", "a/../b", "a b+c", "d", "\u00e9/\u4e16", "z")
_USERS = ("user-1", "user-2")
_ROLES = ("role-1", "role-2")
_POLICIES = ("policy-1", "policy-2")
_PARAMETERS = ("name", "/path/one", "/path/two")
_REPOSITORIES = ("one", "two/three")
_TAGS = ("latest", "v1")
_SCHEDULES = ("schedule-1", "schedule-2", "schedule-3")
_FUNCTIONS = ("function-1", "function-2")
# The first two are due as soon as the schedule exists, and the others never.
_DUE_NOW = ("rate(1 hour)", "rate(2 days)", "at(2020-01-01T00:00:00)")
_EXPRESSIONS = (*_DUE_NOW, "cron(0 0 1 1 ? 2199)", "at(2199-01-01T00:00:00)")

# What the other operations need. A case starts with these.
SETUP: Sequence[Operation] = (
    {"do": "create_role", "name": "runner", "service": "lambda"},
    {"do": "create_role", "name": "clock", "service": "scheduler"},
    {"do": "put_policy", "kind": "role", "owner": "clock", "name": "invoke", "token": "*"},
    {"do": "create_function", "name": "worker", "token": "worker"},
    {"do": "create_bucket", "bucket": "plain"},
    {"do": "create_bucket", "bucket": "watched"},
    {"do": "set_notifications", "bucket": "watched", "to": ["id", "worker", ""]},
    {"do": "create_repository", "name": "one"},
)


class Refused(Exception):
    """The server says that it has not done something, and that the request was wrong."""


@dataclass(frozen=True)
class Kind:
    expect: Callable[..., State | None]
    send: Callable[..., None]


def expect(state: State, operation: Operation) -> State | None:
    kind, arguments = _split(operation)
    return kind.expect(state, **arguments)


def send(clients: Clients, operation: Operation) -> None:
    kind, arguments = _split(operation)
    kind.send(clients, **arguments)


def _split(operation: Operation) -> tuple[Kind, dict[str, Any]]:
    arguments = dict(operation)
    return _KINDS[arguments.pop("do")], arguments


def visible(state: State) -> dict[Key, Any]:
    """What a client can see of a state, in the form that observe.py has it in."""
    seen: dict[Key, Any] = {}
    for key, value in state.items():
        match key[0]:
            case "object":
                pieces = tuple((token, size) for token, size in value["pieces"])
                etag, sha256 = _checksums(pieces, multipart=value["multipart"])
                seen[key] = {"etag": etag, "sha256": sha256, "note": value["note"]}
            case "upload":
                parts = {number: _md5(*piece) for number, piece in value["parts"].items()}
                seen[key] = {**value, "parts": parts}
            case "function":
                seen[key] = {"memory": value["memory"], "sha256": _code_checksum(value["token"])}
            case _:
                seen[key] = value
    return seen


# Changing states


def _with(state: State, *entries: tuple[Key, Any]) -> State:
    return {**state, **dict(entries)}


def _without(state: State, unwanted: Callable[[Key], bool]) -> State:
    return {key: value for key, value in state.items() if not unwanted(key)}


def _has(state: State, *start: str) -> bool:
    return any(key[: len(start)] == start for key in state)


@lru_cache(maxsize=256)
def _md5(token: str, size: int) -> str:
    return hashlib.md5(content(token, size), usedforsecurity=False).hexdigest()


@lru_cache(maxsize=256)
def _checksums(pieces: tuple[Piece, ...], *, multipart: bool) -> tuple[str, str]:
    """An object's ETag and SHA-256."""
    sha256 = hashlib.sha256()
    for piece in pieces:
        sha256.update(content(*piece))
    if not multipart:
        return _md5(*pieces[0]), sha256.hexdigest()
    together = b"".join(bytes.fromhex(_md5(*piece)) for piece in pieces)
    etag = hashlib.md5(together, usedforsecurity=False).hexdigest()
    return f"{etag}-{len(pieces)}", sha256.hexdigest()


# Buckets and objects


def _create_bucket(state: State, bucket: str) -> State | None:
    return None if ("bucket", bucket) in state else _with(state, (("bucket", bucket), None))


def _delete_bucket(state: State, bucket: str) -> State | None:
    if ("bucket", bucket) not in state or _has(state, "object", bucket):
        return None

    def gone(key: Key) -> bool:
        return key == ("bucket", bucket) or (key[0] == "upload" and state[key]["bucket"] == bucket)

    return _without(state, gone)


def _set_notifications(state: State, bucket: str, to: list[str] | None) -> State | None:
    if ("bucket", bucket) not in state or (to and ("function", to[1]) not in state):
        return None
    return _with(state, (("bucket", bucket), to))


def _send_notifications(clients: Clients, bucket: str, to: list[str] | None) -> None:
    configurations: list[Any] = []
    if to:
        name, function, prefix = to
        rules = [{"Name": "prefix", "Value": prefix}]
        configurations = [
            {
                "Id": name,
                "LambdaFunctionArn": _FUNCTION + function,
                "Events": ["s3:ObjectCreated:*"],
                "Filter": {"Key": {"FilterRules": rules}},
            }
        ]
    clients.s3.put_bucket_notification_configuration(
        Bucket=bucket, NotificationConfiguration={"LambdaFunctionConfigurations": configurations}
    )


def _store(
    state: State, bucket: str, key: str, pieces: list[Piece], *, multipart: bool, note: str
) -> State:
    value = {"pieces": pieces, "multipart": multipart, "note": note}
    entries: list[tuple[Key, Any]] = [(("object", bucket, key), value)]
    notification = state["bucket", bucket]
    if notification and key.startswith(notification[2]):
        etag, _ = _checksums(tuple(pieces), multipart=multipart)
        entries.append((("event", bucket, key, etag), True))
    return _with(state, *entries)


def _put_object(
    state: State, bucket: str, key: str, token: str, size: int, new: bool
) -> State | None:
    if ("bucket", bucket) not in state or (new and ("object", bucket, key) in state):
        return None
    return _store(state, bucket, key, [(token, size)], multipart=False, note=token)


def _send_object(clients: Clients, bucket: str, key: str, token: str, size: int, new: bool) -> None:
    condition: Any = {"IfNoneMatch": "*"} if new else {}
    body = content(token, size)
    clients.s3.put_object(Bucket=bucket, Key=key, Body=body, Metadata={"note": token}, **condition)


def _delete_objects(state: State, bucket: str, keys: list[str]) -> State | None:
    if ("bucket", bucket) not in state:
        return None
    gone = {("object", bucket, key) for key in keys}
    return _without(state, lambda key: key in gone)


def _send_deletions(clients: Clients, bucket: str, keys: list[str]) -> None:
    if len(keys) == 1:
        clients.s3.delete_object(Bucket=bucket, Key=keys[0])
        return
    answer = clients.s3.delete_objects(
        Bucket=bucket, Delete={"Objects": [{"Key": key} for key in keys]}
    )
    if answer.get("Errors"):
        raise Refused(str(answer["Errors"]))


# Multipart uploads. The labels stand for their IDs.


def _start_upload(state: State, bucket: str, key: str, label: str) -> State | None:
    if ("bucket", bucket) not in state:
        return None
    value = {"bucket": bucket, "key": key, "parts": {}}
    return _with(state, (("upload", label), value))


def _send_start(clients: Clients, bucket: str, key: str, label: str) -> None:
    answer = clients.s3.create_multipart_upload(Bucket=bucket, Key=key, Metadata={"note": label})
    clients.uploads[label] = (bucket, key, answer["UploadId"])


def _upload_part(state: State, label: str, number: int, token: str, size: int) -> State | None:
    upload = state.get(("upload", label))
    if upload is None:
        return None
    parts = {**upload["parts"], str(number): (token, size)}
    return _with(state, (("upload", label), {**upload, "parts": parts}))


def _send_part(clients: Clients, label: str, number: int, token: str, size: int) -> None:
    bucket, key, upload_id = clients.upload(label)
    clients.s3.upload_part(
        Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=content(token, size)
    )


def _complete_upload(state: State, label: str, parts: list[list[Any]]) -> State | None:
    upload = state.get(("upload", label))
    if upload is None:
        return None
    pieces = []
    for number, token, size in parts:
        if upload["parts"].get(str(number)) != (token, size):
            return None
        pieces.append((token, size))
    if not pieces or any(size < 5 * MIB for _, size in pieces[:-1]):
        return None
    after = _store(state, upload["bucket"], upload["key"], pieces, multipart=True, note=label)
    return _without(after, lambda key: key == ("upload", label))


def _send_completion(clients: Clients, label: str, parts: list[list[Any]]) -> None:
    bucket, key, upload_id = clients.upload(label)
    chosen: Any = [
        {"PartNumber": number, "ETag": _md5(token, size)} for number, token, size in parts
    ]
    clients.s3.complete_multipart_upload(
        Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": chosen}
    )


def _abort_upload(state: State, label: str) -> State | None:
    if ("upload", label) not in state:
        return None
    return _without(state, lambda key: key == ("upload", label))


def _send_abort(clients: Clients, label: str) -> None:
    bucket, key, upload_id = clients.upload(label)
    clients.s3.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)


# Identity


def policy_document(token: str) -> str:
    """The token says what it allows."""
    statement = {
        "Effect": "Allow",
        "Action": "lambda:InvokeFunction",
        "Resource": f"{_FUNCTION}{token}",
    }
    return json.dumps({"Version": "2012-10-17", "Statement": statement})


def trust_policy(service: str) -> str:
    statement = {
        "Effect": "Allow",
        "Principal": {"Service": f"{service}.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }
    return json.dumps({"Version": "2012-10-17", "Statement": [statement]})


def _create_user(state: State, name: str) -> State | None:
    return None if ("user", name) in state else _with(state, (("user", name), True))


def _delete_user(state: State, name: str) -> State | None:
    return _delete_owner(state, "user", name)


def _delete_owner(state: State, kind: str, name: str) -> State | None:
    keys = [key for key, user in state.items() if key[0] == "access_key" and user == name]
    if (kind, name) not in state or _has(state, "policy", kind, name) or (kind == "user" and keys):
        return None
    return _without(state, lambda key: key == (kind, name))


def _create_key(state: State, user: str, label: str) -> State | None:
    keys = [key for key, owner in state.items() if key[0] == "access_key" and owner == user]
    if ("user", user) not in state or len(keys) == 2:
        return None
    return _with(state, (("access_key", label), user))


def _send_key(clients: Clients, user: str, label: str) -> None:
    key = clients.iam.create_access_key(UserName=user)["AccessKey"]
    clients.access_keys[label] = (key["AccessKeyId"], key["SecretAccessKey"])


def _delete_key(state: State, user: str, label: str) -> State | None:
    if state.get(("access_key", label)) != user:
        return None
    return _without(state, lambda key: key == ("access_key", label))


def _send_key_deletion(clients: Clients, user: str, label: str) -> None:
    if label not in clients.access_keys:
        raise Refused("this key was never created")
    clients.iam.delete_access_key(UserName=user, AccessKeyId=clients.access_keys[label][0])


def _create_role(state: State, name: str, service: str) -> State | None:
    return None if ("role", name) in state else _with(state, (("role", name), service))


def _trust(state: State, name: str, service: str) -> State | None:
    return _with(state, (("role", name), service)) if ("role", name) in state else None


def _delete_role(state: State, name: str) -> State | None:
    return _delete_owner(state, "role", name)


def _put_policy(state: State, kind: str, owner: str, name: str, token: str) -> State | None:
    if (kind, owner) not in state:
        return None
    return _with(state, (("policy", kind, owner, name), token))


def _send_policy(clients: Clients, kind: str, owner: str, name: str, token: str) -> None:
    document = policy_document(token)
    if kind == "user":
        clients.iam.put_user_policy(UserName=owner, PolicyName=name, PolicyDocument=document)
    else:
        clients.iam.put_role_policy(RoleName=owner, PolicyName=name, PolicyDocument=document)


def _delete_policy(state: State, kind: str, owner: str, name: str) -> State | None:
    if ("policy", kind, owner, name) not in state:
        return None
    return _without(state, lambda key: key == ("policy", kind, owner, name))


def _send_policy_deletion(clients: Clients, kind: str, owner: str, name: str) -> None:
    if kind == "user":
        clients.iam.delete_user_policy(UserName=owner, PolicyName=name)
    else:
        clients.iam.delete_role_policy(RoleName=owner, PolicyName=name)


# Parameters


def _put_parameter(state: State, name: str, value: str, secret: bool) -> State | None:
    old = state.get(("parameter", name))
    new = {"value": value, "secret": secret, "version": old["version"] + 1 if old else 1}
    return _with(state, (("parameter", name), new))


def _send_parameter(clients: Clients, name: str, value: str, secret: bool) -> None:
    clients.ssm.put_parameter(
        Name=name, Value=value, Type="SecureString" if secret else "String", Overwrite=True
    )


def _delete_parameter(state: State, name: str) -> State | None:
    if ("parameter", name) not in state:
        return None
    return _without(state, lambda key: key == ("parameter", name))


# Images. A token stands for one with certain contents.


@lru_cache(maxsize=64)
def image(token: str) -> Image:
    # The first layer is the same in all of them, as with a common base.
    layers = [content("base", 5000), content(token, 300_000 if token.endswith("0") else 700)]
    return Image(layers, json.dumps({"id": token}).encode())


def _create_repository(state: State, name: str) -> State | None:
    return None if ("repository", name) in state else _with(state, (("repository", name), True))


def _delete_repository(state: State, name: str) -> State | None:
    if ("repository", name) not in state:
        return None
    return _without(state, lambda key: key[0] in ("repository", "image") and key[1] == name)


def _tag(state: State, repository: str, digest: str, tag: str, listed: list[str]) -> State:
    """An image that has this tag now, which another may have had."""
    changed: list[tuple[Key, Any]] = []
    for key, value in state.items():
        if key[:2] == ("image", repository) and tag in value["tags"]:
            others = [each for each in value["tags"] if each != tag]
            changed.append((key, {**value, "tags": others}))
    state = _with(state, *changed)
    old = state.get(("image", repository, digest), {"tags": [], "lists": sorted(listed)})
    new = {**old, "tags": sorted([*old["tags"], tag])}
    return _with(state, (("image", repository, digest), new))


def _push_image(state: State, repository: str, token: str, tag: str) -> State | None:
    if ("repository", repository) not in state:
        return None
    return _tag(state, repository, image(token).digest, tag, [])


def _send_image(clients: Clients, repository: str, token: str, tag: str) -> None:
    pushed = image(token)
    for blob in (*pushed.layers, pushed.config):
        digest = digest_of(blob)
        if clients.registry("HEAD", f"{repository}/blobs/{digest}", allow=404).status == 404:
            started = clients.registry("POST", f"{repository}/blobs/uploads/")
            location = started.headers["location"]
            # In two requests, as Docker does it.
            clients.registry("PATCH", location, blob)
            mark = "&" if "?" in location else "?"
            clients.registry("PUT", f"{location}{mark}digest={digest}")
    _send_manifest(clients, repository, tag, pushed.manifest, MANIFEST)


def _send_manifest(
    clients: Clients, repository: str, tag: str, manifest: bytes, media_type: str
) -> None:
    clients.registry("PUT", f"{repository}/manifests/{tag}", manifest, {"Content-Type": media_type})


def _push_list(state: State, repository: str, tokens: list[str], tag: str) -> State | None:
    images = [image(token) for token in tokens]
    if any(("image", repository, each.digest) not in state for each in images):
        return None
    digest = digest_of(index_of(*images))
    return _tag(state, repository, digest, tag, [each.digest for each in images])


def _send_list(clients: Clients, repository: str, tokens: list[str], tag: str) -> None:
    index = index_of(*(image(token) for token in tokens))
    _send_manifest(clients, repository, tag, index, INDEX)


def _delete_images(state: State, repository: str, digests: list[str]) -> State | None:
    """All of them must exist, and any list that has one of them must go too."""
    images = {key[2]: value for key, value in state.items() if key[:2] == ("image", repository)}
    listed = {
        digest for name, value in images.items() if name not in digests for digest in value["lists"]
    }
    if not images.keys() >= set(digests) or listed & set(digests):
        return None
    return _without(state, lambda key: key[:2] == ("image", repository) and key[2] in digests)


def _send_image_deletion(clients: Clients, repository: str, digests: list[str]) -> None:
    answer = clients.ecr.batch_delete_image(
        repositoryName=repository, imageIds=[{"imageDigest": digest} for digest in digests]
    )
    if answer["failures"]:
        raise Refused(str(answer["failures"]))


# Schedules


def _create_schedule(state: State, name: str, **settings: Any) -> State | None:
    if ("schedule", name) in state or state.get(("role", "clock")) != "scheduler":
        return None
    return _schedule(state, name, settings, has_run=False)


def _update_schedule(state: State, name: str, **settings: Any) -> State | None:
    old = state.get(("schedule", name))
    if old is None or state.get(("role", "clock")) != "scheduler":
        return None
    same_times = settings["expression"] == old["expression"]
    return _schedule(state, name, settings, has_run=same_times and old["has_run"])


def _schedule(state: State, name: str, settings: dict[str, Any], *, has_run: bool) -> State:
    """What there is once the first run is in the queue, if it is due."""
    runs = settings["enabled"] and settings["expression"] in _DUE_NOW and not has_run
    value = {**settings, "has_run": has_run or runs}
    if not runs:
        return _with(state, (("schedule", name), value))
    state = _with(state, (("run", name, settings["token"]), True))
    if settings["expression"].startswith("at") and settings["delete"]:
        return _without(state, lambda key: key == ("schedule", name))
    return _with(state, (("schedule", name), value))


def _describe_schedule(
    name: str, expression: str, token: str, enabled: bool, delete: bool
) -> dict[str, Any]:
    event = {"schedule": name, "token": token, "due": "<aws.scheduler.scheduled-time>"}
    return {
        "Name": name,
        "ScheduleExpression": expression,
        "State": "ENABLED" if enabled else "DISABLED",
        "ActionAfterCompletion": "DELETE" if delete else "NONE",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": {
            "Arn": f"{_FUNCTION}worker",
            "RoleArn": f"{_ROLE}clock",
            "Input": json.dumps(event),
        },
    }


def _delete_schedule(state: State, name: str) -> State | None:
    if ("schedule", name) not in state:
        return None
    return _without(state, lambda key: key == ("schedule", name))


# Functions


@lru_cache(maxsize=64)
def _code(token: str) -> bytes:
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w") as archive:
        # Always the same date, so that the same token always gives the same bytes.
        archive.writestr(zipfile.ZipInfo("main.py"), f"# {token}\ndef handler(*_): pass\n")
    return file.getvalue()


def _code_checksum(token: str) -> str:
    return base64.b64encode(hashlib.sha256(_code(token)).digest()).decode()


def _create_function(state: State, name: str, token: str) -> State | None:
    if ("function", name) in state or state.get(("role", "runner")) != "lambda":
        return None
    return _with(state, (("function", name), {"token": token, "memory": 128}))


def _send_function(clients: Clients, name: str, token: str) -> None:
    clients.functions.create_function(
        FunctionName=name,
        Runtime="python3.14",
        Role=f"{_ROLE}runner",
        Handler="main.handler",
        Code={"ZipFile": _code(token)},
    )


def _update_code(state: State, name: str, token: str) -> State | None:
    if ("function", name) not in state:
        return None
    return _with(state, (("function", name), {**state["function", name], "token": token}))


def _configure_function(state: State, name: str, memory: int) -> State | None:
    if ("function", name) not in state:
        return None
    return _with(state, (("function", name), {**state["function", name], "memory": memory}))


def _delete_function(state: State, name: str) -> State | None:
    if ("function", name) not in state:
        return None
    return _without(state, lambda key: key == ("function", name))


_KINDS = {
    "create_bucket": Kind(_create_bucket, lambda to, bucket: to.s3.create_bucket(Bucket=bucket)),
    "delete_bucket": Kind(_delete_bucket, lambda to, bucket: to.s3.delete_bucket(Bucket=bucket)),
    "set_notifications": Kind(_set_notifications, _send_notifications),
    "put_object": Kind(_put_object, _send_object),
    "delete_objects": Kind(_delete_objects, _send_deletions),
    "start_upload": Kind(_start_upload, _send_start),
    "upload_part": Kind(_upload_part, _send_part),
    "complete_upload": Kind(_complete_upload, _send_completion),
    "abort_upload": Kind(_abort_upload, _send_abort),
    "create_user": Kind(_create_user, lambda to, name: to.iam.create_user(UserName=name)),
    "delete_user": Kind(_delete_user, lambda to, name: to.iam.delete_user(UserName=name)),
    "create_key": Kind(_create_key, _send_key),
    "delete_key": Kind(_delete_key, _send_key_deletion),
    "create_role": Kind(
        _create_role,
        lambda to, name, service: to.iam.create_role(
            RoleName=name, AssumeRolePolicyDocument=trust_policy(service)
        ),
    ),
    "trust": Kind(
        _trust,
        lambda to, name, service: to.iam.update_assume_role_policy(
            RoleName=name, PolicyDocument=trust_policy(service)
        ),
    ),
    "delete_role": Kind(_delete_role, lambda to, name: to.iam.delete_role(RoleName=name)),
    "put_policy": Kind(_put_policy, _send_policy),
    "delete_policy": Kind(_delete_policy, _send_policy_deletion),
    "put_parameter": Kind(_put_parameter, _send_parameter),
    "delete_parameter": Kind(
        _delete_parameter, lambda to, name: to.ssm.delete_parameter(Name=name)
    ),
    "create_repository": Kind(
        _create_repository, lambda to, name: to.ecr.create_repository(repositoryName=name)
    ),
    "delete_repository": Kind(
        _delete_repository,
        lambda to, name: to.ecr.delete_repository(repositoryName=name, force=True),
    ),
    "push_image": Kind(_push_image, _send_image),
    "push_list": Kind(_push_list, _send_list),
    "delete_images": Kind(_delete_images, _send_image_deletion),
    "create_schedule": Kind(
        _create_schedule,
        lambda to, **settings: to.scheduler.create_schedule(**_describe_schedule(**settings)),
    ),
    "update_schedule": Kind(
        _update_schedule,
        lambda to, **settings: to.scheduler.update_schedule(**_describe_schedule(**settings)),
    ),
    "delete_schedule": Kind(
        _delete_schedule, lambda to, name: to.scheduler.delete_schedule(Name=name)
    ),
    "create_function": Kind(_create_function, _send_function),
    "update_code": Kind(
        _update_code,
        lambda to, name, token: to.functions.update_function_code(
            FunctionName=name, ZipFile=_code(token)
        ),
    ),
    "configure_function": Kind(
        _configure_function,
        lambda to, name, memory: to.functions.update_function_configuration(
            FunctionName=name, MemorySize=memory
        ),
    ),
    "delete_function": Kind(
        _delete_function, lambda to, name: to.functions.delete_function(FunctionName=name)
    ),
    # Long enough for layers that no image uses to be removed, if the server has a short delay.
    "rest": Kind(lambda state: state, lambda to: time.sleep(1.7)),
}

# How often each group of them comes up.
_WEIGHTS = {"objects": 32, "uploads": 18, "identity": 14, "parameters": 8, "images": 12} | {
    "schedules": 8,
    "functions": 6,
    "buckets": 5,
}


def suggest(choices: Choices, state: State, token: str, *groups: str) -> Operation:
    """A random operation that makes sense in this state. `token` must be new.

    It is from one of these groups, or from any.
    """
    while True:
        weights = {name: _WEIGHTS[name] for name in groups or _WEIGHTS}
        operation = _SUGGESTIONS[choices.weighted(weights)](choices, state, token)
        # A few that the server has to refuse are welcome.
        if operation and (expect(state, operation) is not None or choices.chance(5)):
            return operation


def _names(state: State, kind: str) -> list[str]:
    return [key[1] for key in state if key[0] == kind]


def _suggest_object(choices: Choices, state: State, token: str) -> Operation | None:
    bucket = choices.one_of(_names(state, "bucket") or _BUCKETS)
    stored = [key[2] for key in state if key[:2] == ("object", bucket)]
    if stored and choices.chance(35):
        # Half of the time, more than one, and some that aren't there.
        keys = choices.some_of(stored if choices.chance(50) else _KEYS, 5)
        return {"do": "delete_objects", "bucket": bucket, "keys": keys}
    sizes = {16: 4, 9_000: 4, 300_000: 2, MIB + MIB // 2: 1}
    if bucket == "plain":
        # Events of empty objects could not be told apart.
        sizes[0] = 1
    return {
        "do": "put_object",
        "bucket": bucket,
        "key": choices.one_of(_KEYS),
        "token": token,
        "size": choices.weighted(sizes),
        "new": choices.chance(15),
    }


def _suggest_upload(choices: Choices, state: State, token: str) -> Operation | None:
    labels = _names(state, "upload")
    if not labels or (len(labels) < 3 and choices.chance(25)):
        bucket = choices.one_of(_names(state, "bucket") or _BUCKETS)
        key = choices.one_of(_KEYS)
        return {"do": "start_upload", "bucket": bucket, "key": key, "label": token}
    label = choices.one_of(labels)
    parts = state["upload", label]["parts"]
    if choices.chance(12):
        return {"do": "abort_upload", "label": label}
    if parts and choices.chance(45):
        chosen = [
            [int(number), *piece]
            for number, piece in sorted(parts.items())
            if choices.chance(80) or len(parts) == 1
        ]
        return {"do": "complete_upload", "label": label, "parts": chosen}
    number = choices.number(1, 3)
    # Only the last part may be small.
    size = 5 * MIB if number == 1 and choices.chance(30) else choices.one_of([100, 200_000])
    return {"do": "upload_part", "label": label, "number": number, "token": token, "size": size}


def _suggest_identity(choices: Choices, state: State, token: str) -> Operation | None:
    user, role = choices.one_of(_USERS), choices.one_of(_ROLES)
    kind, owner = choices.one_of([("user", user), ("role", role)])
    policy: Operation = {"kind": kind, "owner": owner, "name": choices.one_of(_POLICIES)}
    keys = [key[1] for key, value in state.items() if key[0] == "access_key" and value == user]
    service = choices.one_of(["lambda", "scheduler"])
    return choices.one_of(
        [
            {"do": "create_user", "name": user},
            {"do": "delete_user", "name": user},
            {"do": "create_key", "user": user, "label": token},
            {"do": "delete_key", "user": user, "label": choices.one_of(keys or [token])},
            {"do": "create_role", "name": role, "service": service},
            {"do": "trust", "name": role, "service": service},
            {"do": "delete_role", "name": role},
            {"do": "put_policy", **policy, "token": token},
            {"do": "delete_policy", **policy},
        ]
    )


def _suggest_parameter(choices: Choices, state: State, token: str) -> Operation | None:
    name = choices.one_of(_PARAMETERS)
    if ("parameter", name) in state and choices.chance(35):
        return {"do": "delete_parameter", "name": name}
    value = token * choices.one_of([1, 200])
    return {"do": "put_parameter", "name": name, "value": value, "secret": choices.chance(50)}


def _suggest_image(choices: Choices, state: State, token: str) -> Operation | None:
    repository = choices.one_of(_REPOSITORIES)
    if ("repository", repository) not in state:
        return {"do": "create_repository", "name": repository}
    images = {key[2]: value for key, value in state.items() if key[:2] == ("image", repository)}
    kind = choices.weighted({"push": 5, "list": 2, "delete": 3, "delete all": 1})
    if kind == "delete all":
        return {"do": "delete_repository", "name": repository}
    if images and kind == "delete":
        digests = choices.some_of(sorted(images), 3)
        return {"do": "delete_images", "repository": repository, "digests": digests}
    # Few enough that some are pushed again. The number at the end decides on the size.
    known = {image(f"image-{number}").digest: f"image-{number}" for number in range(6)}
    pushed = [known[digest] for digest in sorted(images) if digest in known]
    tag = choices.one_of(_TAGS)
    if pushed and kind == "list":
        tokens = choices.some_of(pushed, 2)
        return {"do": "push_list", "repository": repository, "tokens": tokens, "tag": tag}
    wanted = choices.one_of(sorted(known.values()))
    return {"do": "push_image", "repository": repository, "token": wanted, "tag": tag}


def _suggest_schedule(choices: Choices, state: State, token: str) -> Operation | None:
    name = choices.one_of(_SCHEDULES)
    exists = ("schedule", name) in state
    if exists and choices.chance(30):
        return {"do": "delete_schedule", "name": name}
    return {
        "do": "update_schedule" if exists else "create_schedule",
        "name": name,
        "expression": choices.one_of(_EXPRESSIONS),
        "token": token,
        "enabled": choices.chance(80),
        "delete": choices.chance(50),
    }


def _suggest_function(choices: Choices, state: State, token: str) -> Operation | None:
    name = choices.one_of(_FUNCTIONS)
    if ("function", name) not in state:
        return {"do": "create_function", "name": name, "token": token}
    options: list[Operation] = [
        {"do": "update_code", "name": name, "token": token},
        {"do": "configure_function", "name": name, "memory": choices.number(128, 512)},
        {"do": "delete_function", "name": name},
    ]
    return choices.one_of(options)


def _suggest_bucket(choices: Choices, state: State, token: str) -> Operation | None:
    if ("bucket", "extra") not in state:
        return {"do": "create_bucket", "bucket": "extra"}
    if choices.chance(50):
        return {"do": "delete_bucket", "bucket": "extra"}
    to = choices.one_of([None, [token, "worker", ""], [token, "worker", "a"]])
    return {"do": "set_notifications", "bucket": choices.one_of(_BUCKETS[1:]), "to": to}


_SUGGESTIONS: Mapping[str, Callable[[Choices, State, str], Operation | None]] = {
    "objects": _suggest_object,
    "uploads": _suggest_upload,
    "identity": _suggest_identity,
    "parameters": _suggest_parameter,
    "images": _suggest_image,
    "schedules": _suggest_schedule,
    "functions": _suggest_function,
    "buckets": _suggest_bucket,
}
