"""The services component as the others see it."""

from collections.abc import Sequence
from pathlib import Path

from minicloud.identity import ACCOUNT
from minicloud.services.models import (
    Cluster,
    Definition,
    DefinitionSettings,
    Page,
    Service,
    Status,
)
from minicloud.services.store import Store


class Services:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(self, directory: Path, region: str) -> None:
        self._store = Store(directory)
        self._region = region

    def close(self) -> None:
        self._store.close()

    def check(self) -> None:
        """Raise an exception unless this component can work. It can without running services."""
        self._store.check()

    def arn(self, kind: str, name: str) -> str:
        """Of a `cluster`, `service`, `task` or `task-definition`."""
        return f"arn:aws:ecs:{self._region}:{ACCOUNT}:{kind}/{name}"

    # Clusters

    def create_cluster(self, name: str) -> Cluster:
        """Return the one that exists, if there is one."""
        return self._store.create_cluster(name)

    def find_clusters(self, names: Sequence[str]) -> Sequence[Cluster]:
        """Those that exist, or have existed."""
        return self._store.find_clusters(names)

    def list_clusters(self, *, after: str = "", limit: int) -> Page[Cluster]:
        return self._store.list_clusters(after=after, limit=limit)

    def delete_cluster(self, name: str) -> Cluster:
        return self._store.delete_cluster(name)

    # Task definitions

    def register(self, family: str, settings: DefinitionSettings) -> Definition:
        return self._store.register(family, settings)

    def get_definition(self, family: str, revision: int | None = None) -> Definition:
        """Without a revision, the newest one that is active."""
        return self._store.get_definition(family, revision)

    def deregister(self, family: str, revision: int) -> Definition:
        """What uses it goes on, but nothing new can."""
        return self._store.deregister(family, revision)

    def list_definitions(
        self,
        *,
        family: str | None = None,
        status: Status = Status.ACTIVE,
        after: tuple[str, int] = ("", 0),
        limit: int,
    ) -> Page[tuple[str, int]]:
        """Families and revisions, in this order."""
        return self._store.list_definitions(family=family, status=status, after=after, limit=limit)

    # Services

    def create_service(
        self,
        cluster: str,
        name: str,
        definition: tuple[str, int | None],
        desired_count: int,
        token: str | None = None,
    ) -> Service:
        """With the token of the request that created a service, return that one."""
        return self._store.create_service(cluster, name, definition, desired_count, token)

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
        return self._store.update_service(
            cluster, name, definition=definition, desired_count=desired_count, deploy=deploy
        )

    def delete_service(self, cluster: str, name: str, *, force: bool = False) -> Service:
        service = self._store.delete_service(cluster, name, force=force)
        self._store.finish_deletion(service)
        return service

    def get_service(self, cluster: str, name: str) -> Service:
        """It may have been deleted."""
        return self._store.get_service(cluster, name)

    def list_services(self, cluster: str, *, after: str = "", limit: int) -> Page[Service]:
        return self._store.list_services(cluster, after=after, limit=limit)
