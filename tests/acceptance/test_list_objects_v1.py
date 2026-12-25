"""ListObjects, the older listing operation. It differs from ListObjectsV2 mainly in its paging.

Reference: https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjects.html
"""

from collections.abc import Iterable

import pytest
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import ListObjectsOutputTypeDef


def put_keys(s3: S3Client, bucket: str, keys: Iterable[str]) -> None:
    for key in keys:
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")


def listed_keys(page: ListObjectsOutputTypeDef) -> list[str]:
    return [entry["Key"] for entry in page.get("Contents", [])]


def listed_prefixes(page: ListObjectsOutputTypeDef) -> list[str]:
    return [entry["Prefix"] for entry in page.get("CommonPrefixes", [])]


def test_empty_bucket_lists_nothing(s3: S3Client, bucket: str) -> None:
    page = s3.list_objects(Bucket=bucket)

    assert page["Name"] == bucket
    assert page["MaxKeys"] == 1000
    assert page["IsTruncated"] is False
    assert "Contents" not in page


def test_entries_match_list_objects_v2(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["with some spaces", "a+b", "caf\u00e9", "\uff5e", "\U0001f600"])

    old = s3.list_objects(Bucket=bucket)["Contents"]
    new = s3.list_objects_v2(Bucket=bucket)["Contents"]

    # Only the older operation includes owners by default. They are not part of this contract.
    fields = ("Key", "Size", "ETag", "LastModified", "StorageClass")
    assert [[entry.get(field) for field in fields] for entry in old] == [
        [entry.get(field) for field in fields] for entry in new
    ]


def test_prefix_and_delimiter(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["photos/1", "photos/2024/2", "photos/2025/3", "videos/4"])

    page = s3.list_objects(Bucket=bucket, Prefix="photos/", Delimiter="/")

    assert page["Prefix"] == "photos/"
    assert page["Delimiter"] == "/"
    assert listed_keys(page) == ["photos/1"]
    assert listed_prefixes(page) == ["photos/2024/", "photos/2025/"]


def test_marker_starts_the_listing_after_that_key(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["a", "b", "c", "d"])

    page = s3.list_objects(Bucket=bucket, Marker="b")

    assert page["Marker"] == "b"
    assert listed_keys(page) == ["c", "d"]


def test_without_a_delimiter_there_is_no_next_marker(s3: S3Client, bucket: str) -> None:
    """The caller continues from the last key instead."""
    put_keys(s3, bucket, ["a", "b", "c"])

    page = s3.list_objects(Bucket=bucket, MaxKeys=2)

    assert listed_keys(page) == ["a", "b"]
    assert page["IsTruncated"] is True
    assert "NextMarker" not in page


def test_pages_cover_every_key_once_in_order(s3: S3Client, bucket: str) -> None:
    keys = [f"key {number}" for number in range(5)]
    put_keys(s3, bucket, keys)

    pages = list(
        s3.get_paginator("list_objects").paginate(Bucket=bucket, PaginationConfig={"PageSize": 2})
    )

    assert [listed_keys(page) for page in pages] == [keys[0:2], keys[2:4], keys[4:]]


def test_folders_are_not_repeated_across_pages(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["a/1", "a/2", "b", "c/1", "c/2", "d"])

    pages = list(
        s3.get_paginator("list_objects").paginate(
            Bucket=bucket, Delimiter="/", PaginationConfig={"PageSize": 1}
        )
    )

    entries = [listed_keys(page) + listed_prefixes(page) for page in pages]
    assert entries == [["a/"], ["b"], ["c/"], ["d"]]
    assert pages[0]["NextMarker"] == "a/"


def test_listing_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchBucket) as caught:
        s3.list_objects(Bucket=bucket_name)

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
