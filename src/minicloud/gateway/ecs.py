"""ECS's requests about clusters, task definitions and services.

https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_Operations.html
"""

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from minicloud.gateway.errors import ECSError, RequestError
from minicloud.gateway.json_api import (
    invalid,
    not_implemented,
    page_token,
    read_page_token,
    refuse_unknown,
    service_code,
    text,
)
from minicloud.gateway.target_api import TargetCall, TargetOperation, TargetService
from minicloud.identity import Kind, entity_arn
from minicloud.services import (
    Cluster,
    ClusterNotEmpty,
    ClusterNotFound,
    ContainerSettings,
    Definition,
    DefinitionSettings,
    InvalidDefinition,
    InvalidSetting,
    Mount,
    Service,
    ServiceNotActive,
    ServiceNotFound,
    Services,
    ServicesError,
    Status,
    Task,
    TaskNotFound,
    TaskStatus,
    Volume,
)

# A task definition with 10 containers, each with many variables, needs far less.
_MAX_BODY = 1024 * 1024
_MAX_PAGE = 100
_MAX_NAMES = {"clusters": 100, "services": 10, "tasks": 100}
_DEFAULT_CLUSTER = "default"

_SERVICES_ERRORS: dict[type[ServicesError], str] = {
    ClusterNotEmpty: "ClusterContainsServicesException",
    ClusterNotFound: "ClusterNotFoundException",
    InvalidDefinition: "ClientException",
    InvalidSetting: "InvalidParameterException",
    ServiceNotActive: "ServiceNotActiveException",
    ServiceNotFound: "ServiceNotFoundException",
    TaskNotFound: "InvalidParameterException",
}

_Call = TargetCall[Services]


# Clusters


def _create_cluster(call: _Call) -> object:
    name = text(call.given, "clusterName", _DEFAULT_CLUSTER)
    call.authorise(call.component.arn("cluster", name))
    return {"cluster": _describe_cluster(call, call.component.create_cluster(name))}


def _describe_clusters(call: _Call) -> object:
    _check_include(call, {"ATTACHMENTS", "CONFIGURATIONS", "SETTINGS", "STATISTICS", "TAGS"})
    names = [_short_name(call, "cluster", each) for each in _names(call, "clusters", False)]
    names = names or [_DEFAULT_CLUSTER]
    for name in names:
        call.authorise(call.component.arn("cluster", name))
    found = {cluster.name: cluster for cluster in call.component.find_clusters(names)}
    return {
        "clusters": [_describe_cluster(call, cluster) for cluster in found.values()],
        "failures": _missing(call, "cluster", [name for name in names if name not in found]),
    }


def _list_clusters(call: _Call) -> object:
    call.authorise("*")
    page = call.component.list_clusters(after=_after(call), limit=_limit(call, _MAX_PAGE))
    names = [cluster.name for cluster in page.entries]
    return _page(call, "clusterArns", "cluster", names, page.truncated, names[-1:])


def _delete_cluster(call: _Call) -> object:
    name = _short_name(call, "cluster", text(call.given, "cluster"))
    call.authorise(call.component.arn("cluster", name))
    return {"cluster": _describe_cluster(call, call.component.delete_cluster(name))}


# Task definitions


def _register(call: _Call) -> object:
    family = text(call.given, "family")
    # Its number isn't known yet.
    call.authorise(call.component.arn("task-definition", f"{family}:*"))
    if text(call.given, "networkMode", "bridge") != "awsvpc":
        raise not_implemented("networkMode")
    compatibilities = _texts(call.given, "requiresCompatibilities")
    if not set(compatibilities) <= {"EC2"}:
        raise not_implemented("requiresCompatibilities")
    for name in ("tags", "placementConstraints", "inferenceAccelerators"):
        if call.given.get(name, []) != []:
            raise not_implemented(name)
    role = None
    if "executionRoleArn" in call.given:
        role = _role(call, text(call.given, "executionRoleArn"))
    settings = DefinitionSettings(
        containers=[_container(each) for each in _structures(call.given, "containerDefinitions")],
        volumes=[_volume(each) for each in _structures(call.given, "volumes")],
        execution_role=role,
        compatibilities=compatibilities,
    )
    return {"taskDefinition": _describe_definition(call, call.component.register(family, settings))}


