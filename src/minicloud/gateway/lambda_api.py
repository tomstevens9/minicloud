"""Lambda's requests: paths name the function, and the parameters are JSON.

https://docs.aws.amazon.com/lambda/latest/api/API_Operations.html
"""

import asyncio
import base64
import binascii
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
from minicloud.gateway.json_api import (
    SIGNATURE_ERRORS,
    SIGNING_HEADERS,
    json_error,
    json_response,
    read_body,
    sha256,
)
from minicloud.gateway.routing import parse_query
from minicloud.gateway.signature import SignedRequest, authenticate, is_known
from minicloud.identity import (
    ACCOUNT,
    AccessKey,
    EntityNotFound,
    Identity,
    Kind,
    Service,
    entity_arn,
)

_PREFIX = "/2015-03-31/functions"
_CODE_SIGNING = re.compile(r"/2020-06-30/functions/([^/]+)/code-signing-config")
_LATEST = "$LATEST"
_ARCHITECTURE = {"aarch64": "arm64"}.get(platform.machine(), platform.machine())

# 50 MB of code in base64, and some room for the other parameters. The body has to be read before
# the signature can be checked, so anyone who knows the ID of an access key can make the server hold
# this much. That is one reason for not exposing it to the internet.
_MAX_ZIP = 50 * 1024 * 1024
_MAX_BODY = _MAX_ZIP * 4 // 3 + 64 * 1024
_MAX_PAGE = 50
_MAX_PAGE_ASKED_FOR = 10_000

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
        _check_role(call, settings.role)
        code = call.parameters.get("Code")
        if not isinstance(code, dict):
            raise _invalid("Code is required.")
        unknown = sorted(code.keys() - {"ZipFile"})
        if unknown:
            raise _not_implemented(f"Code.{unknown[0]}")
        return call.functions.create(call.target.name, settings, _zip_file(code))

    return json_response(_describe(await run_in_threadpool(create), call.target.arn), 201)


def _check_role(call: _Call, name: str) -> None:
    """Whether the caller may give the role to a function, and Lambda may use it."""
    role = entity_arn(Kind.ROLE, name)
    # Before looking for it, so that a refusal doesn't reveal whether it exists.
    if not call.identity.is_allowed(call.caller, "iam:PassRole", role):
        raise LambdaError(
            "AccessDeniedException", f"You are not authorized to perform iam:PassRole on {role}"
        )
    try:
        call.identity.get_role_for(Service.LAMBDA, name)
    except EntityNotFound:
        raise _invalid("The role defined for the function cannot be assumed by Lambda.") from None


async def _get(call: _Call) -> Response:
    function = await run_in_threadpool(call.functions.get, call.target.name)
    return json_response({"Configuration": _describe(function, call.target.arn), "Code": {}})


async def _get_configuration(call: _Call) -> Response:
    function = await run_in_threadpool(call.functions.get, call.target.name)
    return json_response(_describe(function, call.target.arn))


def _page_size(call: _Call) -> int:
    size = call.query.get("MaxItems", str(_MAX_PAGE))
    # The length limit avoids converting absurdly long numbers.
    if not (size.isascii() and size.isdecimal() and len(size) <= 10) or not (
        1 <= int(size) <= _MAX_PAGE_ASKED_FOR
    ):
        raise _invalid(f"MaxItems must be a whole number from 1 to {_MAX_PAGE_ASKED_FOR}.")
    return min(int(size), _MAX_PAGE)


async def _list_versions(call: _Call) -> Response:
    """There is only the latest, so there is never a second page."""
    _page_size(call)
    function = await run_in_threadpool(call.functions.get, call.target.name)
    return json_response({"Versions": [_describe(function, f"{call.target.arn}:{_LATEST}")]})


async def _get_code_signing(call: _Call) -> Response:
    function = await run_in_threadpool(call.functions.get, call.target.name)
    return json_response({"FunctionName": function.name})


async def _list(call: _Call) -> Response:
    size = _page_size(call)
    page = await run_in_threadpool(
        call.functions.list_functions, after=call.query.get("Marker", ""), limit=size
    )
    prefix = call.target.arn
    result: dict[str, object] = {
        "Functions": [_describe(function, prefix + function.name) for function in page.entries]
    }
    if page.truncated:
        result["NextMarker"] = page.entries[-1].name
    return json_response(result)


async def _update_code(call: _Call) -> Response:
    def update() -> Function:
        return call.functions.update_code(call.target.name, _zip_file(call.parameters))

    return json_response(_describe(await run_in_threadpool(update), call.target.arn))


