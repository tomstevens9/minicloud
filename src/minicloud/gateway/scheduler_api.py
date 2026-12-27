"""EventBridge Scheduler's requests: paths name the schedule, and the parameters are JSON.

https://docs.aws.amazon.com/scheduler/latest/APIReference/API_Operations.html
"""

import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.events import (
    GROUP,
    InvalidSchedule,
    Schedule,
    ScheduleError,
    ScheduleExists,
    ScheduleNotFound,
    Schedules,
    ScheduleSettings,
    check_schedule_name,
)
from minicloud.functions import FunctionsError, check_name
from minicloud.gateway.errors import RequestError, SchedulerError
from minicloud.gateway.json_api import (
    SIGNING_HEADERS,
    invalid,
    json_response,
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

_PATH = "/schedules"
# The input may have 256 KB, and each character of it can take up to six in JSON.
_MAX_BODY = 2 * 1024 * 1024
_MAX_PAGE = 100
_STATES = {"ENABLED": True, "DISABLED": False}

_SCHEDULE_ERRORS: dict[type[ScheduleError], str] = {
    InvalidSchedule: "ValidationException",
    ScheduleExists: "ConflictException",
    ScheduleNotFound: "ResourceNotFoundException",
}

type _Parameters = Mapping[str, Any]


@dataclass(frozen=True)
class _Call:
    schedules: Schedules
    identity: Identity
    region: str
    caller: AccessKey
    name: str
    """Empty for ListSchedules."""
    query: Mapping[str, str]
    parameters: _Parameters


@dataclass(frozen=True)
class _Operation:
    action: str
    handle: Callable[[_Call], Response]
    """It may block on the disk."""
    query: frozenset[str] = frozenset()
    """Query parameters it understands. Any other is refused."""
    parameters: frozenset[str] = frozenset()
    """What its JSON may have. Anything else is refused."""


# Handlers


def _create(call: _Call) -> Response:
    settings = _settings(call)
    # boto3 always sends a token. Without one, nothing can be a repetition of this request.
    token = text(call.parameters, "ClientToken", uuid.uuid4().hex)
    call.schedules.create(call.name, settings, token)
    return json_response({"ScheduleArn": call.schedules.arn(call.name)})


def _update(call: _Call) -> Response:
    call.schedules.update(call.name, _settings(call))
    return json_response({"ScheduleArn": call.schedules.arn(call.name)})


def _get(call: _Call) -> Response:
    schedule = call.schedules.get(call.name)
    settings = schedule.settings
    target = {
        "Arn": _function_arn(call.region, settings.function),
        "RoleArn": entity_arn(Kind.ROLE, settings.role),
    }
    if settings.input is not None:
        target["Input"] = settings.input
    description = {
        **_summary(call, schedule),
        "ActionAfterCompletion": "DELETE" if settings.delete_when_finished else "NONE",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ScheduleExpression": settings.expression,
        "ScheduleExpressionTimezone": settings.time_zone,
        "Target": target,
    }
    if settings.description:
        description["Description"] = settings.description
    return json_response(description)


def _list(call: _Call) -> Response:
    size = call.query.get("MaxResults", str(_MAX_PAGE))
    # The length limit avoids converting absurdly long numbers.
    if not re.fullmatch(r"[0-9]{1,3}", size) or not 1 <= int(size) <= _MAX_PAGE:
        raise invalid(f"MaxResults must be a whole number from 1 to {_MAX_PAGE}.")
    prefix = call.query.get("NamePrefix", "")
    if prefix:
        check_schedule_name(prefix)
    state = call.query.get("State")
    if state is not None and state not in _STATES:
        raise invalid("State must be ENABLED or DISABLED.")
    token = call.query.get("NextToken")
    after = "" if token is None else read_page_token(token)
    if after is None:
        raise invalid("NextToken is not valid.")
    page = call.schedules.list_schedules(
        prefix=prefix,
        enabled=None if state is None else _STATES[state],
        after=after,
        limit=int(size),
    )
    result: dict[str, object] = {
        "Schedules": [
            {
                **_summary(call, schedule),
                "Target": {"Arn": _function_arn(call.region, schedule.settings.function)},
            }
            for schedule in page.entries
        ]
    }
    if page.truncated:
        result["NextToken"] = page_token(page.entries[-1].name)
    return json_response(result)


def _delete(call: _Call) -> Response:
    call.schedules.delete(call.name)
    return json_response({})


_SETTINGS = frozenset(
    {
        "ActionAfterCompletion",
        "ClientToken",
        "Description",
        "FlexibleTimeWindow",
        "GroupName",
        "ScheduleExpression",
        "ScheduleExpressionTimezone",
        "State",
        "Target",
    }
)
_LIST = _Operation(
    "scheduler:ListSchedules",
    _list,
    query=frozenset({"MaxResults", "NamePrefix", "NextToken", "ScheduleGroup", "State"}),
)
_OPERATIONS = {
    "POST": _Operation("scheduler:CreateSchedule", _create, parameters=_SETTINGS),
    "PUT": _Operation("scheduler:UpdateSchedule", _update, parameters=_SETTINGS),
    "GET": _Operation("scheduler:GetSchedule", _get, query=frozenset({"groupName"})),
    "DELETE": _Operation(
        "scheduler:DeleteSchedule", _delete, query=frozenset({"groupName", "clientToken"})
    ),
}


# Requests


class SchedulerApi:
    def __init__(self, identity: Identity, schedules: Schedules, region: str) -> None:
        self._identity = identity
        self._schedules = schedules
        self._region = region

    async def respond(self, request: Request, signed: SignedRequest) -> Response:
        known = await run_in_threadpool(is_known, signed, self._identity)
        too_long = SchedulerError(
            "RequestEntityTooLargeException", f"A request may have {_MAX_BODY} bytes."
        )
        body = await read_body(request, _MAX_BODY, too_long, keep=known)
        return await run_in_threadpool(self._perform, request, signed, body)

    def _perform(self, request: Request, signed: SignedRequest, body: bytes) -> Response:
        caller = authenticate(
            signed, self._identity, self._region, datetime.now(UTC), body_sha256=sha256(body)
        )
        operation, name = _choose(request.method, signed.raw_path)
        if operation is None:
            raise SchedulerError("NotImplemented", "This operation is not implemented.")
        parameters = parse_parameters(body) if operation.parameters else {}
        query = parse_query(signed.query_string)
        if operation is _LIST:
            group = query.get("ScheduleGroup", GROUP)
        elif operation.parameters:
            group = text(parameters, "GroupName", GROUP)
        else:
            group = query.get("groupName", GROUP)
        # They become part of an ARN.
        check_schedule_name(group)
        resource = "*"
        if operation is not _LIST:
            check_schedule_name(name)
            resource = self._schedules.arn(name, group)
        if not self._identity.is_allowed(caller, operation.action, resource):
            raise SchedulerError(
                "AccessDeniedException", f"You are not authorized to perform {operation.action}."
            )
        for header in request.headers:
            if header.startswith("x-amz-") and header not in SIGNING_HEADERS:
                raise not_implemented(header)
        refuse_unknown(query, operation.query)
        refuse_unknown(parameters, operation.parameters)
        if group != GROUP:
            raise ScheduleNotFound(f"There is no schedule group {group}. The only one is {GROUP}.")
        return operation.handle(
            _Call(self._schedules, self._identity, self._region, caller, name, query, parameters)
        )


def _choose(method: str, raw_path: bytes) -> tuple[_Operation | None, str]:
    """The operation, and the schedule that the path names."""
    path = raw_path.decode("latin-1")
    if path.rstrip("/") == _PATH:
        return (_LIST if method == "GET" else None), ""
    prefix, _, name = path.rpartition("/")
    return (_OPERATIONS.get(method) if prefix == _PATH else None), unquote(name)


# Parameters


def _settings(call: _Call) -> ScheduleSettings:
    parameters = call.parameters
    window = _structure(parameters, "FlexibleTimeWindow")
    mode = _choice(window, "Mode", {"OFF": False, "FLEXIBLE": True})
    if mode or window.keys() != {"Mode"}:
        raise not_implemented("FlexibleTimeWindow")
    target = _structure(parameters, "Target")
    refuse_unknown(target, frozenset({"Arn", "RoleArn", "Input"}))
    return ScheduleSettings(
        expression=text(parameters, "ScheduleExpression"),
        time_zone=text(parameters, "ScheduleExpressionTimezone", "UTC"),
        function=_function(text(target, "Arn"), call.region),
        role=_role(call, text(target, "RoleArn")),
        input=text(target, "Input") if "Input" in target else None,
        description=text(parameters, "Description", ""),
        enabled=_choice(parameters, "State", _STATES, "ENABLED"),
        delete_when_finished=_choice(
            parameters, "ActionAfterCompletion", {"NONE": False, "DELETE": True}, "NONE"
        ),
    )


def _function(arn: str, region: str) -> str:
    """The name of the function that a target's ARN means."""
    fields = arn.split(":", 5)
    if len(fields) < 6 or fields[0] != "arn" or not fields[5]:
        raise invalid("The target's Arn is not valid.")
    if fields[2] != "lambda":
        raise not_implemented("A target other than a function")
    prefix = _function_arn(region, "")
    if not arn.startswith(prefix):
        raise invalid(f"The Arn of a function must start with {prefix}")
    name, _, qualifier = arn.removeprefix(prefix).partition(":")
    if qualifier:
        raise not_implemented("The version or alias of a function")
    try:
        check_name(name)
    except FunctionsError as error:
        raise invalid(str(error)) from None
    return name


def _role(call: _Call, arn: str) -> str:
    """The name of a role that the caller may give to a schedule."""
    prefix = entity_arn(Kind.ROLE, "")
    name = arn.removeprefix(prefix)
    if not arn.startswith(prefix) or not name:
        raise invalid(f"RoleArn must start with {prefix}")
    # Before looking for it, so that a refusal doesn't reveal whether it exists.
    if not call.identity.is_allowed(call.caller, "iam:PassRole", arn):
        raise SchedulerError(
            "AccessDeniedException", f"You are not authorized to perform iam:PassRole on {arn}"
        )
    try:
        call.identity.get_role_for(Service.SCHEDULER, name)
    except EntityNotFound as error:
        raise invalid(str(error)) from None
    return name


def _function_arn(region: str, name: str) -> str:
    return f"arn:aws:lambda:{region}:{ACCOUNT}:function:{name}"


def _structure(parameters: _Parameters, name: str) -> dict[str, Any]:
    value = parameters.get(name)
    if not isinstance(value, dict):
        raise invalid(f"{name} is required, and must be a structure.")
    return {key: entry for key, entry in value.items() if entry is not None}


def _choice(
    parameters: _Parameters, name: str, choices: Mapping[str, bool], default: str | None = None
) -> bool:
    value = text(parameters, name, default)
    if value not in choices:
        raise invalid(f"{name} must be {' or '.join(choices)}.")
    return choices[value]


# Responses


def _summary(call: _Call, schedule: Schedule) -> dict[str, object]:
    """What GetSchedule and ListSchedules have in common."""
    return {
        "Arn": call.schedules.arn(schedule.name),
        "CreationDate": schedule.created_at.timestamp(),
        "GroupName": GROUP,
        "LastModificationDate": schedule.modified_at.timestamp(),
        "Name": schedule.name,
        "State": "ENABLED" if schedule.settings.enabled else "DISABLED",
    }


def describe_error(error: Exception) -> RequestError:
    """What Scheduler says about an error."""
    if isinstance(error, SchedulerError):
        return error
    if isinstance(error, RequestError):
        return SchedulerError(service_code(error), error.message)
    if isinstance(error, ScheduleError):
        return SchedulerError(_SCHEDULE_ERRORS[type(error)], str(error))
    return SchedulerError(
        "InternalServerException", "The request failed because of an internal error."
    )