def _role(call: _Call, arn: str) -> str:
    """The name of a role that the caller may give to a task."""
    prefix = entity_arn(Kind.ROLE, "")
    name = arn.removeprefix(prefix)
    if not arn.startswith(prefix) or not name:
        raise ECSError("ClientException", f"The executionRoleArn must start with {prefix}")
    call.authorise_action("iam:PassRole", arn)
    # Whether it exists shows when a task starts, as in AWS.
    return name


# These have no effect if they are empty, and the provider may send them.
_EMPTY = frozenset(
    {
        "credentialSpecs",
        "dependsOn",
        "dnsSearchDomains",
        "dnsServers",
        "dockerLabels",
        "dockerSecurityOptions",
        "environmentFiles",
        "extraHosts",
        "links",
        "resourceRequirements",
        "systemControls",
        "ulimits",
        "volumesFrom",
    }
)
_CONTAINER = frozenset(
    {
        "command",
        "cpu",
        "entryPoint",
        "environment",
        "essential",
        "image",
        "memory",
        "mountPoints",
        "name",
        "portMappings",
        "secrets",
        "stopTimeout",
        "user",
        "workingDirectory",
    }
)


def _container(given: Mapping[str, Any]) -> ContainerSettings:
    refuse_unknown(
        {name: each for name, each in given.items() if each or name not in _EMPTY}, _CONTAINER
    )
    if "memory" not in given:
        raise ECSError("ClientException", "Every container needs memory.")
    return ContainerSettings(
        name=text(given, "name", ""),
        image=text(given, "image", ""),
        memory=_number(given, "memory"),
        essential=_boolean(given, "essential", True),
        cpu=_number(given, "cpu") if "cpu" in given else None,
        entry_point=_texts(given, "entryPoint") if "entryPoint" in given else None,
        command=_texts(given, "command") if "command" in given else None,
        environment=_text_pairs(given, "environment", "value"),
        secrets=_text_pairs(given, "secrets", "valueFrom"),
        mounts=[_mount(each) for each in _structures(given, "mountPoints")],
        stop_timeout=_number(given, "stopTimeout") if "stopTimeout" in given else None,
        user=text(given, "user") if "user" in given else None,
        working_directory=text(given, "workingDirectory") if "workingDirectory" in given else None,
        ports=[_port(each) for each in _structures(given, "portMappings")],
    )


def _mount(given: Mapping[str, Any]) -> Mount:
    refuse_unknown(given, frozenset({"sourceVolume", "containerPath", "readOnly"}))
    return Mount(
        text(given, "sourceVolume"),
        text(given, "containerPath"),
        _boolean(given, "readOnly", False) if "readOnly" in given else None,
    )


def _port(given: Mapping[str, Any]) -> tuple[int, str]:
    refuse_unknown(given, frozenset({"containerPort", "hostPort", "protocol"}))
    port = _number(given, "containerPort")
    if _number(given, "hostPort", port) != port:
        raise ECSError(
            "ClientException", "With awsvpc, the hostPort must be the same as the containerPort."
        )
    return port, text(given, "protocol", "tcp")


def _volume(given: Mapping[str, Any]) -> Volume:
    refuse_unknown(
        given, frozenset({"name", "host", "configuredAtLaunch", "dockerVolumeConfiguration"})
    )
    if given.get("host"):
        raise not_implemented("host")
    if _boolean(given, "configuredAtLaunch", False):
        raise not_implemented("configuredAtLaunch")
    docker = given.get("dockerVolumeConfiguration") or {}
    if not isinstance(docker, dict):
        raise invalid("dockerVolumeConfiguration must be a structure.")
    options = {name: value for name, value in docker.items() if value not in ({}, None)}
    refuse_unknown(options, frozenset({"scope", "autoprovision", "driver"}))
    shared = text(options, "scope", "task") == "shared"
    if not shared and options.get("scope", "task") != "task":
        raise ECSError("ClientException", "The scope of a volume must be task or shared.")
    if text(options, "driver", "local") != "local":
        raise not_implemented("driver")
    if shared and not _boolean(options, "autoprovision", False):
        raise not_implemented("autoprovision")
    return Volume(text(given, "name"), shared)


def _describe_task_definition(call: _Call) -> object:
    call.authorise("*")
    _check_include(call, {"TAGS"})
    found = call.component.get_definition(*_definition(call, text(call.given, "taskDefinition")))
    return {"taskDefinition": _describe_definition(call, found), "tags": []}


