"""Clusters, task definitions and services in SQLite. It says what should run, not what does."""

import json
import sqlite3
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.services import definitions, schema
from minicloud.services.errors import (
    ClusterNotEmpty,
    ClusterNotFound,
    InvalidDefinition,
    InvalidSetting,
    ServiceNotActive,
    ServiceNotFound,
)
from minicloud.services.models import (
    Cluster,
    Definition,
    DefinitionSettings,
    Page,
    Service,
    Status,
)

DATABASE = "metadata.sqlite3"

_CLUSTERS = """
SELECT name, deleted,
    (SELECT count(*) FROM services WHERE cluster = clusters.name AND status = 'ACTIVE')
FROM clusters
"""
_DEFINITION = "SELECT family, revision, settings, registered_at, deregistered_at FROM definitions"
_SERVICE = """
SELECT cluster, name, family, revision, desired_count, status, deployment, created_at, deployed_at
FROM services
"""


class Store:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._database = Database(directory / DATABASE, schema.STEPS)

    def close(self) -> None:
        self._database.close()

    def check(self) -> None:
        self._database.check()

    # Clusters

    def create_cluster(self, name: str) -> Cluster:
        """Return the one that exists, if there is one."""
        definitions.check_name(name, "clusterName")
        with self._database.transaction() as rows:
            rows.execute(
                "INSERT INTO clusters (name) VALUES (?) ON CONFLICT DO UPDATE SET deleted = 0",
                (name,),
            )
            return _find_cluster(rows, name)

    def find_clusters(self, names: Sequence[str]) -> Sequence[Cluster]:
        """Those that exist, or have existed."""
        with self._database.transaction() as rows:
            found = (
                rows.execute(f"{_CLUSTERS} WHERE name = ?", (name,)).fetchone() for name in names
            )
            return [_to_cluster(row) for row in found if row]

    def list_clusters(self, *, after: str = "", limit: int) -> Page[Cluster]:
        with self._database.transaction() as rows:
            found = rows.execute(
                f"{_CLUSTERS} WHERE NOT deleted AND name > ? ORDER BY name LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        return Page([_to_cluster(row) for row in found[:limit]], len(found) > limit)

    def delete_cluster(self, name: str) -> Cluster:
        with self._database.transaction() as rows:
            _find_cluster(rows, name)
            left = rows.execute(
                "SELECT 1 FROM services WHERE cluster = ? AND status != 'INACTIVE'", (name,)
            ).fetchone()
            if left:
                raise ClusterNotEmpty("The cluster still has services.")
            rows.execute("UPDATE clusters SET deleted = 1 WHERE name = ?", (name,))
            return _to_cluster(rows.execute(f"{_CLUSTERS} WHERE name = ?", (name,)).fetchone())

    # Task definitions

    def register(self, family: str, settings: DefinitionSettings) -> Definition:
        definitions.check_name(family, "family")
        definitions.check(settings)
        with self._database.transaction() as rows:
            # None is ever removed, so no number is used twice.
            [last] = rows.execute(
                "SELECT coalesce(max(revision), 0) FROM definitions WHERE family = ?", (family,)
            ).fetchone()
            rows.execute(
                "INSERT INTO definitions VALUES (?, ?, ?, ?, NULL)",
                (family, last + 1, definitions.to_json(settings), _now()),
            )
            return _find_definition(rows, family, last + 1)

    def get_definition(self, family: str, revision: int | None = None) -> Definition:
        """Without a revision, the newest one that is active."""
        with self._database.transaction() as rows:
            return _find_definition(rows, family, revision)

    def deregister(self, family: str, revision: int) -> Definition:
        with self._database.transaction() as rows:
            rows.execute(
                "UPDATE definitions SET deregistered_at = ? "
                "WHERE family = ? AND revision = ? AND deregistered_at IS NULL",
                (_now(), family, revision),
            )
            return _find_definition(rows, family, revision)

    def list_definitions(
        self,
        *,
        family: str | None = None,
        status: Status = Status.ACTIVE,
        after: tuple[str, int] = ("", 0),
        limit: int,
    ) -> Page[tuple[str, int]]:
        """Families and revisions, in this order."""
        with self._database.transaction() as rows:
            found = rows.execute(
                "SELECT family, revision FROM definitions "
                "WHERE (:family IS NULL OR family = :family) "
                "AND (deregistered_at IS NULL) = :active "
                "AND (family, revision) > (:after_family, :after_revision) "
                "ORDER BY family, revision LIMIT :limit",
                {
                    "family": family,
                    "active": status is Status.ACTIVE,
                    "after_family": after[0],
                    "after_revision": after[1],
                    "limit": limit + 1,
                },
            ).fetchall()
        return Page(found[:limit], len(found) > limit)

    # Services

    def create_service(
        self,
        cluster: str,
        name: str,
        definition: tuple[str, int | None],
        desired_count: int,
        token: str | None,
    ) -> Service:
        """With the token of the request that created a service, return that one."""
        definitions.check_name(name, "serviceName")
        with self._database.transaction() as rows:
            _find_cluster(rows, cluster)
            found = rows.execute(
                "SELECT client_token, status FROM services WHERE cluster = ? AND name = ?",
                (cluster, name),
            ).fetchone()
            if found and found[1] != Status.INACTIVE:
                if token is not None and token == found[0] and found[1] == Status.ACTIVE:
                    return _find_service(rows, cluster, name)
                raise InvalidSetting("Creation of service was not idempotent.")
            family, revision = _choose_definition(rows, definition)
            now = _now()
            rows.execute(
                "INSERT OR REPLACE INTO services "
                "VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, NULL, ?, ?)",
                (
                    *(cluster, name, family, revision, desired_count),
                    *(_new_deployment(), token, now, now),
                ),
            )
            return _find_service(rows, cluster, name)

    def update_service(
        self,
        cluster: str,
        name: str,
        *,
        definition: tuple[str, int | None] | None = None,
        desired_count: int | None = None,
        deploy: bool = False,
    ) -> Service:
        """With `deploy`, its task is replaced even if the definition is the same."""
        with self._database.transaction() as rows:
            service = _find_active(rows, cluster, name)
            chosen = (service.family, service.revision)
            if definition is not None and definition != chosen:
                chosen = _choose_definition(rows, definition)
            if deploy or chosen != (service.family, service.revision):
                rows.execute(
                    "UPDATE services SET family = ?, revision = ?, deployment = ?, "
                    "deployed_at = ?, images = NULL "
                    "WHERE cluster = ? AND name = ?",
                    (*chosen, _new_deployment(), _now(), cluster, name),
                )
            if desired_count is not None:
                rows.execute(
                    "UPDATE services SET desired_count = ? WHERE cluster = ? AND name = ?",
                    (desired_count, cluster, name),
                )
            return _find_service(rows, cluster, name)

    def delete_service(self, cluster: str, name: str, *, force: bool = False) -> Service:
        """It is draining until finish_deletion(). Without `force`, it may not want any task."""
        with self._database.transaction() as rows:
            _find_cluster(rows, cluster)
            service = _find_service(rows, cluster, name)
            if service.status is Status.INACTIVE:
                raise ServiceNotFound("Service not found.")
            if service.desired_count and not force:
                raise InvalidSetting(
                    "The service cannot be stopped while it is scaled above 0. Set its "
                    "desiredCount to 0 first, or use force."
                )
            _set_status(rows, service, Status.DRAINING)
            return _find_service(rows, cluster, name)

    def finish_deletion(self, service: Service) -> None:
        """Say that nothing of it is running any more."""
        with self._database.transaction() as rows:
            _set_status(rows, service, Status.INACTIVE)

    def get_images(self, service: Service) -> dict[str, tuple[str, str]]:
        """The ID and digest that the current deployment has used for each container."""
        with self._database.transaction() as rows:
            found = rows.execute(
                "SELECT images FROM services WHERE cluster = ? AND name = ? AND deployment = ?",
                (service.cluster, service.name, service.deployment),
            ).fetchone()
        images = json.loads(found[0]) if found and found[0] else {}
        return {name: (id, digest) for name, (id, digest) in images.items()}

    def keep_images(self, service: Service, images: Mapping[str, tuple[str, str]]) -> None:
        with self._database.transaction() as rows:
            rows.execute(
                "UPDATE services SET images = ? WHERE cluster = ? AND name = ? AND deployment = ?",
                (json.dumps(images), service.cluster, service.name, service.deployment),
            )

    def get_service(self, cluster: str, name: str) -> Service:
        """It may have been deleted."""
        with self._database.transaction() as rows:
            _find_cluster(rows, cluster)
            return _find_service(rows, cluster, name)

    def list_services(self, cluster: str, *, after: str = "", limit: int) -> Page[Service]:
        with self._database.transaction() as rows:
            _find_cluster(rows, cluster)
            found = rows.execute(
                f"{_SERVICE} WHERE cluster = ? AND status = 'ACTIVE' AND name > ? "
                "ORDER BY name LIMIT ?",
                (cluster, after, limit + 1),
            ).fetchall()
        return Page([_to_service(row) for row in found[:limit]], len(found) > limit)

    def all_services(self) -> Sequence[Service]:
        """Those that something may be running for, the oldest first."""
        with self._database.transaction() as rows:
            return [
                _to_service(row)
                for row in rows.execute(
                    f"{_SERVICE} WHERE status != 'INACTIVE' ORDER BY created_at, cluster, name"
                )
            ]

    def user_of_volume(self, name: str) -> str | None:
        """The name of a service that should be running and uses this shared volume."""
        for service in self.all_services():
            settings = self.get_definition(service.family, service.revision).settings
            shared = {volume.name for volume in settings.volumes if volume.shared}
            if service.desired_count and name in shared:
                return service.name
        return None


def _find_cluster(rows: sqlite3.Connection, name: str) -> Cluster:
    row = rows.execute(f"{_CLUSTERS} WHERE name = ? AND NOT deleted", (name,)).fetchone()
    if row is None:
        raise ClusterNotFound("Cluster not found.")
    return _to_cluster(row)


def _find_definition(rows: sqlite3.Connection, family: str, revision: int | None) -> Definition:
    row = rows.execute(
        f"{_DEFINITION} WHERE family = ? AND "
        + ("deregistered_at IS NULL" if revision is None else "revision = ?")
        + " ORDER BY revision DESC LIMIT 1",
        (family,) if revision is None else (family, revision),
    ).fetchone()
    if row is None:
        raise InvalidDefinition("Unable to describe task definition.")
    family, revision, settings, registered_at, deregistered_at = row
    return Definition(
        family,
        revision,
        definitions.from_json(settings),
        _to_datetime(registered_at),
        None if deregistered_at is None else _to_datetime(deregistered_at),
    )


def _choose_definition(
    rows: sqlite3.Connection, definition: tuple[str, int | None]
) -> tuple[str, int]:
    found = _find_definition(rows, *definition)
    if found.status is not Status.ACTIVE:
        raise InvalidDefinition("TaskDefinition is inactive")
    return found.family, found.revision


def _find_service(rows: sqlite3.Connection, cluster: str, name: str) -> Service:
    row = rows.execute(f"{_SERVICE} WHERE cluster = ? AND name = ?", (cluster, name)).fetchone()
    if row is None:
        raise ServiceNotFound("Service not found.")
    return _to_service(row)


def _find_active(rows: sqlite3.Connection, cluster: str, name: str) -> Service:
    _find_cluster(rows, cluster)
    service = _find_service(rows, cluster, name)
    if service.status is not Status.ACTIVE:
        raise ServiceNotActive("Service was not ACTIVE.")
    return service


def _set_status(rows: sqlite3.Connection, service: Service, status: Status) -> None:
    rows.execute(
        "UPDATE services SET status = ?, desired_count = 0 WHERE cluster = ? AND name = ?",
        (status, service.cluster, service.name),
    )


def _to_cluster(row: tuple[Any, ...]) -> Cluster:
    name, deleted, services = row
    return Cluster(name, Status.INACTIVE if deleted else Status.ACTIVE, services)


def _to_service(row: tuple[Any, ...]) -> Service:
    cluster, name, family, revision, desired_count, status, deployment, created, deployed = row
    return Service(
        cluster=cluster,
        name=name,
        family=family,
        revision=revision,
        desired_count=desired_count,
        status=Status(status),
        deployment=deployment,
        created_at=_to_datetime(created),
        deployed_at=_to_datetime(deployed),
    )


def _new_deployment() -> str:
    return f"ecs-svc/{uuid.uuid4().int % 10**19:019}"


def _now() -> int:
    return time.time_ns() // 1_000_000


def _to_datetime(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=milliseconds)
