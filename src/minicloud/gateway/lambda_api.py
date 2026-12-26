"""Lambda's requests: paths name the function, and the parameters are JSON.

https://docs.aws.amazon.com/lambda/latest/api/API_Operations.html
"""

import asyncio
import base64
import binascii
import hashlib
import json
import platform
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.functions import (
    MAX_EVENT,
    RUNTIME,
    Function,
    FunctionExists,
    FunctionNotFound,
    Functions,
    FunctionsError,
    FunctionsUnavailable,
    InvalidSetting,
    NoSpaceForCode,
    RoleNotUsable,
    Settings,
    TooManyInvocations,
    check_name,
)
from minicloud.gateway.errors import LambdaError, RequestError
from minicloud.gateway.routing import parse_query
from minicloud.gateway.signature import SignedRequest, authenticate, is_known
from minicloud.identity import ACCOUNT, AccessKey, EntityNotFound, Identity, Kind, entity_arn

_PREFIX = "/2015-03-31/functions"
_LATEST = "$LATEST"
_ARCHITECTURE = {"aarch64": "arm64"}.get(platform.machine(), platform.machine())

# 50 MB of code in base64, and some room for the other parameters. The body has to be read before
# the signature can be checked, so anyone who knows the ID of an access key can make the server hold
# this much. That is one reason for not exposing it to the internet.
_MAX_ZIP = 50 * 1024 * 1024
_MAX_BODY = _MAX_ZIP * 4 // 3 + 64 * 1024
# boto3 doesn't look at the answer until it has sent the whole body, so that has to be read even
# if it is too long. Beyond this, the client only sees that the connection was closed.
_MAX_DISCARDED_BODY = 128 * 1024 * 1024
_MAX_PAGE = 50
_MAX_PAGE_ASKED_FOR = 10_000

_SIGNING_HEADERS = frozenset({"x-amz-date", "x-amz-content-sha256", "x-amz-security-token"})

# Runtimes that AWS has, but this server doesn't.
_OTHER_RUNTIMES = re.compile(
    r"(nodejs|java|dotnet|dotnetcore|ruby|go|provided)[\w.]*|python[23]\.\d+"
)

_FUNCTIONS_ERRORS: dict[type[FunctionsError], str] = {
    FunctionExists: "ResourceConflictException",
    FunctionNotFound: "ResourceNotFoundException",
    NoSpaceForCode: "CodeStorageExceededException",
    RoleNotUsable: "AccessDeniedException",
    TooManyInvocations: "TooManyRequestsException",
}

# The errors that signatures lead to, which are named after S3's.
_SIGNATURE_ERRORS = {
    "AccessDenied": "AccessDeniedException",
    "AuthorizationHeaderMalformed": "InvalidSignatureException",
    "InvalidAccessKeyId": "UnrecognizedClientException",
    "InvalidToken": "UnrecognizedClientException",
    "RequestTimeTooSkewed": "InvalidSignatureException",
    "SignatureDoesNotMatch": "InvalidSignatureException",
}

type _Parameters = Mapping[str, Any]


@dataclass(frozen=True)
class _Target:
    """The function that a request is about. For ListFunctions it is none, and the ARN is `*`."""

    name: str = ""
    arn: str = "*"
    exists_here: bool = True
    """False if it names a region, account or version that this server doesn't have."""


@dataclass(frozen=True)
class _Call:
    functions: Functions
    identity: Identity
    caller: AccessKey
    request: Request
    request_id: str
    target: _Target
    query: Mapping[str, str]
    body: bytes
    parameters: _Parameters


@dataclass(frozen=True)
class _Operation:
    action: str
    handle: Callable[[_Call], Awaitable[Response]]
    query: frozenset[str] = frozenset()
    """Query parameters it understands. Any other is refused."""
    headers: frozenset[str] = frozenset()
    parameters: frozenset[str] = frozenset()
    """What its JSON may have. Anything else is refused, unless it asks for what happens anyway."""
    defaults: Mapping[str, tuple[object, ...]] = field(default_factory=dict)
    """Parameters that may only have one of these values, which ask for nothing special."""
    uploads_code: bool = False


