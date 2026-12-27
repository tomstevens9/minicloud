"""Repositories and images through ECR's API, and who may use them.

SPEC.md, milestone 12. Reference:
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_CreateRepository.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_DescribeRepositories.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_DeleteRepository.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_ListImages.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_DescribeImages.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_BatchDeleteImage.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_GetAuthorizationToken.html
- https://docs.aws.amazon.com/AmazonECR/latest/APIReference/CommonErrors.html
- https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerregistry.html

Where AWS doesn't say which error something gets, "Decisions made" in SPEC.md does.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ClientError
from image_client import INDEX, MANIFEST, ImageClient, digest_of, index_of, new_image
from mypy_boto3_ecr import ECRClient

if TYPE_CHECKING:
    from conftest import Installation, Server, User

ACCOUNT = "000000000000"
ARN = f"arn:aws:ecr:home-1:{ACCOUNT}:repository"
MISSING = digest_of(b"missing")

Request = Callable[[ECRClient, str], object]


def assert_error(error: ClientError, code: str, status: int = 400) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def assert_recent(moment: datetime) -> None:
    assert abs(datetime.now(UTC) - moment) < timedelta(minutes=1)


def new_name() -> str:
    return f"test/{uuid.uuid4().hex}"


@pytest.fixture
def images(ecr: ECRClient) -> ImageClient:
    """Pushes and pulls with the admin's permissions."""
    return ImageClient.sign_in(ecr)


# Repositories


def test_create_repository(server: Server, ecr: ECRClient) -> None:
    name = new_name()

    created: Any = ecr.create_repository(repositoryName=name)["repository"]
    [found] = ecr.describe_repositories(repositoryNames=[name])["repositories"]

    assert found == created
    assert_recent(created.pop("createdAt"))
    assert created == {
        "repositoryArn": f"{ARN}/{name}",
        "registryId": ACCOUNT,
        "repositoryName": name,
        "repositoryUri": f"{urlsplit(server.endpoint_url).netloc}/{name}",
        "imageTagMutability": "MUTABLE",
        "imageScanningConfiguration": {"scanOnPush": False},
    }


@pytest.mark.parametrize(
    "name", ["ab", "a-b", "a--b", "a.b", "a_b", "a__b", "a/b/c-1", "1a", "x" * 256]
)
def test_valid_name(ecr: ECRClient, name: str) -> None:
    ecr.create_repository(repositoryName=name)
    assert ecr.list_images(repositoryName=name)["imageIds"] == []
    ecr.delete_repository(repositoryName=name)


@pytest.mark.parametrize(
    "name",
    [
        "Upper",
        "-a",
        "a-",
        "a..b",
        "a___b",
        "a._b",
        "/ab",
        "ab/",
        "a//b",
        "a b",
        "a:b",
        "caf\u00e9",
        "../ab",
        "x" * 257,
    ],
)
def test_invalid_name(ecr: ECRClient, name: str) -> None:
    with pytest.raises(ClientError) as caught:
        ecr.create_repository(repositoryName=name)
    assert_error(caught.value, "InvalidParameterException")


def test_name_is_taken(ecr: ECRClient, repository: str) -> None:
    with pytest.raises(ClientError) as caught:
        ecr.create_repository(repositoryName=repository)
    assert_error(caught.value, "RepositoryAlreadyExistsException")


def test_describe_in_pages(installation: Installation) -> None:
    names = [f"page/{number:02}" for number in range(7)]
    with installation.run() as server:
        ecr = server.ecr()
        for name in reversed(names):
            ecr.create_repository(repositoryName=name)

        paginator = ecr.get_paginator("describe_repositories")
        pages = list(paginator.paginate(PaginationConfig={"PageSize": 3}))
        assert [len(page["repositories"]) for page in pages] == [3, 3, 1]
        found = [entry["repositoryName"] for page in pages for entry in page["repositories"]]
        assert sorted(found) == names
        # Without maxResults, there are up to 100.
        assert len(ecr.describe_repositories()["repositories"]) == 7


