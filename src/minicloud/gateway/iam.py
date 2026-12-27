"""IAM's requests: a form in the body names the operation, and the answer is XML.

https://docs.aws.amazon.com/IAM/latest/APIReference/API_Operations.html
"""

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.gateway.errors import IAMError, RequestError
from minicloud.gateway.signature import SignedRequest, authenticate
from minicloud.gateway.times import iso8601
from minicloud.gateway.xml import Content, render
from minicloud.identity import (
    AccessKey,
    AccessKeyInfo,
    DeleteConflict,
    Entity,
    EntityExists,
    EntityNotFound,
    Identity,
    IdentityError,
    InvalidInput,
    Kind,
    LimitExceeded,
    MalformedPolicy,
    Page,
    entity_arn,
)

_NAMESPACE = "https://iam.amazonaws.com/doc/2010-05-08/"
_VERSION = "2010-05-08"

# Enough for the longest policy, with every character escaped. The body has to be read before the
# signature can be checked, so anyone can make the server hold this much.
_MAX_BODY = 1024 * 1024
_MAX_PARAMETERS = 100

_PAGING = frozenset({"Marker", "MaxItems"})
_DEFAULT_PAGE = 100
_MAX_PAGE = 1000

_IDENTITY_ERRORS: dict[type[IdentityError], str] = {
    DeleteConflict: "DeleteConflict",
    EntityExists: "EntityAlreadyExists",
    EntityNotFound: "NoSuchEntity",
    InvalidInput: "ValidationError",
    LimitExceeded: "LimitExceeded",
    MalformedPolicy: "MalformedPolicyDocument",
}

# The errors that signatures lead to, which are named after S3's.
_SIGNATURE_ERRORS = {
    "AccessDenied": "AccessDenied",
    "AuthorizationHeaderMalformed": "SignatureDoesNotMatch",
    "InvalidAccessKeyId": "InvalidClientTokenId",
    "InvalidToken": "InvalidClientTokenId",
    "RequestTimeTooSkewed": "SignatureDoesNotMatch",
    "SignatureDoesNotMatch": "SignatureDoesNotMatch",
}

_SIGNING_HEADERS = ("x-amz-date", "x-amz-content-sha256", "x-amz-security-token")

type Result = list[tuple[str, Content]]


@dataclass(frozen=True)
class _Call:
    identity: Identity
    name: str
    """The user or role that the request is about. Empty when listing them."""
    parameters: Mapping[str, str]

    def page(self) -> tuple[str, int]:
        """Where a list should start, and how many entries it may have."""
        size = self.parameters.get("MaxItems", str(_DEFAULT_PAGE))
        # The length limit avoids converting absurdly long numbers.
        if not (size.isascii() and size.isdecimal() and len(size) <= 10):
            raise IAMError("ValidationError", "MaxItems must be a whole number.")
        if not 1 <= int(size) <= _MAX_PAGE:
            raise IAMError("ValidationError", f"MaxItems must be from 1 to {_MAX_PAGE}.")
        return self.parameters.get("Marker", ""), int(size)


@dataclass(frozen=True)
class _Operation:
    kind: Kind
    handle: Callable[[_Call], Result]
    required: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    defaults: Mapping[str, str] = field(default_factory=dict)
    """Parameters that may only have this value, which asks for what happens anyway."""
    names_owner: bool = True
    """Whether it is about one user or role, named by UserName or RoleName."""
    defaults_to_caller: bool = False
    """Whether leaving out UserName means the user who signed the request."""


# Handlers


def _create_user(call: _Call) -> Result:
    return [("User", _describe(call.identity.create_user(call.name)))]


def _create_role(call: _Call) -> Result:
    role = call.identity.create_role(call.name, call.parameters["AssumeRolePolicyDocument"])
    return [("Role", _describe(role))]


def _update_trust_policy(call: _Call) -> Result:
    call.identity.update_trust_policy(call.name, call.parameters["PolicyDocument"])
    return []


def _get_user(call: _Call) -> Result:
    return [("User", _describe(call.identity.get_entity(Kind.USER, call.name)))]


def _get_role(call: _Call) -> Result:
    return [("Role", _describe(call.identity.get_entity(Kind.ROLE, call.name)))]


def _list_users(call: _Call) -> Result:
    after, limit = call.page()
    page = call.identity.list_entities(Kind.USER, after=after, limit=limit)
    return _list("Users", page, _describe, lambda user: user.name)


def _list_roles(call: _Call) -> Result:
    after, limit = call.page()
    page = call.identity.list_entities(Kind.ROLE, after=after, limit=limit)
    return _list("Roles", page, _describe, lambda role: role.name)


def _delete_user(call: _Call) -> Result:
    call.identity.delete_entity(Kind.USER, call.name)
    return []


def _delete_role(call: _Call) -> Result:
    call.identity.delete_entity(Kind.ROLE, call.name)
    return []


def _create_access_key(call: _Call) -> Result:
    key, info = call.identity.create_access_key(call.name)
    return [("AccessKey", [*_describe_key(info), ("SecretAccessKey", key.secret)])]