# Handlers


async def _create(call: _Call) -> Response:
    def create() -> Function:
        settings = _settings(call.parameters)
        role = entity_arn(Kind.ROLE, settings.role)
        # Before looking for it, so that a refusal doesn't reveal whether it exists.
        if not call.identity.is_allowed(call.caller, "iam:PassRole", role):
            raise LambdaError(
                "AccessDeniedException", f"You are not authorized to perform iam:PassRole on {role}"
            )
        try:
            call.identity.get_entity(Kind.ROLE, settings.role)
        except EntityNotFound:
            raise _invalid(
                "The role defined for the function cannot be assumed by Lambda."
            ) from None
        code = call.parameters.get("Code")
        if not isinstance(code, dict):
            raise _invalid("Code is required.")
        unknown = sorted(code.keys() - {"ZipFile"})
        if unknown:
            raise _not_implemented(f"Code.{unknown[0]}")
        return call.functions.create(call.target.name, settings, _zip_file(code))

    return _json(_describe(await run_in_threadpool(create), call.target.arn), 201)


async def _get(call: _Call) -> Response:
    function = await run_in_threadpool(call.functions.get, call.target.name)
    return _json({"Configuration": _describe(function, call.target.arn), "Code": {}})


async def _get_configuration(call: _Call) -> Response:
    function = await run_in_threadpool(call.functions.get, call.target.name)
    return _json(_describe(function, call.target.arn))


async def _list(call: _Call) -> Response:
    size = call.query.get("MaxItems", str(_MAX_PAGE))
    # The length limit avoids converting absurdly long numbers.
    if not (size.isascii() and size.isdecimal() and len(size) <= 10) or not (
        1 <= int(size) <= _MAX_PAGE_ASKED_FOR
    ):
        raise _invalid(f"MaxItems must be a whole number from 1 to {_MAX_PAGE_ASKED_FOR}.")
    page = await run_in_threadpool(
        call.functions.list_functions,
        after=call.query.get("Marker", ""),
        limit=min(int(size), _MAX_PAGE),
    )
    prefix = call.target.arn
    result: dict[str, object] = {
        "Functions": [_describe(function, prefix + function.name) for function in page.entries]
    }
    if page.truncated:
        result["NextMarker"] = page.entries[-1].name
    return _json(result)


async def _update_code(call: _Call) -> Response:
    def update() -> Function:
        return call.functions.update_code(call.target.name, _zip_file(call.parameters))

    return _json(_describe(await run_in_threadpool(update), call.target.arn))


async def _delete(call: _Call) -> Response:
    await run_in_threadpool(call.functions.delete, call.target.name)
    return Response(status_code=204)


async def _invoke(call: _Call) -> Response:
    headers = call.request.headers
    # The others are for events, which need a queue, and for checking permissions.
    if headers.get("x-amz-invocation-type", "RequestResponse") != "RequestResponse":
        raise _not_implemented("InvocationType")
    log_type = headers.get("x-amz-log-type", "None")
    if log_type not in ("None", "Tail"):
        raise _invalid("LogType must be None or Tail.")
    await run_in_threadpool(_check_json, call.body)

    outcome = await call.functions.invoke(
        call.target.name, call.target.arn, call.body or b"{}", call.request_id
    )
    result = {"X-Amz-Executed-Version": _LATEST}
    if outcome.failed:
        result["X-Amz-Function-Error"] = "Unhandled"
    if log_type == "Tail":
        result["X-Amz-Log-Result"] = base64.b64encode(outcome.log).decode()
    return Response(outcome.payload, 200, result, "application/json")