def _deregister(call: _Call) -> object:
    call.authorise("*")
    family, revision = _definition(call, text(call.given, "taskDefinition"))
    if revision is None:
        raise ECSError("ClientException", "The taskDefinition must have a revision.")
    found = call.component.deregister(family, revision)
    return {"taskDefinition": _describe_definition(call, found)}


def _list_definitions(call: _Call) -> object:
    call.authorise("*")
    status = text(call.given, "status", Status.ACTIVE)
    if status not in (Status.ACTIVE, Status.INACTIVE):
        raise not_implemented("status")
    if text(call.given, "sort", "ASC") != "ASC":
        raise not_implemented("sort")
    after = _after(call)
    family, _, revision = after.rpartition(":")
    if after and not re.fullmatch(r"[0-9]{1,18}", revision):
        raise _invalid_token()
    page = call.component.list_definitions(
        family=text(call.given, "familyPrefix") if "familyPrefix" in call.given else None,
        status=Status(status),
        after=(family, int(revision or 0)),
        limit=_limit(call, _MAX_PAGE),
    )
    names = [f"{family}:{revision}" for family, revision in page.entries]
    return _page(call, "taskDefinitionArns", "task-definition", names, page.truncated, names[-1:])


def _definition(call: _Call, reference: str) -> tuple[str, int | None]:
    """The family and revision of `family`, `family:revision` or an ARN."""
    name = _short_name(call, "task-definition", reference)
    family, colon, revision = name.partition(":")
    if not colon:
        return family, None
    if not re.fullmatch(r"[0-9]{1,18}", revision):
        raise ECSError("ClientException", "Invalid revision number.")
    return family, int(revision)


# Services

# What only says what happens anyway. A list or structure must be empty.
_EMPTY_IN_SERVICE = frozenset(
    {
        "capacityProviderStrategy",
        "gatewayConnectors",
        "loadBalancers",
        "placementConstraints",
        "placementStrategy",
        "serviceRegistries",
        "tags",
        "volumeConfigurations",
        "vpcLatticeConfigurations",
    }
)


def _create_service(call: _Call) -> object:
    cluster, name = _cluster(call), text(call.given, "serviceName")
    _authorise_service(call, cluster, name)
    _check_service(call)
    if "deploymentConfiguration" not in call.given:
        raise not_implemented("A deploymentConfiguration with AWS's defaults")
    desired_count = _desired_count(call)
    if desired_count is None:
        raise invalid("desiredCount is required.")
    token = text(call.given, "clientToken") if "clientToken" in call.given else None
    if token is not None and not re.fullmatch(r"[!-~]{0,36}", token):
        raise invalid("A clientToken may have 36 ASCII characters, and no spaces.")
    created = call.component.create_service(
        cluster,
        name,
        _definition(call, text(call.given, "taskDefinition")),
        desired_count,
        token,
    )
    return {"service": _describe_service(call, created)}


def _update_service(call: _Call) -> object:
    cluster, name = _service(call, text(call.given, "service"))
    _authorise_service(call, cluster, name)
    _check_service(call)
    definition = None
    if "taskDefinition" in call.given:
        definition = _definition(call, text(call.given, "taskDefinition"))
    updated = call.component.update_service(
        cluster,
        name,
        definition=definition,
        desired_count=_desired_count(call),
        deploy=_boolean(call.given, "forceNewDeployment", False),
    )
    return {"service": _describe_service(call, updated)}


def _check_service(call: _Call) -> None:
    """Refuse settings that ask for what doesn't happen here."""
    given = call.given
    for name in _EMPTY_IN_SERVICE:
        if given.get(name):
            raise not_implemented(name)
    for name, only in (("launchType", "EC2"), ("schedulingStrategy", "REPLICA")):
        if text(given, name, only) != only:
            raise not_implemented(name)
    for name in ("enableECSManagedTags", "enableExecuteCommand"):
        if _boolean(given, name, False):
            raise not_implemented(name)
    configuration = given.get("deploymentConfiguration")
    if configuration is not None:
        if not isinstance(configuration, dict):
            raise invalid("deploymentConfiguration must be a structure.")
        refuse_unknown(configuration, frozenset(_ONE_AT_A_TIME))
        for name, only_number in _ONE_AT_A_TIME.items():
            if configuration.get(name) != only_number:
                raise not_implemented(name)


