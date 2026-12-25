"""Operations on buckets."""

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from minicloud.gateway.call import Call, xml_response
from minicloud.gateway.errors import S3Error
from minicloud.gateway.times import iso8601
from minicloud.gateway.xml import parse

_ACCOUNT_ID = "000000000000"


async def create_bucket(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateBucket.html"""
    document = await call.read_document()
    if document:
        settings = list(parse(document, "CreateBucketConfiguration"))
        for setting in settings:
            if setting.name != "LocationConstraint":
                raise S3Error("NotImplemented", f"{setting.name} is not implemented.")
            if setting.value != call.region:
                raise S3Error(
                    "InvalidLocationConstraint", f"The only region here is '{call.region}'."
                )
        if len(settings) > 1:
            raise S3Error("MalformedXML")
    await run_in_threadpool(call.storage.create_bucket, call.bucket)
    return Response(headers={"Location": f"/{call.bucket}"})


async def head_bucket(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadBucket.html"""
    await run_in_threadpool(call.storage.check_bucket, call.bucket)
    return Response(headers={"x-amz-bucket-region": call.region})


async def list_buckets(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListBuckets.html"""
    buckets = await run_in_threadpool(call.storage.list_buckets)
    return xml_response(
        "ListAllMyBucketsResult",
        [
            ("Owner", [("ID", _ACCOUNT_ID)]),
            (
                "Buckets",
                [
                    (
                        "Bucket",
                        [("Name", bucket.name), ("CreationDate", iso8601(bucket.created_at))],
                    )
                    for bucket in buckets
                ],
            ),
        ],
    )


async def delete_bucket(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteBucket.html"""
    await run_in_threadpool(call.storage.delete_bucket, call.bucket)
    return Response(status_code=204)