_NOTHING: tuple[object, ...] = (None, "", [], {})
_CREATE = _Operation(
    "lambda:CreateFunction",
    _create,
    parameters=frozenset(
        {
            "FunctionName",
            "Runtime",
            "Role",
            "Handler",
            "Code",
            "Timeout",
            "MemorySize",
            "Environment",
        }
    ),
    defaults={
        "Architectures": ([_ARCHITECTURE],),
        "Description": _NOTHING,
        "Layers": _NOTHING,
        "PackageType": ("Zip",),
        "Publish": (False,),
        "Tags": _NOTHING,
        "TracingConfig": ({"Mode": "PassThrough"},),
        "VpcConfig": _NOTHING,
    },
    uploads_code=True,
)
_LIST = _Operation("lambda:ListFunctions", _list, query=frozenset({"Marker", "MaxItems"}))
_QUALIFIER = frozenset({"Qualifier"})
# By method, and by what follows the function's name in the path.
_OPERATIONS = {
    ("GET", ""): _Operation("lambda:GetFunction", _get, query=_QUALIFIER),
    ("GET", "configuration"): _Operation(
        "lambda:GetFunctionConfiguration", _get_configuration, query=_QUALIFIER
    ),
    ("PUT", "code"): _Operation(
        "lambda:UpdateFunctionCode",
        _update_code,
        parameters=frozenset({"ZipFile"}),
        defaults={
            "Architectures": ([_ARCHITECTURE],),
            "DryRun": (False,),
            "Publish": (False,),
        },
        uploads_code=True,
    ),
    ("DELETE", ""): _Operation("lambda:DeleteFunction", _delete),
    ("POST", "invocations"): _Operation(
        "lambda:InvokeFunction",
        _invoke,
        query=_QUALIFIER,
        headers=frozenset({"x-amz-invocation-type", "x-amz-log-type"}),
    ),
}


# Requests


class LambdaApi:
    def __init__(self, identity: Identity, functions: Functions, region: str) -> None:
        self._identity = identity
        self._functions = functions
        self._region = region
        # Code is held in memory a few times over while it is checked, so one at a time. Nothing
        # that a client can delay may happen in the meantime.
        self._uploading = asyncio.Lock()

    async def respond(self, request: Request, signed: SignedRequest, request_id: str) -> Response:
        operation, reference = _choose(request.method, signed.raw_path)
        known = await run_in_threadpool(is_known, signed, self._identity)
        body = await _read_body(request, operation, keep=known)
        if operation is not None and operation.uploads_code:
            async with self._uploading:
                return await self._perform(request, signed, request_id, operation, reference, body)
        return await self._perform(request, signed, request_id, operation, reference, body)

    async def _perform(
        self,
        request: Request,
        signed: SignedRequest,
        request_id: str,
        operation: _Operation | None,
        reference: str,
        body: bytes,
    ) -> Response:
        caller = await run_in_threadpool(
            authenticate,
            signed,
            self._identity,
            self._region,
            datetime.now(UTC),
            body_sha256=await run_in_threadpool(_sha256, body),
        )
        if operation is None:
            raise LambdaError("NotImplemented", "This operation is not implemented.")
        # An event isn't parameters.
        parameters: _Parameters = {}
        if operation.parameters:
            parameters = await run_in_threadpool(_parse_parameters, body)
        query = parse_query(signed.query_string)
        if operation is _CREATE:
            target = self._new_target(parameters)
        elif operation is _LIST:
            target = _Target(arn=self._arn(self._region, ACCOUNT, ""))
        else:
            target = self._target(reference, query.get("Qualifier"))
        # ListFunctions isn't about any function, so its permission is for all resources.
        resource = "*" if operation is _LIST else target.arn
        if not await run_in_threadpool(
            self._identity.is_allowed, caller, operation.action, resource
        ):
            raise LambdaError(
                "AccessDeniedException", f"You are not authorized to perform {operation.action}."
            )
        _refuse_unknown(request, operation, query, parameters)
        if not target.exists_here:
            raise FunctionNotFound(f"There is no function {reference!a}.")
        return await operation.handle(
            _Call(
                self._functions,
                self._identity,
                caller,
                request,
                request_id,
                target,
                query,
                body,
                parameters,
            )
        )

    def _new_target(self, parameters: _Parameters) -> _Target:
        target = self._target(_text(parameters, "FunctionName"), None)
        if not target.exists_here:
            raise _invalid(
                f"FunctionName may only name the region {self._region}, the account {ACCOUNT} "
                f"and the version {_LATEST}."
            )
        return target

    def _target(self, reference: str, qualifier: str | None) -> _Target:
        """Find out which function a name, ARN or part of an ARN means."""
        match = re.fullmatch(
            r"(?:(?:arn:aws:lambda:(?P<region>[a-z0-9-]+):)?(?P<account>\d{12}):)?"
            r"(?:function:)?(?P<name>[^:]*)(?::(?P<qualifier>[^:]+))?",
            reference,
        )
        if match is None:
            raise _invalid("The function's name or ARN is not valid.")
        region = match["region"] or self._region
        account = match["account"] or ACCOUNT
        check_name(match["name"])
        return _Target(
            match["name"],
            self._arn(region, account, match["name"]),
            (region, account) == (self._region, ACCOUNT)
            and {match["qualifier"], qualifier} <= {None, _LATEST},
        )

    @staticmethod
    def _arn(region: str, account: str, name: str) -> str:
        return f"arn:aws:lambda:{region}:{account}:function:{name}"