async def _update_configuration(call: _Call) -> Response:
    def update() -> Function:
        _check_runtime(call.parameters)
        if call.parameters.get("Role") is not None:
            _check_role(call, _role(call.parameters))
        return call.functions.update_settings(
            call.target.name, lambda current: _changed(current, call.parameters)
        )

    return json_response(_describe(await run_in_threadpool(update), call.target.arn))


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
_SETTINGS = frozenset(
    {"FunctionName", "Runtime", "Role", "Handler", "Timeout", "MemorySize", "Environment"}
)
# Lambda's defaults, for both creating a function and updating its configuration.
_DEFAULTS: Mapping[str, tuple[object, ...]] = {
    "Description": _NOTHING,
    "Layers": _NOTHING,
    "TracingConfig": ({"Mode": "PassThrough"},),
    "VpcConfig": _NOTHING,
}
_CREATE = _Operation(
    "lambda:CreateFunction",
    _create,
    parameters=_SETTINGS | {"Code"},
    defaults={
        **_DEFAULTS,
        "Architectures": ([_ARCHITECTURE],),
        "PackageType": ("Zip",),
        "Publish": (False,),
        "Tags": _NOTHING,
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
    ("PUT", "configuration"): _Operation(
        "lambda:UpdateFunctionConfiguration",
        _update_configuration,
        # The name is in the path.
        parameters=_SETTINGS - {"FunctionName"},
        defaults=_DEFAULTS,
    ),
    ("GET", "versions"): _Operation(
        "lambda:ListVersionsByFunction",
        _list_versions,
        query=frozenset({"Marker", "MaxItems"}),
    ),
    ("GET", "code-signing-config"): _Operation(
        "lambda:GetFunctionCodeSigningConfig", _get_code_signing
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
            body_sha256=await run_in_threadpool(sha256, body),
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
    signing = _CODE_SIGNING.fullmatch(path)
    if signing:
        return _OPERATIONS.get((method, "code-signing-config")), unquote(signing[1])
    if path == _PREFIX:
        return {"POST": _CREATE, "GET": _LIST}.get(method), ""
    if not path.startswith(f"{_PREFIX}/"):
        return None, ""
    reference, _, rest = path.removeprefix(f"{_PREFIX}/").partition("/")
    if rest == "code-signing-config":
        # It exists only under the newer prefix.
        return None, ""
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
    return await read_body(request, limit, too_long, keep=keep)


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
        if name.startswith("x-amz-") and name not in SIGNING_HEADERS | operation.headers:
            raise _not_implemented(name)
    for name in sorted(query.keys() - operation.query):
        raise _not_implemented(name)
    for name in sorted(parameters.keys() - operation.parameters):
        if parameters[name] not in operation.defaults.get(name, ()):
            raise _not_implemented(name)


# Parameters


def _settings(parameters: _Parameters) -> Settings:
    """For a new function."""
    _text(parameters, "Runtime")
    _check_runtime(parameters)
    return Settings(
        _text(parameters, "Handler"),
        _role(parameters),
        _number(parameters, "Timeout", 3),
        _number(parameters, "MemorySize", 128),
        _variables(parameters),
    )


def _changed(current: Settings, parameters: _Parameters) -> Settings:
    """The settings of a function, with those that the parameters mention replaced."""

    def given(name: str) -> bool:
        return parameters.get(name) is not None

    return Settings(
        _text(parameters, "Handler") if given("Handler") else current.handler,
        _role(parameters) if given("Role") else current.role,
        _number(parameters, "Timeout", current.timeout),
        _number(parameters, "MemorySize", current.memory),
        _variables(parameters) if given("Environment") else current.environment,
    )


def _check_runtime(parameters: _Parameters) -> None:
    if parameters.get("Runtime") is None:
        return
    runtime = _text(parameters, "Runtime")
    if runtime != RUNTIME:
        if _OTHER_RUNTIMES.fullmatch(runtime):
            raise LambdaError("NotImplemented", f"The only Runtime implemented is {RUNTIME}.")
        raise _invalid(f"Runtime must be {RUNTIME}.")


def _role(parameters: _Parameters) -> str:
    """The name of the role that the parameters mention."""
    prefix = entity_arn(Kind.ROLE, "")
    role = _text(parameters, "Role")
    if not role.startswith(prefix) or role == prefix:
        raise _invalid(f"Role must be an ARN that starts with {prefix}")
    return role.removeprefix(prefix)


def _variables(parameters: _Parameters) -> Mapping[str, str]:
    # Only null is as good as nothing. Taking an empty list or string for an empty object would let
    # a malformed update remove every variable.
    environment = parameters.get("Environment")
    if environment is None:
        return {}
    if not isinstance(environment, dict) or environment.keys() - {"Variables"}:
        raise _invalid("Environment may contain only Variables.")
    variables = environment.get("Variables")
    if variables is None:
        return {}
    if not isinstance(variables, dict) or not all(
        isinstance(value, str) for value in variables.values()
    ):
        raise _invalid("The values of environment variables must be strings.")
    return variables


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


def describe_error(error: Exception) -> RequestError:
    """What Lambda says about an error."""
    if isinstance(error, LambdaError):
        return error
    if isinstance(error, RequestError):
        code = SIGNATURE_ERRORS.get(error.code, "InvalidRequestContentException")
        return LambdaError(code, error.message)
    if isinstance(error, InvalidSetting):
        return _invalid(str(error))
    if isinstance(error, FunctionsUnavailable):
        return LambdaError("ServiceException", "This server can't run functions. See its log.")
    if isinstance(error, FunctionsError):
        return LambdaError(_FUNCTIONS_ERRORS[type(error)], str(error))
    return LambdaError("ServiceException", "The request failed because of an internal error.")


def error_response(error: RequestError) -> Response:
    if error.code == "TooManyRequestsException":
        return json_error(error, {"Reason": "ConcurrentInvocationLimitExceeded"})
    return json_error(error)
