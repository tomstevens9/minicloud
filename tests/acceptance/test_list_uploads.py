"""ListMultipartUploads, which finds uploads that were started and never finished.

Reference: https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListMultipartUploads.html
"""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import ListMultipartUploadsOutputTypeDef

if TYPE_CHECKING:
    from conftest import Installation


def start(s3: S3Client, bucket: str, key: str) -> str:
    return s3.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]


def start_all(s3: S3Client, bucket: str, keys: Iterable[str]) -> list[tuple[str, str]]:
    """Start one upload for each key, in order, and return their keys and IDs."""
    return [(key, start(s3, bucket, key)) for key in keys]


def listed(page: ListMultipartUploadsOutputTypeDef) -> list[tuple[str, str]]:
    return [(upload["Key"], upload["UploadId"]) for upload in page.get("Uploads", [])]


def listed_keys(page: ListMultipartUploadsOutputTypeDef) -> list[str]:
    return [key for key, _ in listed(page)]


# Contents


def test_bucket_without_uploads_lists_nothing(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"an object is not an upload")

    page = s3.list_multipart_uploads(Bucket=bucket)

    assert page["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert page["Bucket"] == bucket
    assert page["MaxUploads"] == 1000
    assert page["IsTruncated"] is False
    assert "Uploads" not in page


def test_entries_describe_each_upload(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket, "key")

    [upload] = s3.list_multipart_uploads(Bucket=bucket)["Uploads"]

    assert upload["Key"] == "key"
    assert upload["UploadId"] == upload_id
    assert upload["StorageClass"] == "STANDARD"
    assert abs(datetime.now(UTC) - upload["Initiated"]) < timedelta(seconds=10)


def test_finished_uploads_are_not_listed(s3: S3Client, bucket: str) -> None:
    completed, aborted, unfinished = (
        start(s3, bucket, key) for key in ("completed", "aborted", "unfinished")
    )
    etag = s3.upload_part(
        Bucket=bucket, Key="completed", UploadId=completed, PartNumber=1, Body=b"body"
    )["ETag"]
    s3.complete_multipart_upload(
        Bucket=bucket,
        Key="completed",
        UploadId=completed,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag}]},
    )
    s3.abort_multipart_upload(Bucket=bucket, Key="aborted", UploadId=aborted)

    assert listed(s3.list_multipart_uploads(Bucket=bucket)) == [("unfinished", unfinished)]


def test_only_this_buckets_uploads_are_listed(s3: S3Client, bucket: str) -> None:
    other_bucket = f"{bucket}-other"
    s3.create_bucket(Bucket=other_bucket)
    start(s3, other_bucket, "key")

    assert listed(s3.list_multipart_uploads(Bucket=bucket)) == []


def test_uploads_are_sorted_by_key_and_then_by_age(s3: S3Client, bucket: str) -> None:
    later_key = start_all(s3, bucket, ["b"] * 6)
    earlier_key = start_all(s3, bucket, ["a"])

    assert listed(s3.list_multipart_uploads(Bucket=bucket)) == earlier_key + later_key


def test_unusual_keys_are_listed_exactly(s3: S3Client, bucket: str) -> None:
    keys = {
        "with some spaces",
        "a+b",
        "100%25",
        '<tag>&"quoted"\'',
        "line\nbreak",
        "a/../b",
        "caf\u00e9/\u65e5\u672c\u8a9e",
    }
    start_all(s3, bucket, keys)

    assert set(listed_keys(s3.list_multipart_uploads(Bucket=bucket))) == keys


def test_keys_can_be_url_encoded(s3: S3Client, bucket: str) -> None:
    """For keys that XML can't hold. AWS gives this example: test_file(3).png."""
    start_all(s3, bucket, ["\x01", "test_file(3).png"])

    page = s3.list_multipart_uploads(Bucket=bucket, EncodingType="url")

    assert page["EncodingType"] == "url"
    assert listed_keys(page) == ["%01", "test_file%283%29.png"]


def test_prefix_limits_the_listing(s3: S3Client, bucket: str) -> None:
    start_all(s3, bucket, ["photo", "photos/1", "photos/2", "Photos/3", "videos/photos/4"])

    page = s3.list_multipart_uploads(Bucket=bucket, Prefix="photos/")

    assert page["Prefix"] == "photos/"
    assert listed_keys(page) == ["photos/1", "photos/2"]