_ONE_AT_A_TIME = {"maximumPercent": 100, "minimumHealthyPercent": 0}


def _desired_count(call: _Call) -> int | None:
    if "desiredCount" not in call.given:
        return None
    count = _number(call.given, "desiredCount")
    if count < 0:
        raise invalid("desiredCount can't be negative.")
    if count > 1:
        raise not_implemented("desiredCount")
    return count


def _describe_services(call: _Call) -> object:
    _check_include(call, {"TAGS"})
    cluster = _cluster(call)
    found, missing = [], []
    for reference in _names(call, "services", True):
        _, name = _service(call, reference)
        _authorise_service(call, cluster, name)
        try:
            found.append(call.component.get_service(cluster, name))
        except ServiceNotFound:
            missing.append(f"{cluster}/{name}")
    return {
        "services": [_describe_service(call, service) for service in found],
        "failures": _missing(call, "service", missing),
    }


def _list_services(call: _Call) -> object:
    call.authorise("*")
    for name, only in (("launchType", "EC2"), ("schedulingStrategy", "REPLICA")):
        if text(call.given, name, only) != only:
            raise not_implemented(name)
    cluster = _cluster(call)
    page = call.component.list_services(cluster, after=_after(call), limit=_limit(call, 10))
    names = [f"{cluster}/{service.name}" for service in page.entries]
    last = [service.name for service in page.entries[-1:]]
    return _page(call, "serviceArns", "service", names, page.truncated, last)


def _delete_service(call: _Call) -> object:
    cluster, name = _service(call, text(call.given, "service"))
    _authorise_service(call, cluster, name)
    force = _boolean(call.given, "force", False)
    return {
        "service": _describe_service(
            call, call.component.delete_service(cluster, name, force=force)
        )
    }


def _authorise_service(call: _Call, cluster: str, name: str) -> None:
    call.authorise(call.component.arn("service", f"{cluster}/{name}"))


def _service(call: _Call, reference: str) -> tuple[str, str]:
    """The cluster and name of a service, from its name or ARN."""
    cluster = _cluster(call)
    name = _short_name(call, "service", reference)
    if "/" in name:
        in_arn, _, name = name.partition("/")
        if in_arn != cluster:
            raise ECSError("InvalidParameterException", "The service is in another cluster.")
    return cluster, name


# Parameters


def _cluster(call: _Call) -> str:
    return _short_name(call, "cluster", text(call.given, "cluster", _DEFAULT_CLUSTER))


def _short_name(call: _Call, kind: str, reference: str) -> str:
    """What an ARN ends with, or the name if it isn't an ARN."""
    if not reference.startswith("arn:"):
        return reference
    prefix = call.component.arn(kind, "")
    if not reference.startswith(prefix):
        raise ECSError("InvalidParameterException", f"The ARN must start with {prefix}")
    return reference.removeprefix(prefix)


def _names(call: _Call, name: str, required: bool) -> list[str]:
    found = _texts(call.given, name)
    if len(found) > _MAX_NAMES[name] or (required and not found):
        raise invalid(f"{name} must have 1 to {_MAX_NAMES[name]} entries.")
    return list(dict.fromkeys(found))


def _check_include(call: _Call, known: set[str]) -> None:
    """These ask for parts of an answer that are left out here, because they would be empty."""
    if not set(_texts(call.given, "include")) <= known:
        raise invalid(f"include may have {', '.join(sorted(known))}.")


def _structures(given: Mapping[str, Any], name: str) -> list[dict[str, Any]]:
    found = given.get(name) or []
    if not isinstance(found, list) or not all(isinstance(entry, dict) for entry in found):
        raise invalid(f"{name} must be a list of structures.")
    return [{key: value for key, value in entry.items() if value is not None} for entry in found]


def _texts(given: Mapping[str, Any], name: str) -> list[str]:
    found = given.get(name) or []
    if not isinstance(found, list):
        raise invalid(f"{name} must be a list of strings.")
    return [text({name: entry}, name) for entry in found]


def _text_pairs(given: Mapping[str, Any], name: str, value: str) -> list[tuple[str, str]]:
    found = []
    for entry in _structures(given, name):
        refuse_unknown(entry, frozenset({"name", value}))
        found.append((text(entry, "name", ""), text(entry, value)))
    return found


