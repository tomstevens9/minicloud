"""Settings and secrets for services, each with a name. Knows nothing about HTTP."""

from minicloud.parameters.errors import (
    InvalidParameter,
    ParameterExists,
    ParameterNotFound,
    ParametersError,
    TooManyLevels,
    TooManyParameters,
)
from minicloud.parameters.models import Page, Parameter
from minicloud.parameters.names import check_name
from minicloud.parameters.snapshot import snapshot, verify
from minicloud.parameters.store import Parameters

__all__ = [
    "InvalidParameter",
    "Page",
    "Parameter",
    "ParameterExists",
    "ParameterNotFound",
    "Parameters",
    "ParametersError",
    "TooManyLevels",
    "TooManyParameters",
    "check_name",
    "snapshot",
    "verify",
]
