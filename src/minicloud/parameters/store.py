"""Parameters in SQLite. Values aren't encrypted. See "Differences from AWS" in SPEC.md."""

import json
import re
import sqlite3
import time
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.identity import ACCOUNT
from minicloud.parameters import schema
from minicloud.parameters.errors import (
    InvalidParameter,
    ParameterExists,
    ParameterNotFound,
    TooManyParameters,
)
from minicloud.parameters.models import Page, Parameter
from minicloud.parameters.names import check_new_name
from minicloud.parameters.snapshot import DATABASE

# https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-store-advanced-parameters.html
_MAX_PARAMETERS = 10_000
_MAX_VALUE = 4096
_MAX_DESCRIPTION = 1024
_MAX_ARN = 1011

# Those with some names, or all of them if the names are null.
_SELECT = """
SELECT name, value, secret, description, version, modified_at FROM parameters
WHERE name > :after AND (:names IS NULL OR name IN (SELECT value FROM json_each(:names)))
ORDER BY name LIMIT :limit
"""

_NEW = """
INSERT INTO parameters (name, value, secret, description, version, modified_at)
VALUES (?, '', 0, '', 0, 0)
"""


class Parameters:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(self, directory: Path, region: str) -> None:
        self._region = region
        directory.mkdir(parents=True, exist_ok=True)
        self._database = Database(directory / DATABASE, schema.STEPS)

    def close(self) -> None:
        self._database.close()

    def check(self) -> None:
        """Raise an exception unless this component can work."""
        self._database.check()

    def arn(self, name: str) -> str:
        """The same with and without a / at the start of the name."""
        return f"arn:aws:ssm:{self._region}:{ACCOUNT}:parameter/{name.removeprefix('/')}"

    def put(
        self,
        name: str,
        value: str,
        *,
        secret: bool | None,
        description: str | None = None,
        overwrite: bool = False,
    ) -> int:
        """Create a parameter, or change one if `overwrite` is set. Return its version.

        None leaves what there is, and a new parameter has to say whether it is `secret`.
        """
        check_new_name(name)
        if len(self.arn(name)) > _MAX_ARN:
            raise InvalidParameter(f"A parameter's ARN may have {_MAX_ARN} characters.")
        _check_value(value)
        if description is not None and len(description) > _MAX_DESCRIPTION:
            raise InvalidParameter(f"A description may have {_MAX_DESCRIPTION} characters.")
        with self._database.transaction() as rows:
            [exists] = rows.execute(
                "SELECT count(*) FROM parameters WHERE name = ?", (name,)
            ).fetchone()
            if exists and not overwrite:
                raise ParameterExists(
                    "The parameter already exists. To change it, set the overwrite option."
                )
            if not exists:
                if secret is None:
                    raise InvalidParameter("A new parameter needs a type.")
                [count] = rows.execute("SELECT count(*) FROM parameters").fetchone()
                if count >= _MAX_PARAMETERS:
                    raise TooManyParameters(f"There can be {_MAX_PARAMETERS} parameters.")
                rows.execute(_NEW, (name,))
            [version] = rows.execute(
                "UPDATE parameters SET value = ?, secret = coalesce(?, secret), "
                "description = coalesce(?, description), version = version + 1, modified_at = ? "
                "WHERE name = ? RETURNING version",
                (value, secret, description, time.time_ns() // 1_000_000, name),
            ).fetchone()
        self._forget_old_values()
        return int(version)

    def get(self, name: str) -> Parameter:
        found = self.find([name])
        if not found:
            raise ParameterNotFound(f"There is no parameter {name}.")
        return found[0]

    def find(self, names: Sequence[str]) -> Sequence[Parameter]:
        """Those that exist, by name."""
        return self.list_parameters(names=names, limit=len(names)).entries

    def list_parameters(
        self, *, names: Sequence[str] | None = None, after: str = "", limit: int
    ) -> Page:
        """List parameters whose names sort after `after`, or only those with certain names."""
        values = {
            "after": after,
            "names": None if names is None else json.dumps(names),
            "limit": limit + 1,
        }
        with self._database.transaction() as rows:
            found = [_to_parameter(row) for row in rows.execute(_SELECT, values)]
        return Page(found[:limit], len(found) > limit)

    def delete(self, name: str) -> None:
        with self._database.transaction() as rows:
            if not rows.execute("DELETE FROM parameters WHERE name = ?", (name,)).rowcount:
                raise ParameterNotFound(f"There is no parameter {name}.")
        self._forget_old_values()

    def _forget_old_values(self) -> None:
        # The change is already stored, so it hasn't failed if this does. The next one tries again.
        with suppress(sqlite3.OperationalError):
            self._database.empty_log()


def _check_value(value: str) -> None:
    if not value:
        raise InvalidParameter("A parameter's value can't be empty.")
    if len(value.encode()) > _MAX_VALUE:
        raise InvalidParameter(f"A parameter's value may have {_MAX_VALUE} bytes.")
    # AWS would take it for a reference to another parameter.
    if re.search(r"\{\{.*\}\}", value, re.DOTALL):
        raise InvalidParameter("A parameter's value can't have {{ and }} around a part of it.")


def _to_parameter(row: tuple[Any, ...]) -> Parameter:
    name, value, secret, description, version, modified_at = row
    moment = datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=modified_at)
    return Parameter(name, value, bool(secret), description, version, moment)
