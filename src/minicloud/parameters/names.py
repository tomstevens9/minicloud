"""What names may be.

https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_PutParameter.html
"""

import re

from minicloud.parameters.errors import InvalidParameter, TooManyLevels

_PART = r"[A-Za-z0-9_.-]+"
_NAME = re.compile(rf"{_PART}|(/{_PART})+")
_MAX_LEVELS = 15
_RESERVED = ("aws", "ssm")


def check_name(name: str) -> None:
    """Refuse a name that no parameter can have."""
    if not _NAME.fullmatch(name):
        raise InvalidParameter(
            "A parameter's name may have letters, digits and the symbols . - and _ in it. If it is "
            "a path, each part must start with a /, as in /service/key."
        )


def check_new_name(name: str) -> None:
    """Refuse a name that no parameter may be given."""
    check_name(name)
    if name.removeprefix("/").lower().startswith(_RESERVED):
        raise InvalidParameter(f"A parameter's name can't start with {' or '.join(_RESERVED)}.")
    if name.count("/") > _MAX_LEVELS:
        raise TooManyLevels(f"A parameter's name can have {_MAX_LEVELS} levels.")
