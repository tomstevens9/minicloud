"""Reasons the databases component refuses a request. The messages are meant for the client."""


class DatabasesError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidSetting(DatabasesError):
    """A name or setting is not valid."""


class InvalidCombination(DatabasesError):
    """Settings are valid, but not together, or not on this server."""


class InstanceExists(DatabasesError):
    pass


class InstanceNotFound(DatabasesError):
    pass


class WrongState(DatabasesError):
    """The instance can't do this now, for example because it is stopped."""


class InsufficientCapacity(DatabasesError):
    """Running instances would have more memory than they may have together."""


class DatabasesUnavailable(DatabasesError):
    """This machine can't run databases. The message is meant for the person who looks after it."""