def _list_access_keys(call: _Call) -> Result:
    after, limit = call.page()
    page = call.identity.list_access_keys(call.name, after=after, limit=limit)
    return _list("AccessKeyMetadata", page, _describe_key, lambda key: key.id)


def _delete_access_key(call: _Call) -> Result:
    call.identity.delete_access_key(call.name, call.parameters["AccessKeyId"])
    return []


def _nothing(kind: Kind, name: str) -> _Operation:
    """An operation that lists something that users and roles never have here."""

    def list_(call: _Call) -> Result:
        call.page()
        call.identity.get_entity(kind, call.name)
        return [(name, []), ("IsTruncated", "false")]

    return _Operation(kind, list_, optional=_PAGING)


def _policy_operations(kind: Kind, prefix: str) -> dict[str, _Operation]:
    """The four operations on inline policies, which are the same for users and roles."""

    def put(call: _Call) -> Result:
        call.identity.put_policy(
            kind, call.name, call.parameters["PolicyName"], call.parameters["PolicyDocument"]
        )
        return []

    def get(call: _Call) -> Result:
        name = call.parameters["PolicyName"]
        document = call.identity.get_policy(kind, call.name, name)
        return [
            (f"{prefix}Name", call.name),
            ("PolicyName", name),
            ("PolicyDocument", quote(document, safe="")),
        ]

    def list_(call: _Call) -> Result:
        after, limit = call.page()
        page = call.identity.list_policies(kind, call.name, after=after, limit=limit)
        return _list("PolicyNames", page, str, str)

    def delete(call: _Call) -> Result:
        call.identity.delete_policy(kind, call.name, call.parameters["PolicyName"])
        return []

    name = frozenset({"PolicyName"})
    return {
        f"Put{prefix}Policy": _Operation(kind, put, required=name | {"PolicyDocument"}),
        f"Get{prefix}Policy": _Operation(kind, get, required=name),
        f"List{prefix}Policies": _Operation(kind, list_, optional=_PAGING),
        f"Delete{prefix}Policy": _Operation(kind, delete, required=name),
    }


_DEFAULT_PATH = {"Path": "/"}
_MAX_SESSION = "3600"
"""In seconds. AWS's default."""

_OPERATIONS = {
    "CreateUser": _Operation(Kind.USER, _create_user, defaults=_DEFAULT_PATH),
    "GetUser": _Operation(Kind.USER, _get_user, defaults_to_caller=True),
    "ListUsers": _Operation(Kind.USER, _list_users, optional=_PAGING, names_owner=False),
    "DeleteUser": _Operation(Kind.USER, _delete_user),
    "CreateAccessKey": _Operation(Kind.USER, _create_access_key, defaults_to_caller=True),
    "ListAccessKeys": _Operation(
        Kind.USER, _list_access_keys, optional=_PAGING, defaults_to_caller=True
    ),
    "DeleteAccessKey": _Operation(
        Kind.USER,
        _delete_access_key,
        required=frozenset({"AccessKeyId"}),
        defaults_to_caller=True,
    ),
    "CreateRole": _Operation(
        Kind.ROLE,
        _create_role,
        required=frozenset({"AssumeRolePolicyDocument"}),
        defaults={**_DEFAULT_PATH, "MaxSessionDuration": _MAX_SESSION},
    ),
    "GetRole": _Operation(Kind.ROLE, _get_role),
    "ListRoles": _Operation(Kind.ROLE, _list_roles, optional=_PAGING, names_owner=False),
    "UpdateAssumeRolePolicy": _Operation(
        Kind.ROLE, _update_trust_policy, required=frozenset({"PolicyDocument"})
    ),
    "DeleteRole": _Operation(Kind.ROLE, _delete_role),
    "ListAttachedRolePolicies": _nothing(Kind.ROLE, "AttachedPolicies"),
    "ListInstanceProfilesForRole": _nothing(Kind.ROLE, "InstanceProfiles"),
    "ListGroupsForUser": _nothing(Kind.USER, "Groups"),
    **_policy_operations(Kind.USER, "User"),
    **_policy_operations(Kind.ROLE, "Role"),
}
_OWNER_PARAMETERS = {Kind.USER: "UserName", Kind.ROLE: "RoleName"}


# Requests


def is_likely(signed: SignedRequest) -> bool:
    """Whether a request that doesn't say which service it is for looks like one for IAM.

    S3 has no operation with this method and path.
    """
    return signed.method == "POST" and signed.raw_path == b"/"


def unidentified_error(signed: SignedRequest) -> IAMError:
    """What to say to such a request, which has no usable Authorization header."""
    if signed.header("authorization") is None:
        return IAMError("MissingAuthenticationToken", "The request must be signed.")
    return IAMError("IncompleteSignature", "The Authorization header is not valid.")


