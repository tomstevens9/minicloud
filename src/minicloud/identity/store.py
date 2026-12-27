"""Users, roles, access keys and policies in SQLite, and the decisions that follow from them.

Nothing is remembered between requests, so every change takes effect at once.
"""

import functools
import re
import secrets
import sqlite3
import string
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.identity import policy, schema
from minicloud.identity.errors import (
    DeleteConflict,
    EntityExists,
    EntityNotFound,
    InvalidInput,
    LimitExceeded,
)
from minicloud.identity.models import ACCOUNT, AccessKey, AccessKeyInfo, Entity, Kind, Page, Service
from minicloud.identity.snapshot import DATABASE

# https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html
_NAME = re.compile(r"[A-Za-z0-9_+=,.@-]+")
_MAX_NAME = 64
_MAX_POLICY_NAME = 128
_MAX_KEYS = 2
_MAX_DOCUMENT = 131_072
_DOCUMENT = re.compile(r"[\t\n\r\u0020-\u00ff]+")
# These don't count white space.
_MAX_POLICIES = {Kind.USER: 2048, Kind.ROLE: 10_240}
_MAX_TRUST_POLICY = 2048

_ID_CHARACTERS = string.ascii_uppercase + "234567"
_ID_PREFIXES = {Kind.USER: "AIDA", Kind.ROLE: "AROA"}

# Parsing takes much longer than looking up what has been parsed before.
_parse_policy = functools.lru_cache(maxsize=1024)(policy.parse_policy)


