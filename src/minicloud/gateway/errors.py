"""The errors that S3, IAM, Lambda, Scheduler, RDS, Systems Manager, ECR and ECS report.

https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html
https://docs.aws.amazon.com/IAM/latest/APIReference/CommonErrors.html
https://docs.aws.amazon.com/lambda/latest/api/CommonErrors.html
https://docs.aws.amazon.com/scheduler/latest/APIReference/CommonErrors.html
https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/CommonErrors.html
https://docs.aws.amazon.com/systems-manager/latest/APIReference/CommonErrors.html
https://docs.aws.amazon.com/AmazonECR/latest/APIReference/CommonErrors.html
https://docs.aws.amazon.com/AmazonECS/latest/APIReference/CommonErrors.html
"""

from collections.abc import Mapping

_S3_ERRORS = {
    "AccessDenied": (403, "Access Denied"),
    "AuthorizationHeaderMalformed": (400, "The authorization header you provided is invalid."),
    "BadDigest": (400, "The checksum you specified did not match what we received."),
    "BucketAlreadyOwnedByYou": (
        409,
        "The bucket you tried to create already exists, and you own it.",
    ),
    "BucketNotEmpty": (409, "The bucket you tried to delete is not empty."),
    "EntityTooLarge": (400, "Your proposed upload exceeds the maximum allowed object size."),
    "EntityTooSmall": (
        400,
        "Your proposed upload is smaller than the minimum allowed object size.",
    ),
    # Not one of AWS's. See "Decisions made" in SPEC.md.
    "InsufficientStorage": (507, "There is not enough free disk space for the upload."),
    "InternalError": (500, "We encountered an internal error. Please try again."),
    "InvalidAccessKeyId": (
        403,
        "The AWS access key ID you provided does not exist in our records.",
    ),
    "InvalidArgument": (400, "Invalid Argument"),
    "InvalidBucketName": (400, "The specified bucket is not valid."),
    "InvalidDigest": (400, "The Content-MD5 you specified is not valid."),
    "InvalidLocationConstraint": (400, "The specified location constraint is not valid."),
    "InvalidPart": (
        400,
        (
            "One or more of the specified parts could not be found. The part might not have been "
            "uploaded, or the specified entity tag might not have matched the part's entity tag."
        ),
    ),
    "InvalidPartOrder": (
        400,
        (
            "The list of parts was not in ascending order. Parts list must be specified in order "
            "by part number."
        ),
    ),
    "InvalidRange": (416, "The requested range cannot be satisfied."),
    "InvalidRequest": (400, "The request is not valid."),
    "InvalidURI": (400, "The specified URI couldn't be parsed."),
    "InvalidToken": (400, "The provided token is malformed or otherwise invalid."),
    "KeyTooLongError": (400, "Your key is too long."),
    "MalformedXML": (
        400,
        (
            "The XML you provided was not well-formed or did not validate against our published "
            "schema."
        ),
    ),
    "MaxMessageLengthExceeded": (400, "Your request was too large."),
    "MetadataTooLarge": (
        400,
        "Your metadata headers exceed the maximum allowed metadata size.",
    ),
    "MissingContentLength": (411, "You must provide the Content-Length HTTP header."),
    "NoSuchBucket": (404, "The specified bucket does not exist."),
    "NoSuchKey": (404, "The specified key does not exist."),
    "NoSuchUpload": (
        404,
        (
            "The specified multipart upload does not exist. The upload ID might be invalid, or the "
            "multipart upload might have been aborted or completed."
        ),
    ),
    "NotImplemented": (501, "The request needs functionality that is not implemented."),
    "PreconditionFailed": (412, "At least one of the preconditions you specified did not hold."),
    "RequestTimeTooSkewed": (
        403,
        "The difference between the request time and the server's time is too large.",
    ),
    "SignatureDoesNotMatch": (
        403,
        (
            "The request signature we calculated does not match the signature you provided. Check "
            "your secret access key and signing method."
        ),
    ),
    # Not in AWS's list, but it is what S3 sends.
    "XAmzContentSHA256Mismatch": (
        400,
        "The provided 'x-amz-content-sha256' header does not match what was computed.",
    ),
}


_IAM_ERRORS = {
    "AccessDenied": 403,
    "DeleteConflict": 409,
    "EntityAlreadyExists": 409,
    "IncompleteSignature": 400,
    # Not in AWS's list of IAM errors, but the AWS CLI's documentation shows it.
    "InvalidClientTokenId": 403,
    "LimitExceeded": 409,
    "MalformedPolicyDocument": 400,
    "MissingAction": 400,
    "MissingAuthenticationToken": 403,
    "NoSuchEntity": 404,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    "ServiceFailure": 500,
    "SignatureDoesNotMatch": 403,
    "ValidationError": 400,
}

