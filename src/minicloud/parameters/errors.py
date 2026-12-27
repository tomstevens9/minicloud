"""Reasons the parameters component refuses a request. The messages are meant for the client.

None of them may contain a value, because errors are shown and logged.
"""


class ParametersError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidParameter(ParametersError):
    """A name, value or description is not valid, or something is missing."""


class TooManyLevels(ParametersError):
    pass


class ParameterExists(ParametersError):
    pass


class ParameterNotFound(ParametersError):
    pass


class TooManyParameters(ParametersError):
    pass