class Identity:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(self, admin: AccessKey, directory: Path) -> None:
        self._admin = admin
        # Temporary keys, and the ID of the role that each one belongs to. Keeping them only in
        # memory means that none outlives the server.
        self._sessions: dict[str, tuple[AccessKey, str]] = {}
        directory.mkdir(parents=True, exist_ok=True)
        self._database = Database(directory / DATABASE, schema.STEPS)

    def close(self) -> None:
        self._database.close()

    def check(self) -> None:
        """Raise an exception unless this component can work."""
        self._database.check()

    # Decisions

    def find_access_key(self, access_key_id: str) -> AccessKey | None:
        if access_key_id == self._admin.id:
            return self._admin
        session = self._sessions.get(access_key_id)
        if session is not None:
            return session[0]
        with self._database.transaction() as database:
            row = database.execute(
                "SELECT access_keys.id, secret, name FROM access_keys "
                "JOIN entities ON entities.id = user WHERE access_keys.id = ?",
                (access_key_id,),
            ).fetchone()
        return None if row is None else AccessKey(*row)

    def is_allowed(self, caller: AccessKey, action: str, resource: str) -> bool:
        """Whether the caller may perform an action, such as s3:GetObject, on an ARN."""
        if caller == self._admin:
            return True
        # Starting from the key means that one deleted since it was checked allows nothing.
        if caller.token is not None:
            _, role = self._sessions.get(caller.id, (None, ""))
            query, parameter = "SELECT document FROM policies WHERE entity = ?", role
        else:
            query = "SELECT document FROM policies JOIN access_keys ON entity = user WHERE id = ?"
            parameter = caller.id
        with self._database.transaction() as database:
            rows = database.execute(query, (parameter,)).fetchall()
        return _allows(rows, action, resource)

    def principal_id(self, caller: AccessKey) -> str:
        """The unique ID of the user or role that a key belongs to. The admin has the account's."""
        if caller == self._admin:
            return ACCOUNT
        if caller.token is not None:
            _, role = self._sessions.get(caller.id, (None, ""))
            return role
        with self._database.transaction() as database:
            row = database.execute(
                "SELECT user FROM access_keys WHERE id = ?", (caller.id,)
            ).fetchone()
        # The key may have been deleted since the request was accepted.
        return row[0] if row else ""

    # Temporary keys

    def start_session(self, role: str) -> AccessKey:
        """A key for a function that may do what the role may, until the session ends."""
        entity = self.get_role_for(Service.LAMBDA, role)
        # AWS's temporary keys start with this too.
        key = AccessKey(_new_id("ASIA"), secrets.token_urlsafe(30), token=secrets.token_urlsafe(60))
        self._sessions[key.id] = (key, entity.id)
        return key

    def end_session(self, key: AccessKey) -> None:
        self._sessions.pop(key.id, None)

    # Roles that a service uses

    def get_role_for(self, service: Service, name: str) -> Entity:
        """Raises EntityNotFound for a role that doesn't trust the service, too."""
        role = self.get_entity(Kind.ROLE, name)
        if service not in policy.parse_trust_policy(role.trust_policy or ""):
            raise EntityNotFound(f"There is no role with that name that trusts {service}.")
        return role

    def role_allows(self, name: str, service: Service, action: str, resource: str) -> bool:
        """Whether a service may use a role to perform an action on an ARN."""
        try:
            role = self.get_role_for(service, name)
        except EntityNotFound:
            return False
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT document FROM policies WHERE entity = ?", (role.id,)
            ).fetchall()
        return _allows(rows, action, resource)

    # Users and roles

    def create_user(self, name: str) -> Entity:
        return self._create(Kind.USER, name, None)

    def create_role(self, name: str, trust_policy: str) -> Entity:
        _check_trust_policy(trust_policy)
        return self._create(Kind.ROLE, name, trust_policy)

    def update_trust_policy(self, role: str, trust_policy: str) -> None:
        _check_trust_policy(trust_policy)
        with self._database.transaction() as database:
            entity = _find(database, Kind.ROLE, role)
            database.execute(
                "UPDATE entities SET trust_policy = ? WHERE id = ?", (trust_policy, entity.id)
            )

    def _create(self, kind: Kind, name: str, trust_policy: str | None) -> Entity:
        _check_name(name, _MAX_NAME)
        entity_id = _new_id(_ID_PREFIXES[kind])
        with self._database.transaction() as database:
            if database.execute(
                "SELECT 1 FROM entities WHERE kind = ? AND name = ?", (kind.value, name)
            ).fetchone():
                raise EntityExists(f"There is already a {kind} named {name}.")
            database.execute(
                "INSERT INTO entities VALUES (?, ?, ?, ?, ?)",
                (entity_id, kind.value, name, trust_policy, _now()),
            )
            return _find(database, kind, name)

    def get_entity(self, kind: Kind, name: str) -> Entity:
        with self._database.transaction() as database:
            return _find(database, kind, name)

    def list_entities(self, kind: Kind, *, after: str = "", limit: int) -> Page[Entity]:
        """List users or roles whose names sort after `after`."""
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT kind, name, id, created_at, trust_policy FROM entities "
                "WHERE kind = ? AND name > ? ORDER BY name LIMIT ?",
                (kind.value, after, limit + 1),
            ).fetchall()
        return Page([_to_entity(row) for row in rows[:limit]], len(rows) > limit)

    def delete_entity(self, kind: Kind, name: str) -> None:
        with self._database.transaction() as database:
            entity = _find(database, kind, name)
            for description, query in (
                ("access keys", "SELECT 1 FROM access_keys WHERE user = ?"),
                ("policies", "SELECT 1 FROM policies WHERE entity = ?"),
            ):
                if database.execute(query, (entity.id,)).fetchone():
                    raise DeleteConflict(f"The {kind} still has {description}. Delete them first.")
            database.execute("DELETE FROM entities WHERE id = ?", (entity.id,))

    # Access keys

    def create_access_key(self, user: str) -> tuple[AccessKey, AccessKeyInfo]:
        """The secret can't be fetched again later."""
        key = AccessKey(_new_id("AKIA"), secrets.token_urlsafe(30), user)
        created_at = _now()
        with self._database.transaction() as database:
            owner = _find(database, Kind.USER, user)
            [count] = database.execute(
                "SELECT count(*) FROM access_keys WHERE user = ?", (owner.id,)
            ).fetchone()
            if count >= _MAX_KEYS:
                raise LimitExceeded(f"A user may have {_MAX_KEYS} access keys.")
            database.execute(
                "INSERT INTO access_keys VALUES (?, ?, ?, ?)",
                (key.id, key.secret, owner.id, created_at),
            )
        return key, AccessKeyInfo(key.id, user, _to_datetime(created_at))

    def list_access_keys(self, user: str, *, after: str = "", limit: int) -> Page[AccessKeyInfo]:
        with self._database.transaction() as database:
            owner = _find(database, Kind.USER, user)
            rows = database.execute(
                "SELECT id, created_at FROM access_keys WHERE user = ? AND id > ? "
                "ORDER BY id LIMIT ?",
                (owner.id, after, limit + 1),
            ).fetchall()
        keys = [AccessKeyInfo(key_id, user, _to_datetime(created)) for key_id, created in rows]
        return Page(keys[:limit], len(keys) > limit)

    def delete_access_key(self, user: str, access_key_id: str) -> None:
        with self._database.transaction() as database:
            owner = _find(database, Kind.USER, user)
            deleted = database.execute(
                "DELETE FROM access_keys WHERE id = ? AND user = ?", (access_key_id, owner.id)
            )
            if not deleted.rowcount:
                raise EntityNotFound("The user has no access key with that ID.")

    # Inline policies

    def put_policy(self, kind: Kind, owner: str, name: str, document: str) -> None:
        """Create or replace one of the policies of a user or role."""
        _check_name(name, _MAX_POLICY_NAME)
        _check_document(document)
        policy.parse_policy(document)
        with self._database.transaction() as database:
            entity = _find(database, kind, owner)
            others = database.execute(
                "SELECT document FROM policies WHERE entity = ? AND name != ?", (entity.id, name)
            )
            if _size(document) + sum(_size(other) for (other,) in others) > _MAX_POLICIES[kind]:
                raise LimitExceeded(
                    f"The policies of a {kind} may have {_MAX_POLICIES[kind]} characters in total."
                )
            database.execute(
                "INSERT INTO policies VALUES (?, ?, ?) "
                "ON CONFLICT DO UPDATE SET document = excluded.document",
                (entity.id, name, document),
            )

    def get_policy(self, kind: Kind, owner: str, name: str) -> str:
        with self._database.transaction() as database:
            row = database.execute(
                "SELECT document FROM policies WHERE entity = ? AND name = ?",
                (_find(database, kind, owner).id, name),
            ).fetchone()
        if row is None:
            raise EntityNotFound(f"The {kind} has no policy with that name.")
        document: str = row[0]
        return document

    def list_policies(self, kind: Kind, owner: str, *, after: str = "", limit: int) -> Page[str]:
        """List the names of a user's or role's policies."""
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT name FROM policies WHERE entity = ? AND name > ? ORDER BY name LIMIT ?",
                (_find(database, kind, owner).id, after, limit + 1),
            ).fetchall()
        return Page([name for (name,) in rows[:limit]], len(rows) > limit)

    def delete_policy(self, kind: Kind, owner: str, name: str) -> None:
        with self._database.transaction() as database:
            deleted = database.execute(
                "DELETE FROM policies WHERE entity = ? AND name = ?",
                (_find(database, kind, owner).id, name),
            )
            if not deleted.rowcount:
                raise EntityNotFound(f"The {kind} has no policy with that name.")


