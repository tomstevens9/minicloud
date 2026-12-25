"""Reasons the identity component refuses a request. The messages are meant for the client."""


class IdentityError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidInput(IdentityError):
    pass


class EntityNotFound(IdentityError):
    pass


class EntityExists(IdentityError):
    pass


class DeleteConflict(IdentityError):
    pass


class LimitExceeded(IdentityError):
    pass


class MalformedPolicy(IdentityError):
    """A policy is not valid, or needs something that this server doesn't support."""
