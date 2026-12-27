"""RDS's requests about PostgreSQL instances.

https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_Operations.html
"""

import base64
import binascii
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.databases import (
    Changes,
    Databases,
    DatabasesError,
    DatabasesUnavailable,
    Instance,
    InstanceExists,
    InstanceNotFound,
    InsufficientCapacity,
    InvalidCombination,
    InvalidSetting,
    Settings,
    WrongState,
)
from minicloud.gateway import query_api
from minicloud.gateway.errors import RDSError, RequestError
from minicloud.gateway.query_api import Result
from minicloud.gateway.signature import SignedRequest
from minicloud.gateway.times import iso8601
from minicloud.identity import Identity

_NAMESPACE = "http://rds.amazonaws.com/doc/2014-10-31/"
_VERSION = "2014-10-31"
_ENGINE = "postgres"

_MIN_PAGE, _MAX_PAGE = 20, 100
_NAME = "DBInstanceIdentifier"
_FILTER = "Filters.Filter.1."

_DATABASES_ERRORS: dict[type[DatabasesError], str] = {
    InstanceExists: "DBInstanceAlreadyExists",
    InstanceNotFound: "DBInstanceNotFound",
    InsufficientCapacity: "InsufficientDBInstanceCapacity",
    InvalidCombination: "InvalidParameterCombination",
    InvalidSetting: "InvalidParameterValue",
    WrongState: "InvalidDBInstanceState",
}


@dataclass(frozen=True)
class _Call:
    databases: Databases
    name: str
    """The instance that the request is about. Empty when listing them."""
    parameters: Mapping[str, str]

    def number(self, name: str) -> int | None:
        value = self.parameters.get(name)
        if value is None:
            return None
        # The length limit avoids converting absurdly long numbers.
        if not (value.isascii() and value.isdecimal() and len(value) <= 10):
            raise RDSError("InvalidParameterValue", f"{name} must be a whole number.")
        return int(value)

    def boolean(self, name: str) -> bool:
        return _boolean(name, self.parameters.get(name, "false"))


@dataclass(frozen=True)
class _Operation:
    handle: Callable[[_Call], Awaitable[Result]]
    required: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    defaults: Mapping[str, str] = field(default_factory=dict)
    """Parameters that may only have this value, which asks for what happens anyway."""
    needs_name: bool = True


# Handlers


async def _create(call: _Call) -> Result:
    if call.parameters["Engine"] != _ENGINE:
        raise RDSError("InvalidParameterValue", f"Engine must be {_ENGINE}.")
    storage = call.number("AllocatedStorage")
    if storage is None:
        raise _missing("AllocatedStorage")
    settings = Settings(
        instance_class=call.parameters["DBInstanceClass"],
        storage=storage,
        user=call.parameters["MasterUsername"],
        password=call.parameters["MasterUserPassword"],
        # The provider sends empty ones if the configuration leaves them out.
        database=call.parameters.get("DBName") or None,
        port=call.number("Port"),
        version=call.parameters.get("EngineVersion") or None,
    )
    return _one(call, await call.databases.create(call.name, settings))


async def _describe_instances(call: _Call) -> Result:
    resource_ids = _resource_ids(call.parameters)
    if call.name:
        instance = await call.databases.get(call.name)
        found = [instance] if resource_ids in (None, {instance.resource_id}) else []
        return [("DBInstances", [("DBInstance", _describe(call, entry)) for entry in found])]
    size = call.number("MaxRecords")
    size = _MAX_PAGE if size is None else size
    if not _MIN_PAGE <= size <= _MAX_PAGE:
        raise RDSError(
            "InvalidParameterValue", f"MaxRecords must be from {_MIN_PAGE} to {_MAX_PAGE}."
        )
    after = _read_marker(call.parameters.get("Marker", ""))
    page = await call.databases.list_instances(after=after, limit=size, resource_ids=resource_ids)
    result: Result = [
        ("DBInstances", [("DBInstance", _describe(call, entry)) for entry in page.entries])
    ]
    if page.truncated:
        result.append(("Marker", _marker(page.entries[-1].name)))
    return result