def _number(given: Mapping[str, Any], name: str, default: int | None = None) -> int:
    value = given.get(name, default)
    # A boolean is a number in Python, but not in JSON.
    if type(value) is not int or abs(value) >= 2**31:
        raise invalid(f"{name} must be a whole number.")
    return value


def _boolean(given: Mapping[str, Any], name: str, default: bool) -> bool:
    value = given.get(name, default)
    if not isinstance(value, bool):
        raise invalid(f"{name} must be true or false.")
    return value


def _limit(call: _Call, default: int) -> int:
    size = _number(call.given, "maxResults", default)
    if not 1 <= size <= _MAX_PAGE:
        raise invalid(f"maxResults must be from 1 to {_MAX_PAGE}.")
    return size


def _after(call: _Call) -> str:
    after = read_page_token(text(call.given, "nextToken")) if "nextToken" in call.given else ""
    if after is None:
        raise _invalid_token()
    return after


def _invalid_token() -> RequestError:
    return invalid("nextToken is not valid.")


# Responses


def _page(
    call: _Call, name: str, kind: str, entries: Sequence[str], truncated: bool, last: Sequence[str]
) -> object:
    answer: dict[str, object] = {name: [call.component.arn(kind, entry) for entry in entries]}
    if truncated:
        answer["nextToken"] = page_token(last[0])
    return answer


def _missing(call: _Call, kind: str, names: Sequence[str]) -> list[dict[str, str]]:
    return [{"arn": call.component.arn(kind, name), "reason": "MISSING"} for name in names]


def _describe_cluster(call: _Call, cluster: Cluster) -> dict[str, object]:
    active = cluster.status is Status.ACTIVE
    counts = _count(call.component.list_tasks(cluster.name) if active else [])
    return {
        "clusterArn": call.component.arn("cluster", cluster.name),
        "clusterName": cluster.name,
        "status": cluster.status,
        "registeredContainerInstancesCount": 0,
        "runningTasksCount": counts["running"],
        "pendingTasksCount": counts["pending"],
        "activeServicesCount": cluster.services,
        "statistics": [],
        "tags": [],
        "settings": [],
        "capacityProviders": [],
        "defaultCapacityProviderStrategy": [],
    }


def _describe_definition(call: _Call, definition: Definition) -> dict[str, object]:
    settings = definition.settings
    described: dict[str, object] = {
        "taskDefinitionArn": _definition_arn(call, definition.family, definition.revision),
        "family": definition.family,
        "revision": definition.revision,
        "status": definition.status,
        "networkMode": "awsvpc",
        "containerDefinitions": [_describe_container(each) for each in settings.containers],
        "volumes": [_describe_volume(volume) for volume in settings.volumes],
        "placementConstraints": [],
        "compatibilities": ["EC2"],
        "registeredAt": definition.registered_at.timestamp(),
    }
    if settings.compatibilities:
        described["requiresCompatibilities"] = list(settings.compatibilities)
    if settings.execution_role is not None:
        described["executionRoleArn"] = entity_arn(Kind.ROLE, settings.execution_role)
    if definition.deregistered_at is not None:
        described["deregisteredAt"] = definition.deregistered_at.timestamp()
    return described


def _describe_container(container: ContainerSettings) -> dict[str, object]:
    """What was sent, because the provider compares them."""
    optional: dict[str, object | None] = {
        "cpu": container.cpu,
        "entryPoint": container.entry_point,
        "command": container.command,
        "stopTimeout": container.stop_timeout,
        "user": container.user,
        "workingDirectory": container.working_directory,
    }
    return {
        "name": container.name,
        "image": container.image,
        "memory": container.memory,
        "essential": container.essential,
        "environment": [{"name": name, "value": value} for name, value in container.environment],
        "secrets": [{"name": name, "valueFrom": source} for name, source in container.secrets],
        "mountPoints": [
            {
                "sourceVolume": mount.volume,
                "containerPath": mount.path,
                **({} if mount.read_only is None else {"readOnly": mount.read_only}),
            }
            for mount in container.mounts
        ],
        "portMappings": [
            {"containerPort": port, "hostPort": port, "protocol": protocol}
            for port, protocol in container.ports
        ],
        "volumesFrom": [],
        **{name: value for name, value in optional.items() if value is not None},
    }


