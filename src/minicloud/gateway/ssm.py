"""Systems Manager's requests about parameters: JSON, with the operation in a header.

https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_Operations.html
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.gateway.errors import RequestError, SSMError
from minicloud.gateway.json_api import (
    SIGNING_HEADERS,
    invalid,
    not_implemented,
    page_token,
    parse_parameters,
    read_body,
    read_page_token,
    refuse_unknown,
    service_code,
    sha256,
    text,
)
from minicloud.gateway.signature import SignedRequest, authenticate, is_known
from minicloud.identity import AccessKey, Identity
from minicloud.parameters import (
    InvalidParameter,
    Parameter,
    ParameterExists,
    ParameterNotFound,
    Parameters,
    ParametersError,
    TooManyLevels,
    TooManyParameters,
    check_name,
)

_TARGET = "x-amz-target"
_PREFIX = "AmazonSSM."
_CONTENT_TYPE = "application/x-amz-json-1.1"
# Far more than the longest value needs, even if each character of it takes six in JSON.
_MAX_BODY = 256 * 1024
_MAX_NAMES = 10
_MAX_PAGE = 50
_MAX_FILTER_VALUES = 50

# Whether it is a secret.
_TYPES = {"String": False, "SecureString": True}
# In place of the encrypted value, which AWS returns.
_HIDDEN = "This is a SecureString. Set WithDecryption to see it."
# The provider reads this. There is no such key.
_KEY = "alias/aws/ssm"
_FILTER_KEYS = ("Name", "Type", "KeyId", "Path", "Label", "Tier", "DataType")
_FILTER_OPTIONS = ("Equals", "BeginsWith", "Contains", "Recursive", "OneLevel")

_PARAMETERS_ERRORS: dict[type[ParametersError], str] = {
    InvalidParameter: "ValidationException",
    ParameterExists: "ParameterAlreadyExists",
    ParameterNotFound: "ParameterNotFound",
    TooManyLevels: "HierarchyLevelLimitExceededException",
    TooManyParameters: "ParameterLimitExceeded",
}


@dataclass(frozen=True)
class _Call:
    parameters: Parameters
    given: Mapping[str, Any]
    """What is in the request's JSON."""
    authorise: Callable[[str], None]
    """Refuses unless the caller may perform the operation on an ARN."""


@dataclass(frozen=True)
class _Operation:
    handle: Callable[[_Call], object]
    """Returns the answer. It must call `authorise` before anything else that uses a parameter."""
    known: frozenset[str]
    """What the request may have. Anything else is refused."""


@dataclass(frozen=True)
class _Reference:
    """What a request to read something calls it: a name or an ARN."""

    arn: str
    names: tuple[str, ...]
    """What it can mean, the likeliest first. Names with and without a / share an ARN."""
    selector: str
    """A version or label, if there is one."""


# Handlers


def _put(call: _Call) -> object:
    name = _name(call.given, "Name")
    call.authorise(call.parameters.arn(name))
    for option, only in {"Tier": "Standard", "DataType": "text", "AllowedPattern": ""}.items():
        if text(call.given, option, only) != only:
            raise not_implemented(option)
    secret = None
    if "Type" in call.given:
        kind = text(call.given, "Type")
        if kind == "StringList":
            raise not_implemented(kind)
        if kind not in _TYPES:
            raise invalid(f"Type must be {' or '.join(_TYPES)}.")
        secret = _TYPES[kind]
    version = call.parameters.put(
        name,
        text(call.given, "Value"),
        secret=secret,
        description=text(call.given, "Description") if "Description" in call.given else None,
        overwrite=_boolean(call.given, "Overwrite"),
    )
    return {"Version": version, "Tier": "Standard"}


def _get(call: _Call) -> object:
    decrypt = _boolean(call.given, "WithDecryption")
    wanted = _reference(call, text(call.given, "Name"))
    call.authorise(wanted.arn)
    _refuse_selector(wanted)
    for name in wanted.names:
        check_name(name)
    found = {parameter.name: parameter for parameter in call.parameters.find(wanted.names)}
    for name in wanted.names:
        if name in found:
            return {"Parameter": _with_value(call, found[name], decrypt=decrypt)}
    raise ParameterNotFound(f"There is no parameter {wanted.names[0]}.")


