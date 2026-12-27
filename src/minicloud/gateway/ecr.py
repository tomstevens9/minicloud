"""ECR's requests about repositories and images. registry_api.py is for pushing and pulling.

https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_Operations.html
"""

import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from minicloud.gateway import registry_token
from minicloud.gateway.errors import ECRError, RequestError
from minicloud.gateway.json_api import (
    invalid,
    not_implemented,
    page_token,
    read_page_token,
    refuse_unknown,
    service_code,
    text,
)
from minicloud.gateway.target_api import TargetCall, TargetOperation, TargetService
from minicloud.identity import ACCOUNT
from minicloud.registry import (
    Image,
    ImageId,
    ImageNotFound,
    InvalidName,
    Registry,
    RegistryError,
    Repository,
    RepositoryExists,
    RepositoryNotEmpty,
    RepositoryNotFound,
)

# Far more than 100 digests and tags need.
_MAX_BODY = 256 * 1024
_MAX_PAGE = 1000
_DEFAULT_PAGE = 100
_MAX_NAMES = 100

# Every operation accepts this. There is only one registry.
_REGISTRY = "registryId"

_REGISTRY_ERRORS: dict[type[RegistryError], str] = {
    ImageNotFound: "ImageNotFoundException",
    InvalidName: "InvalidParameterException",
    RepositoryExists: "RepositoryAlreadyExistsException",
    RepositoryNotEmpty: "RepositoryNotEmptyException",
    RepositoryNotFound: "RepositoryNotFoundException",
}

_FAILURE_REASONS = "The image can't be deleted: "

_Call = TargetCall[Registry]


# Repositories


def _create(call: _Call) -> object:
    name = _repository(call)
    if text(call.given, "imageTagMutability", "MUTABLE") != "MUTABLE":
        raise not_implemented("imageTagMutability")
    scanning = call.given.get("imageScanningConfiguration", {})
    if not isinstance(scanning, dict):
        raise invalid("imageScanningConfiguration must be a structure.")
    refuse_unknown(scanning, frozenset({"scanOnPush"}))
    if _boolean(scanning, "scanOnPush"):
        raise not_implemented("scanOnPush")
    if call.given.get("tags", []) != []:
        raise not_implemented("tags")
    return {"repository": _describe_repository(call, call.component.create_repository(name))}


def _describe_repositories(call: _Call) -> object:
    names = _list(call, "repositoryNames", _MAX_NAMES)
    if names is not None:
        for name in names:
            call.authorise(call.component.arn(name))
        _refuse_pages(call, "repositoryNames")
        _check_registry(call)
        found = call.component.list_repositories(names=names, limit=len(names))
        return {"repositories": [_describe_repository(call, one) for one in found.entries]}
    # What AWS checks for all of them
    call.authorise(call.component.arn("*"))
    _check_registry(call)
    page = call.component.list_repositories(after=_after(call), limit=_limit(call))
    answer: dict[str, object] = {
        "repositories": [_describe_repository(call, one) for one in page.entries]
    }
    if page.truncated:
        answer["nextToken"] = page_token(page.entries[-1].name)
    return answer


def _delete_repository(call: _Call) -> object:
    name = _repository(call)
    force = _boolean(call.given, "force")
    deleted = call.component.delete_repository(name, force=force)
    return {"repository": _describe_repository(call, deleted)}


def _list_tags(call: _Call) -> object:
    """There are none, but the provider may ask."""
    arn = text(call.given, "resourceArn")
    call.authorise(arn)
    prefix = call.component.arn("")
    if not arn.startswith(prefix):
        raise invalid(f"The resourceArn must start with {prefix}")
    call.component.list_repositories(names=[arn.removeprefix(prefix)], limit=1)
    return {"tags": []}


# Images


def _list_images(call: _Call) -> object:
    name = _repository(call)
    page = call.component.list_image_ids(name, after=_after(call), limit=_limit(call))
    answer: dict[str, object] = {"imageIds": [_describe_id(each) for each in page.entries]}
    if page.truncated:
        answer["nextToken"] = page_token(page.entries[-1].position())
    return answer


def _describe_images(call: _Call) -> object:
    name = _repository(call)
    if "imageIds" in call.given:
        _refuse_pages(call, "imageIds")
        ids = _image_ids(call)
        if ImageId() in ids:
            raise invalid("Each of the imageIds needs an imageDigest or an imageTag.")
        images = call.component.list_images(name, ids=ids, limit=len(ids)).entries
        return {"imageDetails": [_describe_image(name, image) for image in images]}
    page = call.component.list_images(name, after=_after(call), limit=_limit(call))
    answer: dict[str, object] = {
        "imageDetails": [_describe_image(name, image) for image in page.entries]
    }
    if page.truncated:
        answer["nextToken"] = page_token(page.entries[-1].digest)
    return answer


def _delete_images(call: _Call) -> object:
    name = _repository(call)
    result = call.component.delete_images(name, _image_ids(call))
    return {
        "imageIds": [_describe_id(image_id) for image_id in result.deleted],
        "failures": [
            {
                "imageId": _describe_id(image_id),
                "failureCode": failure.value,
                "failureReason": f"{_FAILURE_REASONS}{failure.value}",
            }
            for image_id, failure in result.failures
        ],
    }


def _get_token(call: _Call) -> object:
    call.authorise("*")
    password, expires_at = registry_token.issue(call.caller, datetime.now(UTC))
    token = base64.b64encode(f"{registry_token.USER}:{password}".encode()).decode()
    return {
        "authorizationData": [
            {
                "authorizationToken": token,
                "expiresAt": expires_at.timestamp(),
                "proxyEndpoint": f"http://{call.component.address}",
            }
        ]
    }


