"""What an instance's name and settings may be.

https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_CreateDBInstance.html
https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html
"""

import re

from minicloud.databases.errors import InvalidSetting

CLASSES = {"db.t4g.micro": 1024, "db.t4g.small": 2048, "db.t4g.medium": 4096}
"""The memory of each instance class, in MiB. All have two CPUs."""

ADMIN = "rdsadmin"
"""PostgreSQL's superuser, which only this server uses. RDS has one with the same name."""

DEFAULT_DATABASE = "postgres"
"""Every instance has it at first. The master user owns it, and can drop it."""

ADMIN_DATABASE = "rdsadmin"
"""Where the admin connects to. RDS has it too.

Whoever owns a database can change its settings so that names in it mean something else. In one
of its own, the master user could choose what the admin runs."""

FIRST_PORT = 5432
_MIN_PORT = 1150
LAST_PORT = 65535
# With more, gp3 volumes have other performance settings, which would have to be accepted too.
_MIN_STORAGE, _MAX_STORAGE = 20, 399
_MAX_NAME = 63
_MAX_USER = 16
_MIN_PASSWORD, _MAX_PASSWORD = 8, 128

# https://www.postgresql.org/docs/18/sql-keywords-appendix.html, those that are reserved
_KEYWORDS = frozenset(
    re.findall(
        r"\w+",
        """
        all analyse analyze and any array as asc asymmetric both case cast check collate column
        constraint create current_catalog current_date current_role current_time current_timestamp
        current_user default deferrable desc distinct do else end except false fetch for foreign
        from grant group having in initially intersect into lateral leading limit localtime
        localtimestamp not null offset on only or order placing primary references returning select
        session_user some symmetric system_user table then to trailing true union unique user using
        variadic when where window with
        """,
    )
)


def check_name(name: str) -> None:
    if len(name) > _MAX_NAME or not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name):
        raise InvalidSetting(
            f"DBInstanceIdentifier must have 1 to {_MAX_NAME} letters, digits and hyphens. It "
            "must start with a letter, and can't end with a hyphen or have two in a row."
        )


def check_class(name: str) -> None:
    if name not in CLASSES:
        raise InvalidSetting(f"DBInstanceClass must be one of {', '.join(CLASSES)}.")


def check_storage(size: int) -> None:
    if not _MIN_STORAGE <= size <= _MAX_STORAGE:
        raise InvalidSetting(f"AllocatedStorage must be from {_MIN_STORAGE} to {_MAX_STORAGE} GiB.")


def check_user(name: str) -> None:
    if len(name) > _MAX_USER or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", name):
        raise InvalidSetting(
            f"MasterUsername must have 1 to {_MAX_USER} letters, digits and underscores, and "
            "start with a letter."
        )
    # PostgreSQL has roles of its own whose names start like this.
    lower = name.lower()
    if lower in _KEYWORDS | {ADMIN, "public", "none"} or lower.startswith("pg_"):
        raise InvalidSetting(f"MasterUsername {name} is a reserved word.")


def check_password(password: str) -> None:
    if not _MIN_PASSWORD <= len(password) <= _MAX_PASSWORD:
        raise InvalidSetting(
            f"MasterUserPassword must have {_MIN_PASSWORD} to {_MAX_PASSWORD} characters."
        )
    if not re.fullmatch(r"[ -~]+", password) or re.search(r'[/"@]', password):
        raise InvalidSetting(
            'MasterUserPassword may have any printable ASCII character except "/", """ and "@".'
        )


def check_database(name: str) -> None:
    if len(name) > _MAX_NAME or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", name):
        raise InvalidSetting(
            f"DBName must have 1 to {_MAX_NAME} letters, digits and underscores, and start with a "
            "letter."
        )
    if name.lower() in _KEYWORDS | {ADMIN_DATABASE, "template0", "template1"}:
        raise InvalidSetting(f"DBName {name} is a reserved word.")


def check_port(port: int) -> None:
    if not _MIN_PORT <= port <= LAST_PORT:
        raise InvalidSetting(f"Port must be from {_MIN_PORT} to {LAST_PORT}.")