async def _modify(call: _Call) -> Result:
    changes = Changes(
        instance_class=call.parameters.get("DBInstanceClass"),
        storage=call.number("AllocatedStorage"),
        password=call.parameters.get("MasterUserPassword"),
        immediately=call.boolean("ApplyImmediately"),
    )
    return _one(call, await call.databases.modify(call.name, changes))


async def _delete(call: _Call) -> Result:
    if not call.boolean("SkipFinalSnapshot"):
        raise RDSError(
            "InvalidParameterCombination",
            "SkipFinalSnapshot must be true, because this server has no snapshots.",
        )
    return _one(call, await call.databases.delete(call.name))


async def _start(call: _Call) -> Result:
    return _one(call, await call.databases.start_instance(call.name))


async def _stop(call: _Call) -> Result:
    return _one(call, await call.databases.stop_instance(call.name))


async def _reboot(call: _Call) -> Result:
    return _one(call, await call.databases.reboot(call.name))


_OPERATIONS = {
    "CreateDBInstance": _Operation(
        _create,
        required=frozenset(
            {
                "AllocatedStorage",
                "DBInstanceClass",
                "Engine",
                "MasterUserPassword",
                "MasterUsername",
            }
        ),
        optional=frozenset({"DBName", "EngineVersion", "Port"}),
        defaults={
            "AutoMinorVersionUpgrade": "true",
            "BackupRetentionPeriod": "0",
            "CopyTagsToSnapshot": "false",
            "DeletionProtection": "false",
            "PubliclyAccessible": "false",
            "StorageEncrypted": "false",
            "StorageType": "gp3",
        },
    ),
    "DescribeDBInstances": _Operation(
        _describe_instances, optional=frozenset({"MaxRecords", "Marker"}), needs_name=False
    ),
    "ModifyDBInstance": _Operation(
        _modify,
        optional=frozenset(
            {"AllocatedStorage", "ApplyImmediately", "DBInstanceClass", "MasterUserPassword"}
        ),
        defaults={"DeletionProtection": "false"},
    ),
    "DeleteDBInstance": _Operation(
        _delete,
        optional=frozenset({"SkipFinalSnapshot"}),
        defaults={"DeleteAutomatedBackups": "true"},
    ),
    "StartDBInstance": _Operation(_start),
    "StopDBInstance": _Operation(_stop),
    "RebootDBInstance": _Operation(_reboot),
}


# Requests


async def respond(
    request: Request,
    signed: SignedRequest,
    identity: Identity,
    databases: Databases,
    region: str,
    request_id: str,
) -> Response:
    caller, action, parameters = await query_api.read_request(
        request, signed, identity, region, RDSError
    )
    operation = _OPERATIONS.get(action)
    if operation is None or parameters.pop("Version", None) != _VERSION:
        raise RDSError("NotImplemented", "This operation is not implemented.")
    _check_known(operation, action, parameters)
    name = _instance_name(databases, parameters.get(_NAME, ""))
    if not name and operation.needs_name:
        raise _missing(_NAME)
    arn = databases.arn(name or "*")
    if not await run_in_threadpool(identity.is_allowed, caller, f"rds:{action}", arn):
        raise RDSError("AccessDenied", f"You are not authorized to perform rds:{action} on {arn}.")
    for required in sorted(operation.required):
        if not parameters.get(required):
            raise _missing(required)
    result = await operation.handle(_Call(databases, name, parameters))
    return Response(
        query_api.render_result(action, result, request_id, _NAMESPACE), media_type="text/xml"
    )


def _check_known(operation: _Operation, action: str, parameters: Mapping[str, str]) -> None:
    known = operation.required | operation.optional | {_NAME}
    for name, value in sorted(parameters.items()):
        if name in known:
            continue
        if action == "DescribeDBInstances" and name.startswith(_FILTER):
            continue
        if value.lower() != operation.defaults.get(name):
            raise RDSError(
                "NotImplemented",
                f"The parameter {name!a} is not implemented, or not with this value.",
            )