def _operation(handle: Callable[[_Call], object], *known: str) -> TargetOperation[Registry]:
    return TargetOperation(handle, frozenset(known))


_PAGES = ("maxResults", "nextToken")
SERVICE = TargetService(
    "ecr",
    "AmazonEC2ContainerRegistry_V20150921.",
    _MAX_BODY,
    ECRError,
    {
        "BatchDeleteImage": _operation(_delete_images, _REGISTRY, "repositoryName", "imageIds"),
        "CreateRepository": _operation(
            _create,
            _REGISTRY,
            "repositoryName",
            "imageTagMutability",
            "imageScanningConfiguration",
            "tags",
        ),
        "DeleteRepository": _operation(_delete_repository, _REGISTRY, "repositoryName", "force"),
        "DescribeImages": _operation(
            _describe_images, _REGISTRY, "repositoryName", "imageIds", *_PAGES
        ),
        "DescribeRepositories": _operation(
            _describe_repositories, _REGISTRY, "repositoryNames", *_PAGES
        ),
        "GetAuthorizationToken": _operation(_get_token),
        "ListImages": _operation(_list_images, _REGISTRY, "repositoryName", *_PAGES),
        "ListTagsForResource": _operation(_list_tags, "resourceArn"),
    },
)


# Parameters


def _repository(call: _Call) -> str:
    """The repository that a request is about, once the caller may use it."""
    name = text(call.given, "repositoryName")
    call.authorise(call.component.arn(name))
    _check_registry(call)
    return name


def _check_registry(call: _Call) -> None:
    registry = text(call.given, _REGISTRY, ACCOUNT)
    if registry != ACCOUNT:
        raise RepositoryNotFound(f"There is no registry {registry}. The only one is {ACCOUNT}.")


def _list(call: _Call, name: str, longest: int) -> list[str] | None:
    given = call.given.get(name)
    if given is None:
        return None
    if not isinstance(given, list) or not 1 <= len(given) <= longest:
        raise invalid(f"{name} must be a list with 1 to {longest} entries.")
    return [text({name: entry}, name) for entry in given]


def _image_ids(call: _Call) -> Sequence[ImageId]:
    given = call.given.get("imageIds")
    if (
        not isinstance(given, list)
        or not 1 <= len(given) <= _MAX_NAMES
        or not all(isinstance(entry, dict) for entry in given)
    ):
        raise invalid(f"imageIds must be a list with 1 to {_MAX_NAMES} structures.")
    found = []
    for entry in given:
        refuse_unknown(entry, frozenset({"imageDigest", "imageTag"}))
        digest, tag = entry.get("imageDigest"), entry.get("imageTag")
        found.append(
            ImageId(
                None if digest is None else text(entry, "imageDigest"),
                None if tag is None else text(entry, "imageTag"),
            )
        )
    return found


def _limit(call: _Call) -> int:
    size = call.given.get("maxResults", _DEFAULT_PAGE)
    # A boolean is a number in Python, but not in JSON.
    if type(size) is not int or not 1 <= size <= _MAX_PAGE:
        raise invalid(f"maxResults must be a whole number from 1 to {_MAX_PAGE}.")
    return size


def _after(call: _Call) -> str:
    after = read_page_token(text(call.given, "nextToken")) if "nextToken" in call.given else ""
    if after is None:
        raise invalid("nextToken is not valid.")
    return after


def _refuse_pages(call: _Call, name: str) -> None:
    for option in _PAGES:
        if option in call.given:
            raise invalid(f"{option} can't be used with {name}.")


def _boolean(given: Mapping[str, Any], name: str) -> bool:
    value = given.get(name, False)
    if not isinstance(value, bool):
        raise invalid(f"{name} must be true or false.")
    return value


# Responses


def _describe_repository(call: _Call, repository: Repository) -> dict[str, object]:
    return {
        "repositoryArn": call.component.arn(repository.name),
        "registryId": ACCOUNT,
        "repositoryName": repository.name,
        "repositoryUri": f"{call.component.address}/{repository.name}",
        "createdAt": repository.created_at.timestamp(),
        "imageTagMutability": "MUTABLE",
        "imageScanningConfiguration": {"scanOnPush": False},
    }


def _describe_id(image_id: ImageId) -> dict[str, str]:
    described = {"imageDigest": image_id.digest, "imageTag": image_id.tag}
    return {name: value for name, value in described.items() if value is not None}


def _describe_image(repository: str, image: Image) -> dict[str, object]:
    described: dict[str, object] = {
        "registryId": ACCOUNT,
        "repositoryName": repository,
        "imageDigest": image.digest,
        "imageSizeInBytes": image.size,
        "imagePushedAt": image.pushed_at.timestamp(),
        "imageManifestMediaType": image.media_type,
    }
    if image.tags:
        described["imageTags"] = list(image.tags)
    if image.artifact_media_type is not None:
        described["artifactMediaType"] = image.artifact_media_type
    return described


def describe_error(error: Exception) -> RequestError:
    """What ECR says about an error."""
    if isinstance(error, ECRError):
        return error
    if isinstance(error, RequestError):
        code = service_code(error)
        return ECRError(
            "InvalidParameterException" if code == "ValidationException" else code, error.message
        )
    if isinstance(error, RegistryError):
        return ECRError(_REGISTRY_ERRORS[type(error)], str(error))
    return ECRError("ServerException", "The request failed because of an internal error.")