_LAMBDA_ERRORS = {
    "AccessDeniedException": 403,
    "CodeStorageExceededException": 400,
    "InvalidParameterValueException": 400,
    "InvalidRequestContentException": 400,
    # Not in AWS's list of common errors.
    "InvalidSignatureException": 403,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    "RequestEntityTooLargeException": 413,
    "RequestTooLargeException": 413,
    "ResourceConflictException": 409,
    "ResourceNotFoundException": 404,
    "ServiceException": 500,
    "TooManyRequestsException": 429,
    "UnrecognizedClientException": 403,
}

_SCHEDULER_ERRORS = {
    "AccessDeniedException": 403,
    "ConflictException": 409,
    "InternalServerException": 500,
    # Not in AWS's list. It is what Lambda says.
    "InvalidSignatureException": 403,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    "RequestEntityTooLargeException": 413,
    "ResourceNotFoundException": 404,
    "UnrecognizedClientException": 403,
    "ValidationException": 400,
}


_RDS_ERRORS = {
    # The documentation has AccessDeniedException, but the service's own errors have this name.
    "AccessDenied": 403,
    "DBInstanceAlreadyExists": 400,
    "DBInstanceNotFound": 404,
    "InsufficientDBInstanceCapacity": 400,
    "InternalFailure": 500,
    # Not in AWS's list. It is what IAM says.
    "InvalidClientTokenId": 403,
    "InvalidDBInstanceState": 400,
    "InvalidParameterCombination": 400,
    "InvalidParameterValue": 400,
    "MissingAction": 400,
    "MissingParameter": 400,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    # Not in AWS's list. It is what IAM says.
    "SignatureDoesNotMatch": 403,
    "ValidationError": 400,
}


_SSM_ERRORS = {
    "AccessDeniedException": 403,
    "HierarchyLevelLimitExceededException": 400,
    "InternalServerError": 500,
    "InvalidFilterKey": 400,
    "InvalidFilterOption": 400,
    "InvalidFilterValue": 400,
    "InvalidNextToken": 400,
    "InvalidResourceId": 400,
    "InvalidResourceType": 400,
    # Not in AWS's list. It is what Lambda says.
    "InvalidSignatureException": 403,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    "ParameterAlreadyExists": 400,
    "ParameterLimitExceeded": 400,
    "ParameterNotFound": 400,
    "RequestEntityTooLargeException": 413,
    "UnrecognizedClientException": 403,
    "ValidationException": 400,
}


_ECR_ERRORS = {
    "AccessDeniedException": 403,
    "ImageNotFoundException": 400,
    "InvalidParameterException": 400,
    # Not in AWS's list. It is what Lambda says.
    "InvalidSignatureException": 403,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    "RepositoryAlreadyExistsException": 400,
    "RepositoryNotEmptyException": 400,
    "RepositoryNotFoundException": 400,
    "RequestEntityTooLargeException": 413,
    "ServerException": 500,
    "UnrecognizedClientException": 403,
}


_ECS_ERRORS = {
    # What the pages of the operations say. That of the common errors says 403.
    "AccessDeniedException": 400,
    "ClientException": 400,
    "ClusterContainsServicesException": 400,
    "ClusterNotFoundException": 400,
    "InvalidParameterException": 400,
    # Not in AWS's list. It is what Lambda says.
    "InvalidSignatureException": 403,
    # Not one of AWS's. It is what S3 calls the same thing.
    "NotImplemented": 501,
    "RequestEntityTooLargeException": 413,
    "ServerException": 500,
    "ServiceNotActiveException": 400,
    "ServiceNotFoundException": 400,
    "UnrecognizedClientException": 403,
}


class RequestError(Exception):
    """A refusal that is reported to the client."""

    def __init__(
        self, code: str, status: int, message: str, headers: Mapping[str, str] | None = None
    ) -> None:
        self.code = code
        self.status = status
        self.message = message
        self.headers = dict(headers or {})
        super().__init__(f"{code}: {message}")


class S3Error(RequestError):
    def __init__(
        self, code: str, message: str | None = None, headers: Mapping[str, str] | None = None
    ) -> None:
        status, default_message = _S3_ERRORS[code]
        super().__init__(code, status, message or default_message, headers)


class IAMError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _IAM_ERRORS[code], message)


class LambdaError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _LAMBDA_ERRORS[code], message)


class SchedulerError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _SCHEDULER_ERRORS[code], message)


class RDSError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _RDS_ERRORS[code], message)


class SSMError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _SSM_ERRORS[code], message)


class ECRError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _ECR_ERRORS[code], message)


class ECSError(RequestError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, _ECS_ERRORS[code], message)
