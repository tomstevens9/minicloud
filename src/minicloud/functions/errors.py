"""Reasons the functions component refuses a request. The messages are meant for the client."""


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
