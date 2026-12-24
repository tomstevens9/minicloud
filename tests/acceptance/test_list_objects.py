"""ListObjectsV2.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html (sort order)
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-prefixes.html
"""

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import ListObjectsV2OutputTypeDef


def put_keys(s3: S3Client, bucket: str, keys: Iterable[str]) -> None:
    for key in keys:
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")


def listed_keys(page: ListObjectsV2OutputTypeDef) -> list[str]:
    return [entry["Key"] for entry in page.get("Contents", [])]


def listed_prefixes(page: ListObjectsV2OutputTypeDef) -> list[str]:
    return [entry["Prefix"] for entry in page.get("CommonPrefixes", [])]


# Contents


def test_empty_bucket_lists_nothing(s3: S3Client, bucket: str) -> None:
    page = s3.list_objects_v2(Bucket=bucket)

    assert page["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert page["Name"] == bucket
    assert page["KeyCount"] == 0
    assert page["MaxKeys"] == 1000
    assert page["IsTruncated"] is False
    assert "Contents" not in page
    assert "NextContinuationToken" not in page


def test_entries_describe_each_object(s3: S3Client, bucket: str) -> None:
    etag = s3.put_object(Bucket=bucket, Key="key", Body=b"12345")["ETag"]

    [entry] = s3.list_objects_v2(Bucket=bucket)["Contents"]

    assert entry["Key"] == "key"
    assert entry["Size"] == 5
    assert entry["ETag"] == etag
    assert entry["StorageClass"] == "STANDARD"
    assert abs(datetime.now(UTC) - entry["LastModified"]) < timedelta(seconds=10)


def test_listing_reflects_overwrites_and_deletes(s3: S3Client, bucket: str) -> None:
    """S3 is strongly consistent, so a listing includes every write that has finished.

    https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html#ConsistencyModel
    """
    put_keys(s3, bucket, ["deleted", "kept"])
    s3.put_object(Bucket=bucket, Key="kept", Body=b"a longer body")
    s3.delete_object(Bucket=bucket, Key="deleted")

    [entry] = s3.list_objects_v2(Bucket=bucket)["Contents"]

    assert (entry["Key"], entry["Size"]) == ("kept", len(b"a longer body"))


def test_keys_are_sorted_by_their_utf8_bytes(s3: S3Client, bucket: str) -> None:
    keys = [
        "!",
        "/",
        "0",
        "10",
        "9",
        "Z",
        "a",
        "a/b",
        "a0",
        "z",
        "\u00e9",
        # UTF-16 would put these two the other way round.
        "\uff5e",
        "\U0001f600",
    ]
    put_keys(s3, bucket, reversed(keys))

    assert listed_keys(s3.list_objects_v2(Bucket=bucket)) == keys


def test_unusual_keys_are_listed_exactly(s3: S3Client, bucket: str) -> None:
    keys = {
        "with some spaces",
        "a+b",
        "100%25",
        '<tag>&"quoted"\'',
        "line\nbreak",
        "a/../b",
        "//",
        "caf\u00e9/\u65e5\u672c\u8a9e",
    }
    put_keys(s3, bucket, keys)

    page = s3.list_objects_v2(Bucket=bucket)

    assert set(listed_keys(page)) == keys
    assert page["KeyCount"] == len(keys)


def test_listing_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchBucket) as caught:
        s3.list_objects_v2(Bucket=bucket_name)

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


# Prefix and delimiter


def test_prefix_limits_the_listing(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["photo", "photos/1", "photos/2", "Photos/3", "videos/photos/4"])

    page = s3.list_objects_v2(Bucket=bucket, Prefix="photos/")

    assert page["Prefix"] == "photos/"
    assert listed_keys(page) == ["photos/1", "photos/2"]


@pytest.mark.parametrize(
    ("prefix", "decoy"),
    [
        pytest.param("a%", "abc", id="percent"),
        pytest.param("a_", "abc", id="underscore"),
        pytest.param("a*", "abc", id="asterisk"),
        pytest.param("a[b]", "ab", id="brackets"),
        pytest.param("a\\", "abc", id="backslash"),
    ],
)
def test_prefix_is_not_a_pattern(s3: S3Client, bucket: str, prefix: str, decoy: str) -> None:
    put_keys(s3, bucket, [f"{prefix}-match", decoy])

    assert listed_keys(s3.list_objects_v2(Bucket=bucket, Prefix=prefix)) == [f"{prefix}-match"]


