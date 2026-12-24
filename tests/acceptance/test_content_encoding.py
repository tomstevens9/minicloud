"""Content-Encoding is a label. S3 stores and returns it, and never compresses or decompresses.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingMetadata.html
"""

import gzip

from mypy_boto3_s3 import S3Client


def test_content_encoding_is_returned_and_the_body_is_untouched(s3: S3Client, bucket: str) -> None:
    compressed = gzip.compress(b"text " * 1000)
    s3.put_object(Bucket=bucket, Key="key", Body=compressed, ContentEncoding="gzip")

    got = s3.get_object(Bucket=bucket, Key="key")

    assert got["ContentEncoding"] == "gzip"
    assert got["ContentLength"] == len(compressed)
    assert got["Body"].read() == compressed
    assert s3.head_object(Bucket=bucket, Key="key")["ContentEncoding"] == "gzip"


def test_content_encoding_is_absent_unless_set(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"first", ContentEncoding="gzip")
    s3.put_object(Bucket=bucket, Key="key", Body=b"second")

    assert "ContentEncoding" not in s3.get_object(Bucket=bucket, Key="key")