def test_describe_by_name(ecr: ECRClient, server: Server) -> None:
    names = [server.create_repository() for _ in range(2)]

    found = ecr.describe_repositories(repositoryNames=names)["repositories"]
    assert sorted(entry["repositoryName"] for entry in found) == sorted(names)
    with pytest.raises(ClientError) as caught:
        ecr.describe_repositories(repositoryNames=[names[0], new_name()])
    assert_error(caught.value, "RepositoryNotFoundException")


def test_delete_empty_repository(ecr: ECRClient, repository: str) -> None:
    deleted = ecr.delete_repository(repositoryName=repository)["repository"]

    assert deleted["repositoryName"] == repository
    with pytest.raises(ClientError) as caught:
        ecr.describe_repositories(repositoryNames=[repository])
    assert_error(caught.value, "RepositoryNotFoundException")


def test_delete_repository_with_images(
    ecr: ECRClient, images: ImageClient, repository: str
) -> None:
    image = new_image()
    images.push(repository, image, "latest")

    options: Any
    for options in ({}, {"force": False}):
        with pytest.raises(ClientError) as caught:
            ecr.delete_repository(repositoryName=repository, **options)
        assert_error(caught.value, "RepositoryNotEmptyException")
    images.assert_complete(repository, "latest", image)

    ecr.delete_repository(repositoryName=repository, force=True)
    # Nothing of it is left for a new one with its name.
    ecr.create_repository(repositoryName=repository)
    assert ecr.list_images(repositoryName=repository)["imageIds"] == []
    assert images.send("HEAD", f"{repository}/blobs/{digest_of(image.config)}").status == 404
    assert images.send("GET", f"{repository}/manifests/latest").error() == (404, "MANIFEST_UNKNOWN")


def test_there_are_no_tags(ecr: ECRClient, repository: str) -> None:
    assert ecr.list_tags_for_resource(resourceArn=f"{ARN}/{repository}")["tags"] == []
    with pytest.raises(ClientError) as caught:
        ecr.list_tags_for_resource(resourceArn=f"{ARN}/{repository}/missing")
    assert_error(caught.value, "RepositoryNotFoundException")


def test_settings_that_ask_for_what_happens_anyway(ecr: ECRClient) -> None:
    name = new_name()
    ecr.create_repository(
        repositoryName=name,
        registryId=ACCOUNT,
        imageTagMutability="MUTABLE",
        imageScanningConfiguration={"scanOnPush": False},
        tags=[],
    )

    assert ecr.describe_images(registryId=ACCOUNT, repositoryName=name)["imageDetails"] == []


@pytest.mark.parametrize(
    "setting",
    [
        {"imageTagMutability": "IMMUTABLE"},
        {"imageScanningConfiguration": {"scanOnPush": True}},
        {"encryptionConfiguration": {"encryptionType": "KMS"}},
        # Nothing is encrypted here.
        {"encryptionConfiguration": {"encryptionType": "AES256"}},
        {"tags": [{"Key": "team", "Value": "a"}]},
    ],
    ids=str,
)
def test_unsupported_setting(ecr: ECRClient, setting: dict[str, Any]) -> None:
    name = new_name()
    with pytest.raises(ClientError) as caught:
        ecr.create_repository(repositoryName=name, **setting)
    assert_error(caught.value, "NotImplemented", 501)
    with pytest.raises(ClientError) as caught:
        ecr.describe_repositories(repositoryNames=[name])
    assert_error(caught.value, "RepositoryNotFoundException")


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(
            lambda ecr, name: ecr.put_image_tag_mutability(
                repositoryName=name, imageTagMutability="IMMUTABLE"
            ),
            id="mutability",
        ),
        pytest.param(
            lambda ecr, name: ecr.put_lifecycle_policy(
                # boto3 itself refuses a shorter one.
                repositoryName=name,
                lifecyclePolicyText='{"rules": []}'.ljust(100),
            ),
            id="lifecycle",
        ),
        pytest.param(
            lambda ecr, name: ecr.set_repository_policy(repositoryName=name, policyText="{}"),
            id="policy",
        ),
        pytest.param(
            lambda ecr, name: ecr.list_images(
                repositoryName=name, filter={"tagStatus": "UNTAGGED"}
            ),
            id="filter",
        ),
        pytest.param(
            lambda ecr, name: ecr.batch_get_image(
                repositoryName=name, imageIds=[{"imageTag": "latest"}]
            ),
            id="manifest",
        ),
    ],
)
def test_unsupported_request(ecr: ECRClient, repository: str, request_: Request) -> None:
    with pytest.raises(ClientError) as caught:
        request_(ecr, repository)
    assert_error(caught.value, "NotImplemented", 501)


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(lambda ecr, name: ecr.delete_repository(repositoryName=name), id="delete"),
        pytest.param(lambda ecr, name: ecr.list_images(repositoryName=name), id="list"),
        pytest.param(lambda ecr, name: ecr.describe_images(repositoryName=name), id="describe"),
        pytest.param(
            lambda ecr, name: ecr.batch_delete_image(
                repositoryName=name, imageIds=[{"imageTag": "latest"}]
            ),
            id="delete images",
        ),
    ],
)
def test_missing_repository(ecr: ECRClient, request_: Request) -> None:
    with pytest.raises(ClientError) as caught:
        request_(ecr, new_name())
    assert_error(caught.value, "RepositoryNotFoundException")


