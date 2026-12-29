"""The ASGI application: one request in, one response and one log line out."""

import functools
import json
import logging
import time
import traceback
import uuid
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from minicloud.databases import Databases, DatabasesError, DatabasesUnavailable
from minicloud.events import ScheduleError, Schedules
from minicloud.functions import Functions, FunctionsError, FunctionsUnavailable
from minicloud.gateway import ecr, ecs, iam, lambda_api, rds, registry_api, scheduler_api, ssm
from minicloud.gateway.call import Call, arn
from minicloud.gateway.errors import RequestError, S3Error
from minicloud.gateway.json_api import json_error
from minicloud.gateway.routing import check_headers, choose_operation, parse_query, parse_target
from minicloud.gateway.signature import SignedRequest, authenticate, signed_service
from minicloud.gateway.target_api import error_response
from minicloud.gateway.xml import render
from minicloud.identity import Identity, IdentityError
from minicloud.parameters import Parameters, ParametersError
from minicloud.registry import Registry, RegistryError
from minicloud.request_body import TrackedReceive, finish_body
from minicloud.services import Services, ServicesError
from minicloud.storage import (
    BucketExists,
    BucketNotEmpty,
    BucketNotFound,
    InsufficientStorage,
    InvalidBucketName,
    InvalidKey,
    InvalidNotifications,
    KeyTooLong,
    MetadataTooLarge,
    ObjectExists,
    ObjectNotFound,
    PartNotFound,
    PartsOutOfOrder,
    PartTooSmall,
    Storage,
    StorageError,
    UploadNotFound,
)

_STORAGE_ERRORS: dict[type[StorageError], str] = {
    BucketExists: "BucketAlreadyOwnedByYou",
    BucketNotEmpty: "BucketNotEmpty",
    BucketNotFound: "NoSuchBucket",
    InsufficientStorage: "InsufficientStorage",
    InvalidBucketName: "InvalidBucketName",
    # AWS says such keys are not valid, but not which error they get.
    InvalidKey: "InvalidURI",
    KeyTooLong: "KeyTooLongError",
    MetadataTooLarge: "MetadataTooLarge",
    # Only a conditional upload can fail like this.
    ObjectExists: "PreconditionFailed",
    ObjectNotFound: "NoSuchKey",
    PartNotFound: "InvalidPart",
    PartsOutOfOrder: "InvalidPartOrder",
    PartTooSmall: "EntityTooSmall",
    UploadNotFound: "NoSuchUpload",
}

_log = logging.getLogger("minicloud.requests")


_TARGET_APIS = {"ecr": ecr, "ecs": ecs, "ssm": ssm}

# Stands for Docker's protocol where the others have the name of a service. None can be called this.
_REGISTRY = "/v2/"