async def respond(
    request: Request, signed: SignedRequest, identity: Identity, region: str, request_id: str
) -> Response:
    body = await _read_body(request)
    caller = await run_in_threadpool(
        authenticate,
        signed,
        identity,
        region,
        datetime.now(UTC),
        body_sha256=hashlib.sha256(body).hexdigest(),
    )
    if request.method != "POST" or signed.raw_path != b"/" or signed.query_string:
        raise IAMError("NotImplemented", "Requests must be a POST to / with a form as the body.")
    for name in request.headers:
        if name.startswith("x-amz-") and name not in _SIGNING_HEADERS:
            raise IAMError("NotImplemented", f"The header {name!a} is not implemented.")
    parameters = _parse_form(body)
    action = parameters.pop("Action", None)
    if action is None:
        raise IAMError("MissingAction", "The request has no Action.")
    result = await run_in_threadpool(_perform, identity, caller, action, parameters)

    content: Result = [("ResponseMetadata", [("RequestId", request_id)])]
    if result:
        content.insert(0, (f"{action}Result", result))
    return Response(
        render(f"{action}Response", content, namespace=_NAMESPACE), media_type="text/xml"
    )


async def _read_body(request: Request) -> bytes:
    too_long = IAMError("ValidationError", f"A request may have {_MAX_BODY} bytes.")
    if int(request.headers.get("content-length", "0")) > _MAX_BODY:
        raise too_long
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            raise too_long
    return bytes(body)


def _parse_form(body: bytes) -> dict[str, str]:
    try:
        pairs = parse_qsl(
            body.decode(),
            keep_blank_values=True,
            strict_parsing=bool(body),
            errors="strict",
            max_num_fields=_MAX_PARAMETERS,
        )
    except ValueError:
        raise IAMError("ValidationError", "The body is not a valid form.") from None
    parameters = dict(pairs)
    if len(parameters) != len(pairs):
        raise IAMError("ValidationError", "A parameter was given twice.")
    return parameters


def _perform(
    identity: Identity, caller: AccessKey, action: str, parameters: dict[str, str]
) -> Result:
    operation = _OPERATIONS.get(action)
    if operation is None or parameters.pop("Version", None) != _VERSION:
        raise IAMError("NotImplemented", "This operation is not implemented.")
    owner = _OWNER_PARAMETERS[operation.kind]
    known = operation.required | operation.optional
    if operation.names_owner:
        known |= {owner}
    unknown = sorted(
        name
        for name in parameters.keys() - known
        if name not in operation.defaults or parameters[name] != operation.defaults[name]
    )
    if unknown:
        raise IAMError(
            "NotImplemented",
            f"The parameter {unknown[0]!a} is not implemented, or not with this value.",
        )

    name = parameters.get(owner)
    if name is None and operation.defaults_to_caller:
        name = caller.user
    if name is None and operation.names_owner:
        raise IAMError("ValidationError", f"{owner} is required.")
    if not identity.is_allowed(caller, f"iam:{action}", entity_arn(operation.kind, name or "")):
        raise IAMError("AccessDenied", f"You are not authorized to perform iam:{action}.")
    missing = sorted(operation.required - parameters.keys())
    if missing:
        raise IAMError("ValidationError", f"{missing[0]} is required.")
    return operation.handle(_Call(identity, name or "", parameters))


# Responses


def _describe(entity: Entity) -> Result:
    prefix = "User" if entity.kind is Kind.USER else "Role"
    result: Result = [
        ("Path", "/"),
        (f"{prefix}Name", entity.name),
        (f"{prefix}Id", entity.id),
        ("Arn", entity_arn(entity.kind, entity.name)),
        ("CreateDate", iso8601(entity.created_at)),
    ]
    if entity.trust_policy is not None:
        result.append(("MaxSessionDuration", _MAX_SESSION))
        result.append(("AssumeRolePolicyDocument", quote(entity.trust_policy, safe="")))
    return result


def _describe_key(key: AccessKeyInfo) -> Result:
    return [
        ("UserName", key.user),
        ("AccessKeyId", key.id),
        ("Status", "Active"),
        ("CreateDate", iso8601(key.created_at)),
    ]


def _list[T](
    name: str, page: Page[T], describe: Callable[[T], Content], marker: Callable[[T], str]
) -> Result:
    result: Result = [
        (name, [("member", describe(entry)) for entry in page.entries]),
        ("IsTruncated", page.truncated),
    ]
    if page.truncated:
        result.append(("Marker", marker(page.entries[-1])))
    return result


def describe_error(error: Exception) -> RequestError:
    """What IAM says about an error."""
    if isinstance(error, IAMError):
        return error
    if isinstance(error, RequestError) and error.code in _SIGNATURE_ERRORS:
        return IAMError(_SIGNATURE_ERRORS[error.code], error.message)
    if isinstance(error, IdentityError):
        return IAMError(_IDENTITY_ERRORS[type(error)], str(error))
    return IAMError("ServiceFailure", "The request failed because of an internal error.")


def render_error(error: RequestError, request_id: str) -> bytes:
    fault = "Sender" if error.status < 500 else "Receiver"
    return render(
        "ErrorResponse",
        [
            ("Error", [("Type", fault), ("Code", error.code), ("Message", error.message)]),
            ("RequestId", request_id),
        ],
        namespace=_NAMESPACE,
    )
