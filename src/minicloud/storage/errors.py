"""Reasons the storage component refuses a request."""


class StorageError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidBucketName(StorageError):
    pass


class BucketNotFound(StorageError):
    pass


class BucketExists(StorageError):
    pass


class BucketNotEmpty(StorageError):
    pass


class ObjectNotFound(StorageError):
    pass


class InvalidKey(StorageError):
    pass


class KeyTooLong(StorageError):
    pass


class MetadataTooLarge(StorageError):
    pass