def _get_several(call: _Call) -> object:
    decrypt = _boolean(call.given, "WithDecryption")
    identifiers = call.given.get("Names")
    if not isinstance(identifiers, list) or not 1 <= len(identifiers) <= _MAX_NAMES:
        raise invalid(f"Names must be a list of 1 to {_MAX_NAMES} names.")
    wanted = {
        identifier: _reference(call, identifier)
        for identifier in (text({"Names": entry}, "Names") for entry in identifiers)
    }
    for reference in wanted.values():
        call.authorise(reference.arn)
    for reference in wanted.values():
        _refuse_selector(reference)
    every_name = [name for reference in wanted.values() for name in reference.names]
    existing = {parameter.name: parameter for parameter in call.parameters.find(every_name)}
    found: dict[str, Parameter] = {}
    missing = []
    for identifier, reference in wanted.items():
        # Names that no parameter can have are missing too.
        name = next((name for name in reference.names if name in existing), None)
        if name is None:
            missing.append(identifier)
        else:
            found[name] = existing[name]
    return {
        "Parameters": [_with_value(call, found[name], decrypt=decrypt) for name in sorted(found)],
        "InvalidParameters": missing,
    }


def _describe(call: _Call) -> object:
    call.authorise("*")
    size = call.given.get("MaxResults", _MAX_PAGE)
    # A boolean is a number in Python, but not in JSON.
    if type(size) is not int or not 1 <= size <= _MAX_PAGE:
        raise invalid(f"MaxResults must be a whole number from 1 to {_MAX_PAGE}.")
    after = read_page_token(text(call.given, "NextToken")) if "NextToken" in call.given else ""
    if after is None:
        raise SSMError("InvalidNextToken", "NextToken is not valid.")
    page = call.parameters.list_parameters(
        names=_names_in_filter(call.given.get("ParameterFilters")), after=after, limit=size
    )
    answer: dict[str, object] = {"Parameters": [_without_value(call, one) for one in page.entries]}
    if page.truncated:
        answer["NextToken"] = page_token(page.entries[-1].name)
    return answer


def _delete(call: _Call) -> object:
    name = _name(call.given, "Name")
    call.authorise(call.parameters.arn(name))
    call.parameters.delete(name)
    return {}


def _list_tags(call: _Call) -> object:
    """There are none, but the provider asks whenever it reads a parameter."""
    if text(call.given, "ResourceType") != "Parameter":
        raise not_implemented("ResourceType")
    name = _name(call.given, "ResourceId")
    call.authorise(call.parameters.arn(name))
    try:
        call.parameters.get(name)
    except ParameterNotFound as error:
        raise SSMError("InvalidResourceId", str(error)) from None
    return {"TagList": []}


_OPERATIONS = {
    "DeleteParameter": _Operation(_delete, frozenset({"Name"})),
    "DescribeParameters": _Operation(
        _describe, frozenset({"MaxResults", "NextToken", "ParameterFilters"})
    ),
    "GetParameter": _Operation(_get, frozenset({"Name", "WithDecryption"})),
    "GetParameters": _Operation(_get_several, frozenset({"Names", "WithDecryption"})),
    "ListTagsForResource": _Operation(_list_tags, frozenset({"ResourceId", "ResourceType"})),
    "PutParameter": _Operation(
        _put,
        frozenset(
            {
                "AllowedPattern",
                "DataType",
                "Description",
                "Name",
                "Overwrite",
                "Tier",
                "Type",
                "Value",
            }
        ),
    ),
}


# Requests


class SsmApi:
    def __init__(self, identity: Identity, parameters: Parameters, region: str) -> None:
        self._identity = identity
        self._parameters = parameters
        self._region = region

    async def respond(self, request: Request, signed: SignedRequest) -> Response:
        known = await run_in_threadpool(is_known, signed, self._identity)
        too_long = SSMError(
            "RequestEntityTooLargeException", f"A request may have {_MAX_BODY} bytes."
        )
        body = await read_body(request, _MAX_BODY, too_long, keep=known)
        return _json(await run_in_threadpool(self._perform, request, signed, body))

    def _perform(self, request: Request, signed: SignedRequest, body: bytes) -> object:
        caller = authenticate(
            signed, self._identity, self._region, datetime.now(UTC), body_sha256=sha256(body)
        )
        target = request.headers.get(_TARGET, "")
        action = target.removeprefix(_PREFIX)
        operation = _OPERATIONS.get(action) if target.startswith(_PREFIX) else None
        if (
            operation is None
            or request.method != "POST"
            or signed.raw_path != b"/"
            or signed.query_string
        ):
            raise SSMError("NotImplemented", "This operation is not implemented.")
        for header in request.headers:
            if header.startswith("x-amz-") and header not in SIGNING_HEADERS | {_TARGET}:
                raise not_implemented(header)
        given = parse_parameters(body)
        refuse_unknown(given, operation.known)

        def authorise(arn: str) -> None:
            self._authorise(caller, f"ssm:{action}", arn)

        return operation.handle(_Call(self._parameters, given, authorise))

    def _authorise(self, caller: AccessKey, action: str, arn: str) -> None:
        if not self._identity.is_allowed(caller, action, arn):
            raise SSMError(
                "AccessDeniedException", f"You are not authorized to perform {action} on {arn}."
            )