def _allows(rows: list[tuple[str]], action: str, resource: str) -> bool:
    """What policies decide together. Each row has the document of one."""
    statements = [statement for (document,) in rows for statement in _parse_policy(document)]
    return policy.is_allowed(statements, action, resource)


def _find(database: sqlite3.Connection, kind: Kind, name: str) -> Entity:
    # The case must match, because it does in the policies that were asked about this name.
    row = database.execute(
        "SELECT kind, name, id, created_at, trust_policy FROM entities "
        "WHERE kind = ? AND name = ? AND name = ? COLLATE BINARY",
        (kind.value, name, name),
    ).fetchone()
    if row is None:
        raise EntityNotFound(f"There is no {kind} with that name.")
    return _to_entity(row)


def _to_entity(row: tuple[Any, ...]) -> Entity:
    kind, name, entity_id, created_at, trust_policy = row
    return Entity(Kind(kind), name, entity_id, _to_datetime(created_at), trust_policy)


def _check_name(name: str, longest: int) -> None:
    if len(name) > longest or not _NAME.fullmatch(name):
        raise InvalidInput(
            f"A name must have 1 to {longest} characters, which may be letters, digits and _+=,.@-"
        )


def _check_document(document: str) -> None:
    if len(document) > _MAX_DOCUMENT or not _DOCUMENT.fullmatch(document):
        raise InvalidInput("The policy is too long, or has characters that are not allowed.")


def _check_trust_policy(document: str) -> None:
    _check_document(document)
    policy.parse_trust_policy(document)
    if _size(document) > _MAX_TRUST_POLICY:
        raise LimitExceeded(f"A trust policy may have {_MAX_TRUST_POLICY} characters.")


def _size(document: str) -> int:
    return len(re.sub(r"[ \t\n\r]", "", document))


def _new_id(prefix: str) -> str:
    """AWS's IDs look like this too, and have 20 characters."""
    return prefix + "".join(secrets.choice(_ID_CHARACTERS) for _ in range(16))


def _now() -> int:
    return int(datetime.now(UTC).timestamp())


def _to_datetime(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)