def _instance_name(databases: Databases, identifier: str) -> str:
    """From a name or an ARN. Neither is case-sensitive."""
    lower = identifier.lower()
    prefix = databases.arn("")
    return lower.removeprefix(prefix)


def _resource_ids(parameters: Mapping[str, str]) -> set[str] | None:
    given = {
        name.removeprefix(_FILTER): value
        for name, value in parameters.items()
        if name.startswith(_FILTER)
    }
    if not given:
        return None
    if given.pop("Name", None) != "dbi-resource-id":
        raise RDSError("NotImplemented", "The only filter that is implemented is dbi-resource-id.")
    if not given or not all(name.startswith("Values.Value.") for name in given):
        raise RDSError("InvalidParameterValue", "The filter is not valid.")
    return set(given.values())


def _boolean(name: str, value: str) -> bool:
    if value.lower() not in ("true", "false"):
        raise RDSError("InvalidParameterValue", f"{name} must be true or false.")
    return value.lower() == "true"


def _marker(name: str) -> str:
    """Encoded only so that nobody relies on what is in it."""
    return base64.urlsafe_b64encode(f"after:{name}".encode()).decode()


def _read_marker(marker: str) -> str:
    if not marker:
        return ""
    try:
        text = base64.b64decode(marker, altchars=b"-_", validate=True).decode()
    except (binascii.Error, ValueError):
        text = ""
    if not text.startswith("after:"):
        raise RDSError("InvalidParameterValue", "Marker is not valid.")
    return text.removeprefix("after:")


def _missing(name: str) -> RDSError:
    return RDSError("MissingParameter", f"The request must contain the parameter {name}.")


# Responses


def _one(call: _Call, instance: Instance) -> Result:
    return [("DBInstance", _describe(call, instance))]


def _describe(call: _Call, instance: Instance) -> Result:
    result: Result = [
        (_NAME, instance.name),
        ("DBInstanceArn", call.databases.arn(instance.name)),
        ("DbiResourceId", instance.resource_id),
        ("DBInstanceClass", instance.instance_class),
        ("DBInstanceStatus", instance.status.value),
        ("Engine", _ENGINE),
        ("EngineVersion", instance.version),
        ("AllocatedStorage", instance.storage),
        ("StorageType", "gp3"),
        ("MasterUsername", instance.user),
        ("Endpoint", [("Address", call.databases.host), ("Port", instance.port)]),
        ("InstanceCreateTime", iso8601(instance.created_at)),
        ("BackupRetentionPeriod", 0),
        ("MultiAZ", False),
        ("PubliclyAccessible", False),
        ("StorageEncrypted", False),
        ("DeletionProtection", False),
        ("CopyTagsToSnapshot", False),
        ("AutoMinorVersionUpgrade", True),
        (
            "PendingModifiedValues",
            [("MasterUserPassword", "****")] if instance.password_pending else [],
        ),
    ]
    if instance.database is not None:
        result.append(("DBName", instance.database))
    return result


def describe_error(error: Exception) -> RequestError:
    """What RDS says about an error."""
    if isinstance(error, RDSError):
        return error
    if isinstance(error, RequestError) and error.code in query_api.SIGNATURE_ERRORS:
        return RDSError(query_api.SIGNATURE_ERRORS[error.code], error.message)
    if isinstance(error, DatabasesUnavailable):
        return RDSError("InternalFailure", "This server can't run databases. See its log.")
    if isinstance(error, DatabasesError):
        return RDSError(_DATABASES_ERRORS[type(error)], str(error))
    return RDSError("InternalFailure", "The request failed because of an internal error.")


def render_error(error: RequestError, request_id: str) -> bytes:
    return query_api.render_error(error, request_id, _NAMESPACE)