# Parameters


def _name(given: Mapping[str, Any], key: str) -> str:
    """Of one parameter, which may not be an ARN."""
    # AWS: "The service removes any spaces specified for the beginning or end".
    name = text(given, key).strip(" ")
    check_name(name)
    return name


def _reference(call: _Call, identifier: str) -> _Reference:
    identifier = identifier.strip(" ")
    prefix = call.parameters.arn("")
    if not identifier.startswith("arn:"):
        name, _, selector = identifier.partition(":")
        return _Reference(call.parameters.arn(name), (name,), selector)
    if not identifier.startswith(prefix):
        # Something in another region or account, which nobody has shared.
        return _Reference(identifier, (identifier,), "")
    name, _, selector = identifier.removeprefix(prefix).partition(":")
    # Only a path has a / in it, and that starts with another.
    names = (f"/{name}",) if "/" in name else (name, f"/{name}")
    return _Reference(prefix + name, names, selector)


def _refuse_selector(reference: _Reference) -> None:
    if reference.selector:
        raise not_implemented("The version or label of a parameter")


def _names_in_filter(filters: object) -> list[str] | None:
    """The names that DescribeParameters is asked for, or None if there is no filter."""
    if filters is None or filters == []:
        return None
    if not isinstance(filters, list) or not all(isinstance(entry, dict) for entry in filters):
        raise invalid("ParameterFilters must be a list of structures.")
    if len(filters) > 1:
        raise not_implemented("More than one filter")
    given = {name: value for name, value in filters[0].items() if value is not None}
    refuse_unknown(given, frozenset({"Key", "Option", "Values"}))
    key, option = text(given, "Key"), text(given, "Option", "Equals")
    if key not in _FILTER_KEYS and not key.startswith("tag:"):
        raise SSMError("InvalidFilterKey", "The filter's Key is not valid.")
    if option not in _FILTER_OPTIONS:
        raise SSMError("InvalidFilterOption", "The filter's Option is not valid.")
    if key != "Name" or option != "Equals":
        raise not_implemented("This filter")
    values = given.get("Values")
    if not isinstance(values, list) or not 1 <= len(values) <= _MAX_FILTER_VALUES:
        raise SSMError(
            "InvalidFilterValue", f"A filter needs from 1 to {_MAX_FILTER_VALUES} Values."
        )
    return [text({"Values": value}, "Values").strip(" ") for value in values]


def _boolean(given: Mapping[str, Any], name: str) -> bool:
    value = given.get(name, False)
    if not isinstance(value, bool):
        raise invalid(f"{name} must be true or false.")
    return value


# Responses


def _with_value(call: _Call, parameter: Parameter, *, decrypt: bool) -> dict[str, object]:
    hidden = parameter.secret and not decrypt
    return {**_summary(call, parameter), "Value": _HIDDEN if hidden else parameter.value}


def _without_value(call: _Call, parameter: Parameter) -> dict[str, object]:
    described = {**_summary(call, parameter), "Policies": [], "Tier": "Standard"}
    if parameter.description:
        described["Description"] = parameter.description
    if parameter.secret:
        described["KeyId"] = _KEY
    return described


def _summary(call: _Call, parameter: Parameter) -> dict[str, object]:
    """What all answers about a parameter have in common."""
    return {
        "ARN": call.parameters.arn(parameter.name),
        "DataType": "text",
        "LastModifiedDate": parameter.modified_at.timestamp(),
        "Name": parameter.name,
        "Type": "SecureString" if parameter.secret else "String",
        "Version": parameter.version,
    }


def _json(content: object) -> Response:
    return Response(json.dumps(content), media_type=_CONTENT_TYPE)


def describe_error(error: Exception) -> RequestError:
    """What Systems Manager says about an error."""
    if isinstance(error, SSMError):
        return error
    if isinstance(error, RequestError):
        return SSMError(service_code(error), error.message)
    if isinstance(error, ParametersError):
        return SSMError(_PARAMETERS_ERRORS[type(error)], str(error))
    return SSMError("InternalServerError", "The request failed because of an internal error.")


def error_response(error: RequestError) -> Response:
    return Response(
        json.dumps({"__type": error.code, "message": error.message}),
        error.status,
        {**error.headers, "x-amzn-errortype": error.code},
        _CONTENT_TYPE,
    )