def test_listing_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.list_multipart_uploads(Bucket=bucket_name)

    assert caught.value.response["Error"]["Code"] == "NoSuchBucket"
    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


def test_delimiter_is_refused(s3: S3Client, bucket: str) -> None:
    """AWS groups keys into folders here too. SPEC.md leaves that out, so it must be an error."""
    with pytest.raises(ClientError) as caught:
        s3.list_multipart_uploads(Bucket=bucket, Delimiter="/")

    assert caught.value.response["Error"]["Code"] == "NotImplemented"
    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 501


# Pagination


def test_pages_cover_every_upload_once_in_order(s3: S3Client, bucket: str) -> None:
    """Uploads of the same key can be split between pages."""
    uploads = start_all(s3, bucket, ["a", "b", "b", "b", "b", "c", "d"])

    pages = list(
        s3.get_paginator("list_multipart_uploads").paginate(
            Bucket=bucket, PaginationConfig={"PageSize": 2}
        )
    )

    assert [listed(page) for page in pages] == [
        uploads[0:2],
        uploads[2:4],
        uploads[4:6],
        uploads[6:],
    ]
    assert [page["IsTruncated"] for page in pages] == [True, True, True, False]
    assert (pages[0]["NextKeyMarker"], pages[0]["NextUploadIdMarker"]) == uploads[1]


def test_exactly_full_page_is_not_truncated(s3: S3Client, bucket: str) -> None:
    uploads = start_all(s3, bucket, ["a", "b"])

    page = s3.list_multipart_uploads(Bucket=bucket, MaxUploads=2)

    assert page["MaxUploads"] == 2
    assert listed(page) == uploads
    assert page["IsTruncated"] is False


def test_prefix_still_applies_on_later_pages(s3: S3Client, bucket: str) -> None:
    start_all(s3, bucket, ["a/1", "b/1", "b/2", "b/3", "c/1"])

    pages = list(
        s3.get_paginator("list_multipart_uploads").paginate(
            Bucket=bucket, Prefix="b/", PaginationConfig={"PageSize": 2}
        )
    )

    assert [listed_keys(page) for page in pages] == [["b/1", "b/2"], ["b/3"]]


def test_key_marker_alone_skips_every_upload_of_that_key(s3: S3Client, bucket: str) -> None:
    uploads = start_all(s3, bucket, ["a", "b", "b", "c"])

    page = s3.list_multipart_uploads(Bucket=bucket, KeyMarker="b")

    assert page["KeyMarker"] == "b"
    assert listed(page) == uploads[3:]


def test_upload_id_marker_without_a_key_marker_is_ignored(s3: S3Client, bucket: str) -> None:
    uploads = start_all(s3, bucket, ["a", "b"])

    page = s3.list_multipart_uploads(Bucket=bucket, UploadIdMarker=uploads[1][1])

    assert listed(page) == uploads


def test_a_page_never_has_more_than_1000_uploads(s3: S3Client, bucket: str) -> None:
    keys = [f"{number:04}" for number in range(1001)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda key: start(s3, bucket, key), keys))

    page = s3.list_multipart_uploads(Bucket=bucket)

    assert listed_keys(page) == keys[:1000]
    assert page["IsTruncated"] is True


# Cleaning up


def test_abandoned_uploads_can_all_be_found_and_aborted(installation: Installation) -> None:
    """Each page's uploads are aborted before asking for the next page.

    So the upload that the markers refer to no longer exists, and nothing may be skipped.
    """
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        uploads = start_all(s3, "bucket", ["a", "b", "b", "b", "b", "b", "c"])
        for key, upload_id in uploads:
            s3.upload_part(Bucket="bucket", Key=key, UploadId=upload_id, PartNumber=1, Body=b"body")
        server.kill()

    with installation.run() as server:
        s3 = server.client()
        found = []
        for page in s3.get_paginator("list_multipart_uploads").paginate(
            Bucket="bucket", PaginationConfig={"PageSize": 2}
        ):
            for key, upload_id in listed(page):
                found.append((key, upload_id))
                s3.abort_multipart_upload(Bucket="bucket", Key=key, UploadId=upload_id)

        assert found == uploads
        assert "Uploads" not in s3.list_multipart_uploads(Bucket="bucket")
