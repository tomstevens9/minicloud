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


class ObjectExists(StorageError):
    """The upload was only meant for a key that doesn't exist."""


class UploadNotFound(StorageError):
    pass


class PartNotFound(StorageError):
    """A part was never uploaded, or is not the one that the client described."""


class PartsOutOfOrder(StorageError):
    pass


class PartTooSmall(StorageError):
    pass


class InvalidNotifications(StorageError):
    """The message is meant for the client."""


class InsufficientStorage(StorageError):
    """The disk is nearly full."""


class InvalidKey(StorageError):
    pass


class KeyTooLong(StorageError):
    pass


class MetadataTooLarge(StorageError):
    pass