def _describe_volume(volume: Volume) -> dict[str, object]:
    if not volume.shared:
        return {"name": volume.name}
    return {
        "name": volume.name,
        "dockerVolumeConfiguration": {"scope": "shared", "autoprovision": True, "driver": "local"},
    }


def _describe_service(call: _Call, service: Service) -> dict[str, object]:
    definition = _definition_arn(call, service.family, service.revision)
    tasks = _count(call.component.list_tasks(service.cluster, service.name))
    counts = {
        "desiredCount": service.desired_count,
        "runningCount": tasks["running"],
        "pendingCount": tasks["pending"],
    }
    return {
        "serviceArn": call.component.arn("service", f"{service.cluster}/{service.name}"),
        "serviceName": service.name,
        "clusterArn": call.component.arn("cluster", service.cluster),
        "status": service.status,
        **counts,
        "launchType": "EC2",
        "taskDefinition": definition,
        "deploymentConfiguration": _ONE_AT_A_TIME,
        "deployments": [
            {
                "id": service.deployment,
                "status": "PRIMARY",
                "taskDefinition": definition,
                **counts,
                "createdAt": service.deployed_at.timestamp(),
                "updatedAt": service.deployed_at.timestamp(),
                "launchType": "EC2",
            }
        ],
        "events": [
            {"id": event.id, "createdAt": event.created_at.timestamp(), "message": event.message}
            for event in call.component.events(service)
        ],
        "createdAt": service.created_at.timestamp(),
        "loadBalancers": [],
        "serviceRegistries": [],
        "placementConstraints": [],
        "placementStrategy": [],
        "schedulingStrategy": "REPLICA",
        "enableECSManagedTags": False,
        "enableExecuteCommand": False,
        "propagateTags": "NONE",
    }


def _definition_arn(call: _Call, family: str, revision: int) -> str:
    return call.component.arn("task-definition", f"{family}:{revision}")


# Tasks


def _list_tasks(call: _Call) -> object:
    call.authorise("*")
    status = text(call.given, "desiredStatus", TaskStatus.RUNNING)
    if status not in (TaskStatus.RUNNING, TaskStatus.STOPPED):
        raise not_implemented("desiredStatus")
    service = None
    if "serviceName" in call.given:
        _, service = _service(call, text(call.given, "serviceName"))
    after, limit = _after(call), _limit(call, _MAX_PAGE)
    found = [
        task.id
        for task in call.component.list_tasks(_cluster(call), service)
        if task.id > after and task.should_run == (status == TaskStatus.RUNNING)
    ]
    ids = found[:limit]
    names = [f"{_cluster(call)}/{id}" for id in ids]
    return _page(call, "taskArns", "task", names, len(found) > limit, ids[-1:])


def _describe_tasks(call: _Call) -> object:
    _check_include(call, {"TAGS"})
    cluster = _cluster(call)
    ids = [_task(call, reference) for reference in _names(call, "tasks", True)]
    for id in ids:
        call.authorise(call.component.arn("task", f"{cluster}/{id}"))
    found = {task.id: task for task in call.component.list_tasks(cluster) if task.id in ids}
    missing = [f"{cluster}/{id}" for id in ids if id not in found]
    return {
        "tasks": [_describe_task(call, task) for task in found.values()],
        "failures": _missing(call, "task", missing),
    }


def _stop_task(call: _Call) -> object:
    cluster, id = _cluster(call), _task(call, text(call.given, "task"))
    call.authorise(call.component.arn("task", f"{cluster}/{id}"))
    reason = text(call.given, "reason", "Task stopped by user")
    return {"task": _describe_task(call, call.component.stop_task(cluster, id, reason))}


def _task(call: _Call, reference: str) -> str:
    """The ID of a task, from its ID or ARN."""
    name = _short_name(call, "task", reference)
    cluster, slash, id = name.rpartition("/")
    if slash and cluster != _cluster(call):
        raise ECSError("InvalidParameterException", "The task is in another cluster.")
    return id