# Images


def test_describe_image(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    image = new_image(1000, 500)
    digest = images.push(repository, image, "latest", "1.0")

    [found] = ecr.describe_images(repositoryName=repository)["imageDetails"]
    got: Any = dict(found)
    assert_recent(got.pop("imagePushedAt"))
    assert sorted(got.pop("imageTags")) == ["1.0", "latest"]
    assert got == {
        "registryId": ACCOUNT,
        "repositoryName": repository,
        "imageDigest": digest,
        "imageSizeInBytes": 1500 + len(image.config),
        "imageManifestMediaType": MANIFEST,
        "artifactMediaType": "application/vnd.oci.image.config.v1+json",
    }
    image_id: Any
    for image_id in ({"imageTag": "1.0"}, {"imageDigest": digest}):
        details = ecr.describe_images(repositoryName=repository, imageIds=[image_id])
        assert [entry["imageDigest"] for entry in details["imageDetails"]] == [digest]
    listed = ecr.list_images(repositoryName=repository)["imageIds"]
    assert sorted(listed, key=str) == [
        {"imageDigest": digest, "imageTag": "1.0"},
        {"imageDigest": digest, "imageTag": "latest"},
    ]


def test_image_without_a_tag(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    digest = images.push(repository, new_image())

    assert ecr.list_images(repositoryName=repository)["imageIds"] == [{"imageDigest": digest}]
    [found] = ecr.describe_images(repositoryName=repository)["imageDetails"]
    assert "imageTags" not in found


@pytest.mark.parametrize("image_id", [{"imageTag": "missing"}, {"imageDigest": MISSING}], ids=str)
def test_describe_missing_image(
    ecr: ECRClient, images: ImageClient, repository: str, image_id: Any
) -> None:
    images.push(repository, new_image(), "latest")
    with pytest.raises(ClientError) as caught:
        ecr.describe_images(repositoryName=repository, imageIds=[{"imageTag": "latest"}, image_id])
    assert_error(caught.value, "ImageNotFoundException")


def test_images_in_pages(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    pushed = {images.push(repository, new_image(), f"tag-{number}") for number in range(5)}

    options: Any = {"repositoryName": repository, "PaginationConfig": {"PageSize": 2}}
    lists = list(ecr.get_paginator("list_images").paginate(**options))
    assert [len(page["imageIds"]) for page in lists] == [2, 2, 1]
    assert {entry["imageDigest"] for page in lists for entry in page["imageIds"]} == pushed
    details = list(ecr.get_paginator("describe_images").paginate(**options))
    assert [len(page["imageDetails"]) for page in details] == [2, 2, 1]
    assert {entry["imageDigest"] for page in details for entry in page["imageDetails"]} == pushed


@pytest.mark.parametrize("operation", ["describe_repositories", "list_images", "describe_images"])
def test_invalid_page(ecr: ECRClient, repository: str, operation: str) -> None:
    call = getattr(ecr, operation)
    given = {} if operation == "describe_repositories" else {"repositoryName": repository}
    options: Any
    for options in ({"maxResults": 1001}, {"nextToken": "nonsense"}):
        with pytest.raises(ClientError) as caught:
            call(**given, **options)
        assert_error(caught.value, "InvalidParameterException")


def test_pages_are_not_for_certain_images(
    ecr: ECRClient, images: ImageClient, repository: str
) -> None:
    """AWS: "This option cannot be used when you specify images with imageIds"."""
    images.push(repository, new_image(), "latest")
    with pytest.raises(ClientError) as caught:
        ecr.describe_images(
            repositoryName=repository, imageIds=[{"imageTag": "latest"}], maxResults=5
        )
    assert_error(caught.value, "InvalidParameterException")
    with pytest.raises(ClientError) as caught:
        ecr.describe_repositories(repositoryNames=[repository], maxResults=5)
    assert_error(caught.value, "InvalidParameterException")


def test_tag_moves_to_a_new_image(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    first, second = new_image(), new_image()
    images.push(repository, first, "latest")
    images.push(repository, second, "latest")

    images.assert_complete(repository, "latest", second)
    # The old one stays, without a tag.
    images.assert_complete(repository, first.digest, first)
    listed = ecr.list_images(repositoryName=repository)["imageIds"]
    assert {entry["imageDigest"]: entry.get("imageTag") for entry in listed} == {
        first.digest: None,
        second.digest: "latest",
    }


def test_delete_by_tag(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    """AWS: "When you remove the last tag from an image, the image is deleted"."""
    image = new_image()
    digest = images.push(repository, image, "a", "b")

    deleted = ecr.batch_delete_image(repositoryName=repository, imageIds=[{"imageTag": "a"}])
    assert (deleted["imageIds"], deleted["failures"]) == (
        [{"imageDigest": digest, "imageTag": "a"}],
        [],
    )
    images.assert_complete(repository, "b", image)
    assert images.send("GET", f"{repository}/manifests/a").error() == (404, "MANIFEST_UNKNOWN")

    ecr.batch_delete_image(repositoryName=repository, imageIds=[{"imageTag": "b"}])
    assert ecr.list_images(repositoryName=repository)["imageIds"] == []
    assert images.send("GET", f"{repository}/manifests/{digest}").status == 404


def test_delete_by_digest(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    digest = images.push(repository, new_image(), "a", "b")
    kept = new_image()
    images.push(repository, kept, "c")

    deleted = ecr.batch_delete_image(
        repositoryName=repository, imageIds=[{"imageDigest": digest}, {"imageTag": "missing"}]
    )

    assert {entry["imageDigest"] for entry in deleted["imageIds"]} == {digest}
    assert {entry.get("imageTag") for entry in deleted["imageIds"]} == {"a", "b"}
    [failure] = deleted["failures"]
    assert failure["imageId"] == {"imageTag": "missing"}
    assert failure["failureCode"] == "ImageNotFound"
    [left] = ecr.describe_images(repositoryName=repository)["imageDetails"]
    assert left["imageDigest"] == kept.digest
    images.assert_complete(repository, "c", kept)


def test_what_cannot_be_deleted(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    image = new_image()
    digest = images.push(repository, image, "latest")

    cases: list[tuple[Any, str]] = [
        ({"imageDigest": MISSING}, "ImageNotFound"),
        ({"imageDigest": "nonsense"}, "InvalidImageDigest"),
        ({"imageTag": "not a tag"}, "InvalidImageTag"),
        ({"imageDigest": MISSING, "imageTag": "latest"}, "ImageTagDoesNotMatchDigest"),
        ({}, "MissingDigestAndTag"),
    ]
    for image_id, code in cases:
        answer = ecr.batch_delete_image(repositoryName=repository, imageIds=[image_id])
        assert answer["imageIds"] == []
        assert [failure["failureCode"] for failure in answer["failures"]] == [code]
    images.assert_complete(repository, digest, image)


def test_images_for_several_processors(
    ecr: ECRClient, images: ImageClient, repository: str
) -> None:
    """They stay while the manifest that lists them does."""
    small, large = new_image(100), new_image(5000)
    for image in (small, large):
        images.push(repository, image)
    index = index_of(small, large)
    assert images.put_manifest(repository, "latest", index, INDEX).status == 201

    [found] = ecr.describe_images(repositoryName=repository, imageIds=[{"imageTag": "latest"}])[
        "imageDetails"
    ]
    assert found["imageManifestMediaType"] == INDEX
    # AWS: "the max size of all manifests in the list".
    assert found["imageSizeInBytes"] == 5000 + len(large.config)
    answer = ecr.batch_delete_image(
        repositoryName=repository, imageIds=[{"imageDigest": small.digest}]
    )
    assert [failure["failureCode"] for failure in answer["failures"]] == [
        "ImageReferencedByManifestList"
    ]
    images.assert_complete(repository, small.digest, small)

    # Together, the order doesn't matter.
    everything: Any = [
        {"imageDigest": each} for each in (small.digest, digest_of(index), large.digest)
    ]
    answer = ecr.batch_delete_image(repositoryName=repository, imageIds=everything)
    assert answer["failures"] == []
    assert ecr.list_images(repositoryName=repository)["imageIds"] == []


# Permissions


@pytest.mark.parametrize(
    ("action", "request_"),
    [
        ("DescribeRepositories", lambda ecr, n: ecr.describe_repositories(repositoryNames=[n])),
        ("ListImages", lambda ecr, name: ecr.list_images(repositoryName=name)),
        ("DescribeImages", lambda ecr, name: ecr.describe_images(repositoryName=name)),
        (
            "ListTagsForResource",
            lambda ecr, name: ecr.list_tags_for_resource(resourceArn=f"{ARN}/{name}"),
        ),
        (
            "BatchDeleteImage",
            lambda ecr, name: ecr.batch_delete_image(
                repositoryName=name, imageIds=[{"imageTag": "latest"}]
            ),
        ),
        ("DeleteRepository", lambda ecr, name: ecr.delete_repository(repositoryName=name)),
        ("CreateRepository", lambda ecr, name: ecr.create_repository(repositoryName=f"{name}/2")),
    ],
)
def test_operation_needs_its_permission(
    user: User, repository: str, action: str, request_: Request
) -> None:
    resource = f"{ARN}/{repository}*"
    deny = {"Effect": "Deny", "Action": f"ecr:{action}", "Resource": resource}
    user.set_policy({"Effect": "Allow", "Action": "ecr:*", "Resource": "*"}, deny)
    with pytest.raises(ClientError) as caught:
        request_(user.ecr(), repository)
    assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy({"Effect": "Allow", "Action": f"ecr:{action}", "Resource": resource})
    request_(user.ecr(), repository)


def test_all_repositories_need_permission_for_all(user: User, repository: str) -> None:
    allow = {"Effect": "Allow", "Action": "ecr:DescribeRepositories"}
    user.set_policy({**allow, "Resource": f"{ARN}/{repository}"})
    with pytest.raises(ClientError) as caught:
        user.ecr().describe_repositories()
    assert_error(caught.value, "AccessDeniedException", 403)

    user.set_policy({**allow, "Resource": f"{ARN}/*"})
    assert user.ecr().describe_repositories()["repositories"]


def test_authorization_token(server: Server, ecr: ECRClient, user: User) -> None:
    [data] = ecr.get_authorization_token()["authorizationData"]

    assert data["proxyEndpoint"] == server.endpoint_url
    assert abs(data["expiresAt"] - datetime.now(UTC) - timedelta(hours=12)) < timedelta(minutes=1)
    name, _, password = base64.b64decode(data["authorizationToken"]).decode().partition(":")
    assert name == "AWS"
    assert password
    assert server.secret_access_key not in password

    with pytest.raises(ClientError) as caught:
        user.ecr().get_authorization_token()
    assert_error(caught.value, "AccessDeniedException", 403)
    # AWS lists no resource for this action, so only "*" can allow it.
    allow = {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken"}
    user.set_policy({**allow, "Resource": f"{ARN}/*"})
    with pytest.raises(ClientError) as caught:
        user.ecr().get_authorization_token()
    assert_error(caught.value, "AccessDeniedException", 403)
    user.set_policy({**allow, "Resource": "*"})
    assert user.ecr().get_authorization_token()["authorizationData"]


def test_wrong_credentials_are_refused(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.ecr(access_key_id="AKIAUNKNOWN000000000").describe_repositories()
    assert_error(caught.value, "UnrecognizedClientException", 403)
    with pytest.raises(ClientError) as caught:
        server.ecr(secret_access_key="wrong").describe_repositories()
    assert_error(caught.value, "InvalidSignatureException", 403)