class Gateway:
    def __init__(
        self,
        identity: Identity,
        storage: Storage,
        functions: Functions,
        schedules: Schedules,
        databases: Databases,
        parameters: Parameters,
        registry: Registry,
        services: Services,
        region: str,
    ) -> None:
        self._identity = identity
        self._lambda = lambda_api.LambdaApi(identity, functions, region)
        self._scheduler = scheduler_api.SchedulerApi(identity, schedules, region)
        self._parameters = parameters
        self._registry = registry
        self._services = services
        self._databases = databases
        self._storage = storage
        self._functions = functions
        self._region = region

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = TrackedReceive(receive)
        request = Request(scope, body)
        started = time.monotonic()
        entry: dict[str, object] = {
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "request_id": uuid.uuid4().hex.upper(),
            "method": request.method,
            # Not the query string, which holds the signature in a presigned URL.
            "path": scope["raw_path"].decode("latin-1"),
        }
        try:
            response = await self._respond(request, entry)
            # Each service has its own name for this. boto3 understands both.
            for name in ("x-amz-request-id", "x-amzn-requestid"):
                response.headers[name] = str(entry["request_id"])
            entry["status"] = response.status_code
            if not body.finished:
                await finish_body(request, response)
            await response(scope, receive, send)
        except ClientDisconnect:
            entry["disconnected"] = True
        finally:
            entry["milliseconds"] = round((time.monotonic() - started) * 1000, 1)
            _log.info(json.dumps(entry))

    async def _respond(self, request: Request, entry: dict[str, object]) -> Response:
        request_id = str(entry["request_id"])
        signed = SignedRequest(
            request.method,
            request.scope["raw_path"],
            request.scope["query_string"],
            request.scope["headers"],
        )
        service = None
        refusal: Exception
        try:
            if registry_api.is_registry_path(signed.raw_path):
                service = _REGISTRY
                return await registry_api.respond(request, self._identity, self._registry)
            try:
                service = signed_service(signed)
            except S3Error:
                if not iam.is_likely(signed):
                    raise
                service = "iam"
                raise iam.unidentified_error(signed) from None
            if service == "iam":
                return await iam.respond(request, signed, self._identity, self._region, request_id)
            if service == "rds":
                return await rds.respond(
                    request, signed, self._identity, self._databases, self._region, request_id
                )
            if service == "lambda":
                return await self._lambda.respond(request, signed, request_id)
            if service == "scheduler":
                return await self._scheduler.respond(request, signed)
            if service == "ssm":
                return await ssm.SERVICE.respond(
                    request, signed, self._identity, self._parameters, self._region
                )
            if service == "ecr":
                return await ecr.SERVICE.respond(
                    request, signed, self._identity, self._registry, self._region
                )
            if service == "ecs":
                return await ecs.SERVICE.respond(
                    request, signed, self._identity, self._services, self._region
                )
            return await self._respond_as_s3(request, signed, service, request_id)
        except (FunctionsUnavailable, DatabasesUnavailable) as error:
            # The client can't do anything about this, so the reason is for the log.
            entry["exception"] = str(error)
            refusal = error
        except (
            RequestError,
            StorageError,
            IdentityError,
            FunctionsError,
            ScheduleError,
            DatabasesError,
            ParametersError,
            RegistryError,
            ServicesError,
        ) as error:
            refusal = error
        except ClientDisconnect:
            raise
        except Exception as error:  # noqa: BLE001
            # Whatever went wrong, the client gets an error like AWS's, and the log says what.
            entry["exception"] = traceback.format_exc()
            refusal = error
        if service == "lambda":
            described = lambda_api.describe_error(refusal)
            entry["error"] = described.code
            return lambda_api.error_response(described)
        if service == "scheduler":
            described = scheduler_api.describe_error(refusal)
            entry["error"] = described.code
            return json_error(described)
        if service in _TARGET_APIS:
            described = _TARGET_APIS[service].describe_error(refusal)
            entry["error"] = described.code
            return error_response(described)
        if service == _REGISTRY:
            described = registry_api.describe_error(refusal)
            entry["error"] = described.code
            return registry_api.error_response(described)
        if service == "iam":
            described = iam.describe_error(refusal)
            body = iam.render_error(described, request_id)
        elif service == "rds":
            described = rds.describe_error(refusal)
            body = rds.render_error(described, request_id)
        else:
            described = _describe_error(refusal)
            body = _render_error(described, request_id)
        entry["error"] = described.code
        return Response(body, described.status, described.headers, "application/xml")

    async def _respond_as_s3(
        self, request: Request, signed: SignedRequest, service: str, request_id: str
    ) -> Response:
        caller = await run_in_threadpool(
            authenticate, signed, self._identity, self._region, datetime.now(UTC)
        )
        if service != "s3":
            raise S3Error("NotImplemented", f"The service {service!a} is not implemented.")

        target = parse_target(signed.raw_path)
        query = parse_query(signed.query_string)
        operation = choose_operation(request.method, target, query)
        is_allowed = functools.partial(self._identity.is_allowed, caller)
        if not operation.checks_each_object and not await run_in_threadpool(
            is_allowed, operation.action, arn(target.bucket, target.key)
        ):
            raise S3Error("AccessDenied")
        call = Call(
            self._storage,
            self._functions,
            self._region,
            request,
            target.bucket,
            target.key,
            query,
            is_allowed,
            request_id,
            functools.partial(self._identity.principal_id, caller),
        )
        check_headers(call, operation)
        return await operation.handle(call)


def _describe_error(error: Exception) -> RequestError:
    """What S3 says about an error."""
    if isinstance(error, RequestError):
        return error
    if isinstance(error, InvalidNotifications):
        return S3Error("InvalidArgument", str(error))
    if isinstance(error, StorageError):
        return S3Error(_STORAGE_ERRORS[type(error)])
    return S3Error("InternalError")


def _render_error(error: RequestError, request_id: str) -> bytes:
    return render(
        "Error",
        [("Code", error.code), ("Message", error.message), ("RequestId", request_id)],
        namespace=None,
    )