def _choose(method: str, raw_path: bytes) -> tuple[_Operation | None, str]:
    """The operation, and the function that the path names."""
    path = raw_path.decode("latin-1").rstrip("/")
    if path == _PREFIX:
        return {"POST": _CREATE, "GET": _LIST}.get(method), ""
    if not path.startswith(f"{_PREFIX}/"):
        return None, ""
    reference, _, rest = path.removeprefix(f"{_PREFIX}/").partition("/")
    return _OPERATIONS.get((method, rest)), unquote(reference)


async def _read_body(request: Request, operation: _Operation | None, *, keep: bool) -> bytes:
    """Read the whole body. Without `keep`, it is thrown away, because it will be refused."""
    if operation is not None and operation.uploads_code:
        limit = _MAX_BODY
        too_long = LambdaError(
            "RequestEntityTooLargeException", f"A request may have {limit} bytes."
        )
    else:
        limit = MAX_EVENT
        too_long = LambdaError("RequestTooLargeException", f"A request may have {limit} bytes.")
    length = int(request.headers.get("content-length", "0"))
    if length > _MAX_DISCARDED_BODY:
        raise too_long
    body = bytearray()
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > _MAX_DISCARDED_BODY:
            raise too_long
        if keep and max(length, received) <= limit:
            body += chunk
        else:
            body.clear()
    if received > limit:
        raise too_long
    return bytes(body)


def _sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _parse_parameters(body: bytes) -> dict[str, Any]:
    parameters = _check_json(body)
    if not isinstance(parameters, dict):
        raise LambdaError("InvalidRequestContentException", "The body must be a JSON object.")
    return parameters


def _check_json(body: bytes) -> Any:
    try:
        return json.loads(body or b"{}")
    # The last is for deeply nested documents.
    except (ValueError, RecursionError):
        raise LambdaError(
            "InvalidRequestContentException", "The body could not be parsed as JSON."
        ) from None


def _refuse_unknown(
    request: Request,
    operation: _Operation,
    query: Mapping[str, str],
    parameters: _Parameters,
) -> None:
    for name in request.headers:
        if name.startswith("x-amz-") and name not in _SIGNING_HEADERS | operation.headers:
            raise _not_implemented(name)
    for name in sorted(query.keys() - operation.query):
        raise _not_implemented(name)
    for name in sorted(parameters.keys() - operation.parameters):
        if parameters[name] not in operation.defaults.get(name, ()):
            raise _not_implemented(name)


# Parameters


