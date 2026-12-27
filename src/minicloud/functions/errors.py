"""Reasons the functions component refuses a request. The messages are meant for the client."""

from collections.abc import Iterator
from contextlib import contextmanager

from minicloud.podman import PodmanUnavailable


class FunctionsError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidSetting(FunctionsError):
    """A name, setting or zip file is not valid."""


class CodeTooLarge(InvalidSetting):
    """The code takes up too much space once it is unpacked."""


class FunctionExists(FunctionsError):
    pass


class FunctionNotFound(FunctionsError):
    pass


class RoleNotUsable(FunctionsError):
    """The function's role has been deleted, or replaced by one that isn't for functions."""


class NoSpaceForCode(FunctionsError):
    """Storing the code would leave too little free space on the disk."""


class TooManyInvocations(FunctionsError):
    """As many functions are running as may run at once."""


class FunctionsUnavailable(FunctionsError):
    """This machine can't run functions. The message is meant for the person who looks after it."""


@contextmanager
def as_unavailable() -> Iterator[None]:
    """Problems with Podman are this component's own."""
    try:
        yield
    except PodmanUnavailable as error:
        raise FunctionsUnavailable(str(error)) from error