def _describe_task(call: _Call, task: Task) -> dict[str, object]:
    arn = call.component.arn("task", f"{task.cluster}/{task.id}")
    containers = []
    for container in task.containers:
        optional = {
            "imageDigest": container.digest,
            "exitCode": container.exit_code,
            "reason": container.reason,
        }
        containers.append(
            {
                "name": container.name,
                "image": container.image,
                "taskArn": arn,
                "lastStatus": container.status,
                **{name: value for name, value in optional.items() if value is not None},
            }
        )
    times = {
        "startedAt": task.started_at,
        "stoppingAt": task.stopping_at,
        "stoppedAt": task.stopped_at,
    }
    reasons = {"stopCode": task.stop_code, "stoppedReason": task.stopped_reason}
    return {
        "taskArn": arn,
        "clusterArn": call.component.arn("cluster", task.cluster),
        "taskDefinitionArn": _definition_arn(call, task.family, task.revision),
        "group": f"service:{task.service}",
        "startedBy": task.deployment,
        "launchType": "EC2",
        "desiredStatus": TaskStatus.RUNNING if task.should_run else TaskStatus.STOPPED,
        "lastStatus": task.status,
        "containers": containers,
        "createdAt": task.created_at.timestamp(),
        **{name: time.timestamp() for name, time in times.items() if time},
        **{name: reason for name, reason in reasons.items() if reason},
        "attachments": [],
        "tags": [],
    }


def _count(tasks: Sequence[Task]) -> dict[str, int]:
    statuses = [task.status for task in tasks if task.status is not TaskStatus.STOPPED]
    running = sum(status is not TaskStatus.PENDING for status in statuses)
    return {"running": running, "pending": len(statuses) - running}


def describe_error(error: Exception) -> RequestError:
    """What ECS says about an error."""
    if isinstance(error, ECSError):
        return error
    if isinstance(error, RequestError):
        code = service_code(error)
        return ECSError(
            "InvalidParameterException" if code == "ValidationException" else code, error.message
        )
    if isinstance(error, ServicesError):
        return ECSError(_SERVICES_ERRORS[type(error)], str(error))
    return ECSError("ServerException", "The request failed because of an internal error.")


def _operation(handle: Callable[[_Call], object], *known: str) -> TargetOperation[Services]:
    return TargetOperation(handle, frozenset(known))


_PAGES = ("maxResults", "nextToken")
_SERVICE_SETTINGS = (
    "cluster",
    "deploymentConfiguration",
    "desiredCount",
    "enableECSManagedTags",
    "enableExecuteCommand",
    "taskDefinition",
    *_EMPTY_IN_SERVICE,
)
SERVICE = TargetService(
    "ecs",
    "AmazonEC2ContainerServiceV20141113.",
    _MAX_BODY,
    ECSError,
    {
        "CreateCluster": _operation(_create_cluster, "clusterName"),
        "CreateService": _operation(
            _create_service,
            "clientToken",
            "launchType",
            "schedulingStrategy",
            "serviceName",
            *_SERVICE_SETTINGS,
        ),
        "DeleteCluster": _operation(_delete_cluster, "cluster"),
        "DeleteService": _operation(_delete_service, "cluster", "force", "service"),
        "DeregisterTaskDefinition": _operation(_deregister, "taskDefinition"),
        "DescribeClusters": _operation(_describe_clusters, "clusters", "include"),
        "DescribeServices": _operation(_describe_services, "cluster", "include", "services"),
        "DescribeTaskDefinition": _operation(
            _describe_task_definition, "include", "taskDefinition"
        ),
        "DescribeTasks": _operation(_describe_tasks, "cluster", "include", "tasks"),
        "ListClusters": _operation(_list_clusters, *_PAGES),
        "ListServices": _operation(
            _list_services, "cluster", "launchType", "schedulingStrategy", *_PAGES
        ),
        "ListTaskDefinitions": _operation(
            _list_definitions, "familyPrefix", "sort", "status", *_PAGES
        ),
        "ListTasks": _operation(_list_tasks, "cluster", "desiredStatus", "serviceName", *_PAGES),
        "RegisterTaskDefinition": _operation(
            _register,
            "containerDefinitions",
            "executionRoleArn",
            "family",
            "inferenceAccelerators",
            "networkMode",
            "placementConstraints",
            "requiresCompatibilities",
            "tags",
            "volumes",
        ),
        "StopTask": _operation(_stop_task, "cluster", "reason", "task"),
        "UpdateService": _operation(
            _update_service, "forceNewDeployment", "service", *_SERVICE_SETTINGS
        ),
    },
)