def _settings(parameters: _Parameters) -> Settings:
    runtime = _text(parameters, "Runtime")
    if runtime != RUNTIME:
        if _OTHER_RUNTIMES.fullmatch(runtime):
            raise LambdaError("NotImplemented", f"The only Runtime implemented is {RUNTIME}.")
        raise _invalid(f"Runtime must be {RUNTIME}.")
    prefix = entity_arn(Kind.ROLE, "")
    role = _text(parameters, "Role")
    if not role.startswith(prefix) or role == prefix:
        raise _invalid(f"Role must be an ARN that starts with {prefix}")
    environment = parameters.get("Environment") or {}
    if not isinstance(environment, dict) or environment.keys() - {"Variables"}:
        raise _invalid("Environment may contain only Variables.")
    variables = environment.get("Variables") or {}
    if not isinstance(variables, dict) or not all(
        isinstance(value, str) for value in variables.values()
    ):
        raise _invalid("The values of environment variables must be strings.")
    return Settings(
        _text(parameters, "Handler"),
        role.removeprefix(prefix),
        _number(parameters, "Timeout", 3),
        _number(parameters, "MemorySize", 128),
        variables,
    )


def _zip_file(parameters: _Parameters) -> bytes:
    try:
        code = base64.b64decode(_text(parameters, "ZipFile"), validate=True)
    except (binascii.Error, ValueError):
        raise _invalid("ZipFile is not valid base64.") from None
    if len(code) > _MAX_ZIP:
        raise LambdaError(
            "RequestEntityTooLargeException", f"A zip file may have {_MAX_ZIP} bytes."
        )
    return code


def _text(parameters: _Parameters, name: str) -> str:
    value = parameters.get(name)
    if not isinstance(value, str):
        raise _invalid(f"{name} is required, and must be a string.")
    return value


def _number(parameters: _Parameters, name: str, default: int) -> int:
    value = parameters.get(name)
    if value is None:
        return default
    # In Python, True is a number.
    if not isinstance(value, int) or isinstance(value, bool):
        raise _invalid(f"{name} must be a whole number.")
    return value


def _invalid(message: str) -> LambdaError:
    return LambdaError("InvalidParameterValueException", message)


def _not_implemented(name: str) -> LambdaError:
    return LambdaError("NotImplemented", f"{name} is not implemented, or not with this value.")


# Responses


def _describe(function: Function, arn: str) -> dict[str, object]:
    settings = function.settings
    description: dict[str, object] = {
        "FunctionName": function.name,
        "FunctionArn": arn,
        "Runtime": RUNTIME,
        "Role": entity_arn(Kind.ROLE, settings.role),
        "Handler": settings.handler,
        "CodeSize": function.code_size,
        "CodeSha256": function.code_sha256,
        "Timeout": settings.timeout,
        "MemorySize": settings.memory,
        "LastModified": function.modified_at.strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{function.modified_at.microsecond // 1000:03d}+0000",
        "Version": _LATEST,
        "PackageType": "Zip",
        "Architectures": [_ARCHITECTURE],
        # Creating and updating are finished before the response is sent.
        "State": "Active",
        "LastUpdateStatus": "Successful",
    }
    if settings.environment:
        description["Environment"] = {"Variables": dict(settings.environment)}
    return description


def _json(content: object, status: int = 200) -> Response:
    return Response(json.dumps(content), status, media_type="application/json")


def describe_error(error: Exception) -> RequestError:
    """What Lambda says about an error."""
    if isinstance(error, LambdaError):
        return error
    if isinstance(error, RequestError):
        code = _SIGNATURE_ERRORS.get(error.code, "InvalidRequestContentException")
        return LambdaError(code, error.message)
    if isinstance(error, InvalidSetting):
        return _invalid(str(error))
    if isinstance(error, FunctionsUnavailable):
        return LambdaError("ServiceException", "This server can't run functions. See its log.")
    if isinstance(error, FunctionsError):
        return LambdaError(_FUNCTIONS_ERRORS[type(error)], str(error))
    return LambdaError("ServiceException", "The request failed because of an internal error.")


def error_response(error: RequestError) -> Response:
    fault = "User" if error.status < 500 else "Server"
    body = {"Type": fault, "Message": error.message, "message": error.message}
    if error.code == "TooManyRequestsException":
        body["Reason"] = "ConcurrentInvocationLimitExceeded"
    return Response(
        json.dumps(body),
        error.status,
        {**error.headers, "x-amzn-errortype": error.code},
        "application/json",
    )
