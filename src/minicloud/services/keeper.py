"""Keeps one service the way it should be: with one task, or none.

There is one keeper for each service, and only its loop starts and stops containers. What the
service should be is in the store. After changing that, wake its keeper.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.podman import PodmanUnavailable
from minicloud.services.containers import Containers, Images, LocalImage, Log, Network
from minicloud.services.errors import ClusterNotFound, ServiceNotFound
from minicloud.services.models import (
    ContainerState,
    Definition,
    Event,
    Service,
    Status,
    StopCode,
    Task,
    TaskStatus,
)
from minicloud.services.store import Store
from minicloud.services.volumes import Volumes

_log = logging.getLogger("minicloud.services")

# A task that has run for this long was working, whatever happens next.
_WORKING_AFTER = 60
_LONGEST_DELAY = 300
_MAX_EVENTS = 100
_MAX_STOPPED = 10
_MAX_REASON = 1000


@dataclass(frozen=True)
class Shared:
    """What the keepers of all services have in common."""

    store: Store
    images: Images
    volumes: Volumes
    read_secrets: Callable[[Definition], Mapping[str, Mapping[str, str]]]
    """The values of the secrets, by container and then by variable. May block."""
    reserve: Callable[[str, int], bool]
    """Take memory for a service, in MiB, if there is enough. With 0, it is given back."""


class TaskFailed(Exception):
    """A task has stopped by itself, or could not start."""

    def __init__(self, code: StopCode, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason[:_MAX_REASON]


class SecretUnavailable(Exception):
    """The message is for whoever may see the service, and must not have any secret in it."""


class Keeper:
    def __init__(
        self,
        service: Service,
        containers: Containers,
        shared: Shared,
        on_deleted: Callable[[], object],
    ) -> None:
        self.key = f"{service.cluster}/{service.name}"
        self.current: Task | None = None
        """Until its containers are gone."""
        self.stopped: tuple[Task, ...] = ()
        """The newest comes first. Always replaced and never changed, because threads read it."""
        self.events: tuple[Event, ...] = ()
        self.logs: dict[tuple[str, str], Log] = {}
        """What containers have written, by the family of their task and their name."""
        self._cluster = service.cluster
        self._name = service.name
        self._containers = containers
        self._shared = shared
        self._on_deleted = on_deleted
        self.has_leftovers = True
        """Whether containers that uses() doesn't know about may be using any volume."""
        self._volumes: frozenset[str] = frozenset()
        self._user_reason: str | None = None
        self._wake = asyncio.Event()
        self._closing = False
        self._loop = asyncio.create_task(self._run())

    def wake(self) -> None:
        """Say that what the store has about this service is different, or that memory is free."""
        self._wake.set()

    def stop_task(self, id: str, reason: str) -> None:
        """Replace a task, because someone asked for it."""
        if self.current and self.current.id == id and self.current.should_run:
            self._user_reason = reason
            self._change(lambda task: replace(task, stopping_at=_now()))
            self._wake.set()

    def close(self) -> None:
        """Begin to stop, because the server does."""
        self._closing = True
        self._wake.set()

    async def wait_closed(self) -> None:
        await self._loop

    def uses(self, volume: str) -> bool:
        """Only a shared one. The answer stays the same while Volumes.using() has the volume."""
        return volume in self._volumes

    async def pause(self) -> None:
        await self._containers.pause(self._names())

    async def resume(self) -> None:
        await self._containers.resume(self._names())

    def _names(self) -> list[str]:
        return [container.name for container in self.current.containers] if self.current else []

    async def _run(self) -> None:
        failures = 0
        deployment = None
        while not self._closing:
            self._wake.clear()
            service = None
            try:
                service = await self._read()
                if service and service.deployment != deployment:
                    # It may be what repairs the service.
                    deployment = service.deployment
                    failures = 0
                if service is None or service.status is not Status.ACTIVE:
                    if await self._finish_deletion(service):
                        return
                elif service.desired_count == 0:
                    await self._remove_all()
                    failures = 0
                    await self._wake.wait()
                elif worked := await self._run_task(service):
                    failures = 0
                elif worked is not None:
                    failures += 1
                    await self._pause(min(2 ** (failures - 1), _LONGEST_DELAY), service)
            except Exception as error:  # noqa: BLE001
                # Such as a full disk. Without this, nothing would look after the service.
                failures += 1
                self._warn("an error", repr(error))
                delay = min(2 ** (failures - 1), _LONGEST_DELAY)
                try:
                    await self._pause(delay, service)
                except Exception:  # noqa: BLE001
                    # The store can't be read either. Nothing catches what is raised here, so the
                    # service would be left alone.
                    await self._pause(delay, None)

    async def _remove_all(self) -> None:
        await self._containers.remove_all()
        self.has_leftovers = False

    async def _read(self) -> Service | None:
        try:
            return await run_in_threadpool(
                self._shared.store.get_service, self._cluster, self._name
            )
        except (ClusterNotFound, ServiceNotFound):
            return None

    async def _finish_deletion(self, service: Service | None) -> bool:
        """Return whether it is gone for good. The same name may be in use again already."""
        await self._remove_all()
        if service and service.status is Status.DRAINING:
            await run_in_threadpool(self._shared.store.finish_deletion, service)
        if self._wake.is_set():
            return False
        self._on_deleted()
        return True

    async def _pause(self, seconds: float, service: Service | None) -> None:
        """Wait for a while, or until the service should be different."""
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                if service:
                    # Not for just any change, such as that memory is free.
                    await self._until_replaced(service)
                elif not self._closing:
                    self._wake.clear()
                    await self._wake.wait()

    async def _until_replaced(self, service: Service) -> tuple[StopCode, str]:
        """Wait until the task that runs for a service should not. Return why."""
        while True:
            if self._closing:
                return StopCode.BY_SERVICE, "The server is stopping"
            if self._user_reason is not None:
                return StopCode.BY_USER, self._user_reason
            self._wake.clear()
            newest = await self._read()
            if (
                newest is None
                or newest.status is not Status.ACTIVE
                or newest.desired_count == 0
                or newest.deployment != service.deployment
            ):
                deployment = newest.deployment if newest else service.deployment
                return (
                    StopCode.BY_SERVICE,
                    f"Scaling activity initiated by (deployment {deployment})",
                )
            if not self._closing and self._user_reason is None:
                await self._wake.wait()

    # One task

    async def _run_task(self, service: Service) -> bool | None:
        """Return whether it worked for a while, or None if it was stopped before that."""
        definition = await run_in_threadpool(
            self._shared.store.get_definition, service.family, service.revision
        )
        # First of all, because what is left over may still be using the volumes.
        await self._remove_all()
        if not self._shared.reserve(self.key, definition.settings.memory):
            message = "was unable to place a task because the memory for services is taken"
            if not self.events or message not in self.events[0].message:
                self._add_event(
                    f"{message}. It needs {definition.settings.memory} MiB. Stop another "
                    "service, or start the server with a higher --max-service-memory."
                )
            if not self._closing:
                await self._wake.wait()
            return None
        # Those of another family are no longer shown.
        self.logs = {key: log for key, log in self.logs.items() if key[0] == service.family}
        self.current = Task(
            id=uuid.uuid4().hex,
            cluster=service.cluster,
            service=service.name,
            family=service.family,
            revision=service.revision,
            deployment=service.deployment,
            containers=[
                ContainerState(container.name, container.image)
                for container in definition.settings.containers
            ],
            created_at=_now(),
        )
        try:
            code, reason = await self._live(service, definition)
        finally:
            try:
                await self._clean_up(definition)
            finally:
                # It was only about this task, and nobody can stop the next one yet.
                self._user_reason = None
                self._shared.reserve(self.key, 0)
        started_at, stopped_at = self.stopped[0].started_at, self.stopped[0].stopped_at
        worked = (
            started_at is not None
            and stopped_at is not None
            and (stopped_at - started_at).total_seconds() > _WORKING_AFTER
        )
        if code in (StopCode.BY_USER, StopCode.BY_SERVICE):
            return worked or None
        self._warn("a task has stopped", reason)
        return worked

    async def _live(self, service: Service, definition: Definition) -> tuple[StopCode, str]:
        """Run the containers until one ends, or the task should. Then stop them."""
        followers: dict[str, asyncio.Task[None]] = {}
        networks: list[Network] = []
        working = asyncio.create_task(self._work(service, definition, followers, networks))
        replaced = asyncio.create_task(self._until_replaced(service))
        try:
            await asyncio.wait([working, replaced], return_when=asyncio.FIRST_COMPLETED)
            code, reason = StopCode.FAILED_TO_START, "an unknown error"
            if working.done():
                error = working.exception()
                if isinstance(error, TaskFailed):
                    code, reason = error.code, error.reason
                elif error:
                    reason = (str(error) or type(error).__name__)[:_MAX_REASON]
            elif error := replaced.exception():
                # The store can't be read. Whatever looks at it next deals with that.
                code, reason = StopCode.BY_SERVICE, f"The service can't be looked up: {error!r}"
            else:
                code, reason = replaced.result()
        finally:
            for task in (working, replaced):
                task.cancel()
            await asyncio.gather(working, replaced, return_exceptions=True)
        if self.current and self.current.started_at is None and code is StopCode.CONTAINER_EXITED:
            code = StopCode.FAILED_TO_START
        self._change(
            lambda task: replace(
                task,
                status=TaskStatus.STOPPING,
                stopping_at=task.stopping_at or _now(),
                stop_code=code,
                stopped_reason=reason,
            )
        )
        try:
            # A copy of a volume that is being made needs its containers to stay paused.
            async with self._shared.volumes.using(self._volumes):
                self.has_leftovers = True
                await self._containers.stop([one.name for one in definition.settings.containers])
                for container in definition.settings.containers:
                    await self._note_end(container.name)
        finally:
            for network in networks:
                network.close()
        await self._remove_all()
        await asyncio.gather(*followers.values())
        return code, reason

    async def _work(
        self,
        service: Service,
        definition: Definition,
        followers: dict[str, asyncio.Task[None]],
        networks: list[Network],
    ) -> None:
        """Start the containers, and wait for one to end. Always raises an exception."""
        settings = definition.settings
        found = await self._find_images(service, definition)
        for container in settings.containers:
            digest = found[container.name].digest
            self._change_container(container.name, partial(replace, digest=digest))
        try:
            secrets = await run_in_threadpool(self._shared.read_secrets, definition)
        except SecretUnavailable as error:
            raise TaskFailed(
                StopCode.FAILED_TO_START, f"ResourceInitializationError: {error}"
            ) from error
        shared = {volume.name for volume in settings.volumes if volume.shared}
        async with self._shared.volumes.using(shared):
            self._volumes = frozenset(shared)
            paths = await self._make_volumes(definition, shared, found)
            network = await self._containers.start_network()
            networks.append(network)
            for container in settings.containers:
                await self._containers.create(
                    container, found[container.name], paths, secrets.get(container.name, {})
                )
            for container in settings.containers:
                log = self.logs.setdefault((service.family, container.name), Log())
                followers[container.name] = await self._containers.start(container.name, log)
                state = await self._containers.look_at(container.name)
                if state is None or not state.started:
                    lines = log.end(_MAX_REASON).decode(errors="replace").splitlines()
                    raise TaskFailed(
                        StopCode.FAILED_TO_START,
                        f"CannotStartContainerError: {lines[-1] if lines else 'no reason given'}",
                    )
                self._change_container(container.name, partial(replace, status=TaskStatus.RUNNING))
        self._change(lambda task: replace(task, status=TaskStatus.RUNNING, started_at=_now()))
        self._add_event(f"has started 1 tasks: (task {self.current.id if self.current else ''}).")
        self._add_event("has reached a steady state.")
        watching = asyncio.create_task(network.watch())
        waiting = {followers[one.name]: one for one in settings.containers}
        try:
            while True:
                ended, _ = await asyncio.wait(
                    [watching, *waiting], return_when=asyncio.FIRST_COMPLETED
                )
                if watching in ended:
                    raise TaskFailed(StopCode.CONTAINER_EXITED, "The network of the task has gone")
                for one in [waiting.pop(task) for task in waiting.keys() & ended]:
                    await self._note_end(one.name)
                    if one.essential:
                        raise TaskFailed(
                            StopCode.CONTAINER_EXITED, "Essential container in task exited"
                        )
        finally:
            watching.cancel()

    async def _find_images(self, service: Service, definition: Definition) -> dict[str, LocalImage]:
        """Those that this deployment has used before, or else the newest ones."""
        images, store = self._shared.images, self._shared.store
        kept = await run_in_threadpool(store.get_images, service)
        found = {}
        for container in definition.settings.containers:
            before = kept.get(container.name)
            image = await images.find(before[0]) if before else None
            if image is None:
                try:
                    image = await images.pull(container.image, before[1] if before else None)
                except PodmanUnavailable as error:
                    # Like ECS, which then uses what there is.
                    image = None if before else await images.find(container.image)
                    if image is None:
                        raise TaskFailed(
                            StopCode.FAILED_TO_START, f"CannotPullContainerError: {error}"
                        ) from error
                    self._add_event(
                        f"could not look for a newer image {container.image}, and uses the one "
                        "that is already on the machine."
                    )
            # Podman may know the same image by several digests, and give another one later.
            found[container.name] = LocalImage(*before) if before else image
        images_used = {name: (image.id, image.digest) for name, image in found.items()}
        if images_used != kept:
            await run_in_threadpool(store.keep_images, service, images_used)
        return found

    async def _make_volumes(
        self, definition: Definition, shared: set[str], images: Mapping[str, LocalImage]
    ) -> dict[str, Path]:
        paths: dict[str, Path] = {}
        for container in definition.settings.containers:
            for mounted in container.mounts:
                name, image = mounted.volume, images[container.name].id
                if name in paths:
                    continue
                if name in shared:
                    paths[name] = await self._shared.volumes.shared(name, image, mounted.path)
                elif self.current:
                    paths[name] = await self._shared.volumes.scratch(
                        self.current.id, name, image, mounted.path
                    )
        return paths

    async def _note_end(self, container: str) -> None:
        state = await self._containers.look_at(container)
        exit_code = state.exit_code if state and state.started else None
        reason = None
        if state and state.out_of_memory:
            reason = "OutOfMemoryError: Container killed due to memory usage"
        self._change_container(
            container,
            lambda one: replace(one, status=TaskStatus.STOPPED, exit_code=exit_code, reason=reason),
        )

    async def _clean_up(self, definition: Definition) -> None:
        """Remove what is left of a task, whatever has gone wrong."""
        task = self.current
        if task is None:
            return
        self._volumes = frozenset()
        stopped = replace(
            task,
            status=TaskStatus.STOPPED,
            stopping_at=task.stopping_at or _now(),
            stopped_at=_now(),
            containers=[replace(one, status=TaskStatus.STOPPED) for one in task.containers],
        )
        self.stopped = (stopped, *self.stopped)[:_MAX_STOPPED]
        self.current = None
        if any(not volume.shared for volume in definition.settings.volumes):
            await self._shared.volumes.remove_scratch(task.id)

    # What others can see

    def _change(self, change: Callable[[Task], Task]) -> None:
        if self.current:
            self.current = change(self.current)

    def _change_container(
        self, name: str, change: Callable[[ContainerState], ContainerState]
    ) -> None:
        self._change(
            lambda task: replace(
                task,
                containers=[change(one) if one.name == name else one for one in task.containers],
            )
        )

    def _add_event(self, what: str) -> None:
        event = Event(str(uuid.uuid4()), _now(), f"(service {self._name}) {what}")
        self.events = (event, *self.events)[:_MAX_EVENTS]

    def _warn(self, problem: str, reason: str) -> None:
        self._add_event(f"has a problem: {problem}: {reason}")
        _log.warning(json.dumps({"service": self.key, "problem": problem, "exception": reason}))


def _now() -> datetime:
    return datetime.now(UTC)
