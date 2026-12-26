"""What a function's name and settings may be.

https://docs.aws.amazon.com/lambda/latest/api/API_CreateFunction.html
https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html
"""

import re

from minicloud.functions.errors import InvalidSetting
from minicloud.functions.models import Settings

RUNTIME = "python3.14"

MAX_EVENT = 6 * 1024 * 1024
"""The most bytes of JSON that a function can be given, and that it can return."""

_MAX_NAME = 64
_MAX_HANDLER = 128
_MAX_TIMEOUT = 1800
_MIN_MEMORY, _MAX_MEMORY = 128, 10_240
_MAX_ENVIRONMENT = 4096

# AWS sets these itself, and so does this server, except for those that make no sense here.
_RESERVED = frozenset(
    {
        "_HANDLER",
        "_X_AMZN_TRACE_ID",
        "AWS_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_DEFAULT_REGION",
        "AWS_EXECUTION_ENV",
        "AWS_LAMBDA_FUNCTION_MEMORY_SIZE",
        "AWS_LAMBDA_FUNCTION_NAME",
        "AWS_LAMBDA_FUNCTION_VERSION",
        "AWS_LAMBDA_INITIALIZATION_TYPE",
        "AWS_LAMBDA_LOG_GROUP_NAME",
        "AWS_LAMBDA_LOG_STREAM_NAME",
        "AWS_LAMBDA_MAX_CONCURRENCY",
        "AWS_LAMBDA_METADATA_API",
        "AWS_LAMBDA_METADATA_TOKEN",
        "AWS_LAMBDA_RUNTIME_API",
        "AWS_REGION",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "LAMBDA_RUNTIME_DIR",
        "LAMBDA_TASK_ROOT",
    }
)


def check_name(name: str) -> None:
    if len(name) > _MAX_NAME or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise InvalidSetting(
            f"A function's name must have 1 to {_MAX_NAME} characters, which may be letters, "
            "digits, hyphens and underscores."
        )


def check_settings(settings: Settings) -> None:
    if len(settings.handler) > _MAX_HANDLER or not re.fullmatch(r"[!-~]+", settings.handler):
        raise InvalidSetting(
            f"Handler must have 1 to {_MAX_HANDLER} ASCII characters, and no spaces."
        )
    if not 1 <= settings.timeout <= _MAX_TIMEOUT:
        raise InvalidSetting(f"Timeout must be from 1 to {_MAX_TIMEOUT} seconds.")
    if not _MIN_MEMORY <= settings.memory <= _MAX_MEMORY:
        raise InvalidSetting(f"MemorySize must be from {_MIN_MEMORY} to {_MAX_MEMORY} MB.")
    _check_environment(settings)


def _check_environment(settings: Settings) -> None:
    size = 0
    for name, value in settings.environment.items():
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]+", name) and name not in _RESERVED:
            raise InvalidSetting(
                f"The name of the environment variable {name!a} is not valid. It must have at "
                "least two characters, start with a letter, and contain only letters, digits and "
                "underscores."
            )
        if name in _RESERVED:
            raise InvalidSetting(f"The environment variable {name} is reserved.")
        try:
            size += len(name) + len(value.encode())
        except UnicodeEncodeError:
            raise InvalidSetting(f"The value of {name} is not valid text.") from None
        if "\0" in value:
            raise InvalidSetting(f"The value of {name} contains a null character.")
    if size > _MAX_ENVIRONMENT:
        raise InvalidSetting(f"Environment variables may have {_MAX_ENVIRONMENT} bytes in total.")