def test_prefix_that_matches_nothing(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["key"])

    page = s3.list_objects_v2(Bucket=bucket, Prefix="other")

    assert page["KeyCount"] == 0
    assert "Contents" not in page


def test_delimiter_groups_keys_into_folders(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["readme", "photos/1", "photos/2024/2", "videos/3"])

    page = s3.list_objects_v2(Bucket=bucket, Delimiter="/")

    assert page["Delimiter"] == "/"
    assert listed_keys(page) == ["readme"]
    assert listed_prefixes(page) == ["photos/", "videos/"]
    # Each group counts as one.
    assert page["KeyCount"] == 3


def test_delimiter_applies_after_the_prefix(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["photos/", "photos/1", "photos/2024/2", "photos/2025/3", "videos/4"])

    page = s3.list_objects_v2(Bucket=bucket, Prefix="photos/", Delimiter="/")

    assert listed_keys(page) == ["photos/", "photos/1"]
    assert listed_prefixes(page) == ["photos/2024/", "photos/2025/"]


def test_delimiter_can_be_any_character(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["2024-01", "2024-02", "2025-01", "a/b"])

    page = s3.list_objects_v2(Bucket=bucket, Delimiter="-")

    assert listed_keys(page) == ["a/b"]
    assert listed_prefixes(page) == ["2024-", "2025-"]


# Pagination


def test_pages_cover_every_key_once_in_order(s3: S3Client, bucket: str) -> None:
    keys = [f"key-{number}" for number in range(5)]
    put_keys(s3, bucket, keys)

    pages = list(
        s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, PaginationConfig={"PageSize": 2}
        )
    )

    assert [listed_keys(page) for page in pages] == [keys[0:2], keys[2:4], keys[4:]]
    assert [page["KeyCount"] for page in pages] == [2, 2, 1]
    assert [page["IsTruncated"] for page in pages] == [True, True, False]
    assert "NextContinuationToken" not in pages[-1]


def test_exactly_full_page_is_not_truncated(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["1", "2"])

    page = s3.list_objects_v2(Bucket=bucket, MaxKeys=2)

    assert page["MaxKeys"] == 2
    assert page["KeyCount"] == 2
    assert page["IsTruncated"] is False


def test_folders_are_not_repeated_across_pages(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["a/1", "a/2", "a/3", "b", "c/1", "c/2", "d"])

    pages = list(
        s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Delimiter="/", PaginationConfig={"PageSize": 1}
        )
    )

    entries = [listed_keys(page) + listed_prefixes(page) for page in pages]
    assert entries == [["a/"], ["b"], ["c/"], ["d"]]


def test_prefix_still_applies_on_later_pages(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["a/1", "b/1", "b/2", "b/3", "c/1"])

    first = s3.list_objects_v2(Bucket=bucket, Prefix="b/", MaxKeys=2)
    second = s3.list_objects_v2(
        Bucket=bucket, Prefix="b/", MaxKeys=2, ContinuationToken=first["NextContinuationToken"]
    )

    assert second["ContinuationToken"] == first["NextContinuationToken"]
    assert listed_keys(first) + listed_keys(second) == ["b/1", "b/2", "b/3"]
    assert second["IsTruncated"] is False


def test_start_after_skips_up_to_and_including_that_key(s3: S3Client, bucket: str) -> None:
    put_keys(s3, bucket, ["a", "b", "c", "d"])

    page = s3.list_objects_v2(Bucket=bucket, StartAfter="b")
    between_keys = s3.list_objects_v2(Bucket=bucket, StartAfter="bb")

    assert page["StartAfter"] == "b"
    assert listed_keys(page) == ["c", "d"]
    assert listed_keys(between_keys) == ["c", "d"]


def test_a_page_never_has_more_than_1000_keys(s3: S3Client, bucket: str) -> None:
    keys = [f"{number:04}" for number in range(1001)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda key: s3.put_object(Bucket=bucket, Key=key, Body=b""), keys))

    by_default = s3.list_objects_v2(Bucket=bucket)
    asking_for_more = s3.list_objects_v2(Bucket=bucket, MaxKeys=5000)

    for page in (by_default, asking_for_more):
        assert listed_keys(page) == keys[:1000]
        assert page["IsTruncated"] is True
