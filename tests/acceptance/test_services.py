"""Clusters, task definitions and services as the API shows them. None of these runs a container.

SPEC.md, milestone 13. Reference:
- https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_Operations.html
- https://docs.aws.amazon.com/AmazonECS/latest/APIReference/CommonErrors.html
- https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerDefinition.html
- https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_definition_parameters.html
- https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerservice.html

Where AWS doesn't say which error something gets, "Decisions made" in SPEC.md does.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_ecs import ECSClient

if TYPE_CHECKING:
    from conftest import Installation, Server, User

ARN = "arn:aws:ecs:home-1:000000000000"
CONTAINER = {"name": "web", "image": "docker.io/library/busybox:1", "memory": 64}
# One task that is stopped before the next one starts, which is all that this server can do.
ONE_AT_A_TIME = {"minimumHealthyPercent": 0, "maximumPercent": 100}

Request = Callable[[ECSClient, str], object]


def new_name() -> str:
    return f"test-{uuid.uuid4().hex}"


def assert_error(error: ClientError, code: str, status: int = 400) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def assert_recent(moment: datetime) -> None:
    assert abs(datetime.now(UTC) - moment) < timedelta(minutes=1)


def register(ecs: ECSClient, family: str, *containers: Any, **settings: Any) -> dict[str, Any]:
    given: Any = {
        "family": family,
        "networkMode": "awsvpc",
        "containerDefinitions": containers or [CONTAINER],
        **settings,
    }
    found: Any = ecs.register_task_definition(**given)["taskDefinition"]
    return dict(found)


def create_service(ecs: ECSClient, cluster: str, **settings: Any) -> dict[str, Any]:
    """One that runs nothing, unless `settings` say otherwise."""
    given: Any = {
        "cluster": cluster,
        "serviceName": new_name(),
        "desiredCount": 0,
        "launchType": "EC2",
        "deploymentConfiguration": ONE_AT_A_TIME,
        **settings,
    }
    if "taskDefinition" not in given:
        given["taskDefinition"] = register(ecs, new_name())["taskDefinitionArn"]
    found: Any = ecs.create_service(**given)["service"]
    return dict(found)


def describe(ecs: ECSClient, cluster: str, service: str) -> dict[str, Any]:
    found: Any = ecs.describe_services(cluster=cluster, services=[service])["services"]
    [described] = found
    return dict(described)


@pytest.fixture
def cluster(ecs: ECSClient) -> str:
    """The name of a new, empty cluster."""
    name = new_name()
    ecs.create_cluster(clusterName=name)
    return name


# Clusters


def test_create_and_delete_cluster(ecs: ECSClient) -> None:
    name = new_name()
    created = ecs.create_cluster(clusterName=name)["cluster"]
    assert created["clusterArn"] == f"{ARN}:cluster/{name}"
    assert (created["clusterName"], created["status"]) == (name, "ACTIVE")
    for reference in (name, created["clusterArn"]):
        answer = ecs.describe_clusters(clusters=[reference])
        assert answer["clusters"] == [created]
        assert answer["failures"] == []
    # AWS returns the one that exists.
    assert ecs.create_cluster(clusterName=name)["cluster"] == created

    assert ecs.delete_cluster(cluster=name)["cluster"]["status"] == "INACTIVE"
    [gone] = ecs.describe_clusters(clusters=[name])["clusters"]
    assert gone["status"] == "INACTIVE"
    assert created["clusterArn"] not in ecs.list_clusters()["clusterArns"]
    # The name can be used again.
    assert ecs.create_cluster(clusterName=name)["cluster"]["status"] == "ACTIVE"


def test_missing_cluster_is_a_failure_and_not_an_error(ecs: ECSClient, cluster: str) -> None:
    missing = new_name()
    answer = ecs.describe_clusters(clusters=[cluster, missing])
    assert [found["clusterName"] for found in answer["clusters"]] == [cluster]
    assert answer["failures"] == [{"arn": f"{ARN}:cluster/{missing}", "reason": "MISSING"}]


def test_cluster_is_called_default_if_none_is_named(installation: Installation) -> None:
    with installation.run() as server:
        ecs = server.ecs()
        assert ecs.create_cluster()["cluster"]["clusterName"] == "default"
        assert [found["clusterName"] for found in ecs.describe_clusters()["clusters"]] == [
            "default"
        ]
        register(ecs, "web")
        settings: Any = {"desiredCount": 0, "deploymentConfiguration": ONE_AT_A_TIME}
        ecs.create_service(serviceName="web", taskDefinition="web", **settings)
        assert ecs.list_services()["serviceArns"] == [f"{ARN}:service/default/web"]


def test_cluster_with_a_service_is_not_deleted(ecs: ECSClient, cluster: str) -> None:
    service = create_service(ecs, cluster)["serviceName"]
    with pytest.raises(ClientError) as caught:
        ecs.delete_cluster(cluster=cluster)
    assert_error(caught.value, "ClusterContainsServicesException")
    ecs.delete_service(cluster=cluster, service=service)
    ecs.delete_cluster(cluster=cluster)


def test_clusters_in_pages(installation: Installation) -> None:
    with installation.run() as server:
        ecs = server.ecs()
        names = [f"cluster-{number}" for number in range(5)]
        for name in names:
            ecs.create_cluster(clusterName=name)
        pages = [
            page["clusterArns"]
            for page in ecs.get_paginator("list_clusters").paginate(
                PaginationConfig={"PageSize": 2}
            )
        ]
        assert [len(page) for page in pages] == [2, 2, 1]
        assert sorted(arn for page in pages for arn in page) == [
            f"{ARN}:cluster/{name}" for name in names
        ]


# Task definitions


def test_register_task_definition(ecs: ECSClient) -> None:
    family = new_name()
    containers: list[dict[str, Any]] = [
        {
            "name": "web",
            "image": "127.0.0.1:9000/web:latest",
            "essential": True,
            "memory": 256,
            "cpu": 128,
            "entryPoint": ["/bin/sh", "-c"],
            "command": ["run"],
            "environment": [{"name": "B", "value": "2"}, {"name": "A", "value": ""}],
            "secrets": [{"name": "KEY", "valueFrom": "/web/key"}],
            "mountPoints": [{"sourceVolume": "data", "containerPath": "/data", "readOnly": True}],
            "stopTimeout": 5,
            "user": "1000:1000",
            "workingDirectory": "/data",
            "portMappings": [{"containerPort": 8000, "hostPort": 8000, "protocol": "tcp"}],
        },
        {"name": "side", "image": "side", "essential": False, "memory": 64},
    ]
    volume = {"scope": "shared", "autoprovision": True, "driver": "local"}
    settings: dict[str, Any] = {
        "volumes": [{"name": "data", "dockerVolumeConfiguration": volume}, {"name": "scratch"}],
        "executionRoleArn": "arn:aws:iam::000000000000:role/execution",
        "requiresCompatibilities": ["EC2"],
    }
    registered = register(ecs, family, *containers, **settings)

    assert registered["taskDefinitionArn"] == f"{ARN}:task-definition/{family}:1"
    assert (registered["family"], registered["revision"]) == (family, 1)
    assert (registered["status"], registered["networkMode"]) == ("ACTIVE", "awsvpc")
    assert_recent(registered["registeredAt"])
    for name, value in settings.items():
        assert registered[name] == value
    # What was sent comes back, because the provider compares them.
    for sent, got in zip(containers, registered["containerDefinitions"], strict=True):
        assert {name: got[name] for name in sent} == sent

    # The provider would see a setting that nobody sent as a change.
    [mount] = registered["containerDefinitions"][0]["mountPoints"]
    del mount["readOnly"]
    again = register(ecs, family, containers[0] | {"mountPoints": [mount]}, **settings)
    assert again["containerDefinitions"][0]["mountPoints"] == [mount]
    mount["readOnly"] = True

    for reference in (f"{family}:1", registered["taskDefinitionArn"]):
        got = ecs.describe_task_definition(taskDefinition=reference)["taskDefinition"]
        assert got == registered


def test_revisions(ecs: ECSClient) -> None:
    family = new_name()
    first, second = (register(ecs, family)["taskDefinitionArn"] for _ in range(2))
    assert second == f"{ARN}:task-definition/{family}:2"

    def listed(**options: Any) -> list[str]:
        return ecs.list_task_definitions(familyPrefix=family, **options)["taskDefinitionArns"]

    def latest() -> int:
        return ecs.describe_task_definition(taskDefinition=family)["taskDefinition"]["revision"]

    assert listed() == [first, second]
    assert latest() == 2
    gone = ecs.deregister_task_definition(taskDefinition=second)["taskDefinition"]
    assert gone["status"] == "INACTIVE"
    # AWS: they "remain discoverable in your account".
    found = ecs.describe_task_definition(taskDefinition=second)["taskDefinition"]
    assert found["status"] == "INACTIVE"
    assert latest() == 1
    assert (listed(), listed(status="INACTIVE")) == ([first], [second])
    # A number is never used again.
    assert register(ecs, family)["revision"] == 3


@pytest.mark.parametrize(
    "change",
    [
        {"name": "not allowed"},
        {"name": ""},
        {"memory": 0},
        {"memory": None},
        {"image": ""},
        {"environment": [{"value": "no name"}]},
        {"secrets": [{"name": "KEY", "valueFrom": ""}]},
        {"mountPoints": [{"sourceVolume": "missing", "containerPath": "/data"}]},
        {"essential": False},
        {"stopTimeout": -1},
    ],
    ids=lambda change: "-".join(f"{name}-{value}" for name, value in change.items())[:40],
)
def test_invalid_container(ecs: ECSClient, change: dict[str, Any]) -> None:
    container = {name: value for name, value in (CONTAINER | change).items() if value is not None}
    with pytest.raises(ClientError) as caught:
        register(ecs, new_name(), container)
    assert_error(caught.value, "ClientException")


def test_containers_need_different_names(ecs: ECSClient) -> None:
    with pytest.raises(ClientError) as caught:
        register(ecs, new_name(), CONTAINER, CONTAINER)
    assert_error(caught.value, "ClientException")


@pytest.mark.parametrize(
    "setting",
    [
        {"networkMode": "host"},
        {"networkMode": "bridge"},
        {"taskRoleArn": "arn:aws:iam::000000000000:role/task"},
        {"requiresCompatibilities": ["FARGATE"]},
        {"pidMode": "host"},
        {"volumes": [{"name": "data", "host": {"sourcePath": "/"}}]},
        {"tags": [{"key": "a", "value": "b"}]},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_unsupported_setting(ecs: ECSClient, setting: dict[str, Any]) -> None:
    family = new_name()
    with pytest.raises(ClientError) as caught:
        register(ecs, family, **setting)
    assert_error(caught.value, "NotImplemented", 501)
    assert ecs.list_task_definitions(familyPrefix=family)["taskDefinitionArns"] == []


@pytest.mark.parametrize(
    "setting",
    [
        {"privileged": True},
        {"linuxParameters": {"capabilities": {"add": ["NET_ADMIN"]}}},
        {"dockerSecurityOptions": ["label:disable"]},
        {"logConfiguration": {"logDriver": "awslogs"}},
        {"memoryReservation": 32},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_unsupported_setting_of_a_container(ecs: ECSClient, setting: dict[str, Any]) -> None:
    with pytest.raises(ClientError) as caught:
        register(ecs, new_name(), CONTAINER | setting)
    assert_error(caught.value, "NotImplemented", 501)


# Services


def test_create_service(ecs: ECSClient, cluster: str) -> None:
    definition = register(ecs, new_name())["taskDefinitionArn"]
    name = new_name()
    created = create_service(
        ecs,
        cluster,
        serviceName=name,
        taskDefinition=definition,
        schedulingStrategy="REPLICA",
        enableECSManagedTags=False,
        enableExecuteCommand=False,
        clientToken=uuid.uuid4().hex,
    )

    assert created["serviceArn"] == f"{ARN}:service/{cluster}/{name}"
    assert created["clusterArn"] == f"{ARN}:cluster/{cluster}"
    assert (created["serviceName"], created["status"]) == (name, "ACTIVE")
    assert created["taskDefinition"] == definition
    counts = [created[f"{count}Count"] for count in ("desired", "running", "pending")]
    assert counts == [0, 0, 0]
    assert (created["launchType"], created["schedulingStrategy"]) == ("EC2", "REPLICA")
    configuration = created["deploymentConfiguration"]
    assert {key: configuration[key] for key in ONE_AT_A_TIME} == ONE_AT_A_TIME
    assert_recent(created["createdAt"])
    for reference in (name, created["serviceArn"]):
        assert describe(ecs, cluster, reference) == created
    assert ecs.list_services(cluster=cluster)["serviceArns"] == [created["serviceArn"]]
    [found] = ecs.describe_clusters(clusters=[cluster])["clusters"]
    assert found["activeServicesCount"] == 1


def test_create_service_again(ecs: ECSClient, cluster: str) -> None:
    """With the same token it is the same request. Without one, the name is taken."""
    token = uuid.uuid4().hex
    definition = register(ecs, new_name())["taskDefinitionArn"]
    given = {"serviceName": new_name(), "taskDefinition": definition}
    created = create_service(ecs, cluster, clientToken=token, **given)
    assert create_service(ecs, cluster, clientToken=token, **given) == created
    with pytest.raises(ClientError) as caught:
        create_service(ecs, cluster, **given)
    assert_error(caught.value, "InvalidParameterException")


def test_desired_count_is_required(ecs: ECSClient, cluster: str) -> None:
    """AWS: "This is required if schedulingStrategy is REPLICA or isn't specified"."""
    settings: Any = {"deploymentConfiguration": ONE_AT_A_TIME}
    definition = register(ecs, new_name())["taskDefinitionArn"]
    with pytest.raises(ClientError) as caught:
        ecs.create_service(
            cluster=cluster, serviceName=new_name(), taskDefinition=definition, **settings
        )
    assert_error(caught.value, "InvalidParameterException")
    assert ecs.list_services(cluster=cluster)["serviceArns"] == []


@pytest.mark.parametrize("token", ["a" * 37, "with space", "é"], ids=["long", "space", "accent"])
def test_invalid_client_token(ecs: ECSClient, cluster: str, token: str) -> None:
    """AWS: "Up to 36 ASCII characters in the range of 33-126 (inclusive) are allowed"."""
    with pytest.raises(ClientError) as caught:
        create_service(ecs, cluster, clientToken=token)
    assert_error(caught.value, "InvalidParameterException")
    assert ecs.list_services(cluster=cluster)["serviceArns"] == []


def test_update_service(ecs: ECSClient, cluster: str) -> None:
    family = new_name()
    first, second = (register(ecs, family)["taskDefinitionArn"] for _ in range(2))
    name = create_service(ecs, cluster, taskDefinition=first)["serviceName"]
    # A family stands for its newest revision.
    updated = ecs.update_service(cluster=cluster, service=name, taskDefinition=family)["service"]
    assert updated["taskDefinition"] == second
    ecs.update_service(cluster=cluster, service=name, taskDefinition=f"{family}:1")
    assert describe(ecs, cluster, name)["taskDefinition"] == first


def test_delete_service(ecs: ECSClient, cluster: str) -> None:
    name = create_service(ecs, cluster)["serviceName"]
    ecs.delete_service(cluster=cluster, service=name)

    assert ecs.list_services(cluster=cluster)["serviceArns"] == []
    # The provider waits until it sees this.
    assert describe(ecs, cluster, name)["status"] == "INACTIVE"
    with pytest.raises(ClientError) as caught:
        ecs.update_service(cluster=cluster, service=name, desiredCount=0)
    assert_error(caught.value, "ServiceNotActiveException")
    # DeleteService has no such error.
    with pytest.raises(ClientError) as caught:
        ecs.delete_service(cluster=cluster, service=name)
    assert_error(caught.value, "ServiceNotFoundException")
    assert create_service(ecs, cluster, serviceName=name)["status"] == "ACTIVE"


def test_services_in_pages(ecs: ECSClient, cluster: str) -> None:
    definition = register(ecs, new_name())["taskDefinitionArn"]
    created = {
        create_service(ecs, cluster, taskDefinition=definition)["serviceArn"] for _ in range(11)
    }
    # AWS: "ListServices returns up to 10 results" by default.
    first = ecs.list_services(cluster=cluster)
    rest = ecs.list_services(cluster=cluster, nextToken=first["nextToken"])
    assert (len(first["serviceArns"]), len(rest["serviceArns"])) == (10, 1)
    assert {*first["serviceArns"], *rest["serviceArns"]} == created
    assert "nextToken" not in rest


@pytest.mark.parametrize(
    "setting",
    [
        {"desiredCount": 2},
        {"deploymentConfiguration": {"minimumHealthyPercent": 100, "maximumPercent": 200}},
        {"launchType": "FARGATE"},
        {"schedulingStrategy": "DAEMON"},
        {"enableExecuteCommand": True},
        {"networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-1"]}}},
        {"loadBalancers": [{"containerName": "web", "containerPort": 80}]},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_unsupported_setting_of_a_service(
    ecs: ECSClient, cluster: str, setting: dict[str, Any]
) -> None:
    with pytest.raises(ClientError) as caught:
        create_service(ecs, cluster, **setting)
    assert_error(caught.value, "NotImplemented", 501)
    assert ecs.list_services(cluster=cluster)["serviceArns"] == []


def test_deregistered_task_definition_is_not_used(ecs: ECSClient, cluster: str) -> None:
    """AWS: "You can't use an INACTIVE task definition to run new tasks or create new services"."""
    definition = register(ecs, new_name())["taskDefinitionArn"]
    name = create_service(ecs, cluster, taskDefinition=definition)["serviceName"]
    ecs.deregister_task_definition(taskDefinition=definition)
    with pytest.raises(ClientError) as caught:
        create_service(ecs, cluster, taskDefinition=definition)
    assert_error(caught.value, "ClientException")
    # "Existing services ... can still scale up or down".
    ecs.update_service(cluster=cluster, service=name, desiredCount=0)


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        (lambda ecs, name: ecs.describe_task_definition(taskDefinition=name), "ClientException"),
        (lambda ecs, name: ecs.delete_cluster(cluster=name), "ClusterNotFoundException"),
        (lambda ecs, name: ecs.list_services(cluster=name), "ClusterNotFoundException"),
        (lambda ecs, name: ecs.list_tasks(cluster=name), "ClusterNotFoundException"),
        (
            lambda ecs, name: ecs.describe_services(cluster=name, services=["a"]),
            "ClusterNotFoundException",
        ),
        (lambda ecs, name: create_service(ecs, name), "ClusterNotFoundException"),
    ],
    ids=["definition", "delete cluster", "services", "tasks", "describe", "create"],
)
def test_what_does_not_exist(ecs: ECSClient, request_: Request, code: str) -> None:
    with pytest.raises(ClientError) as caught:
        request_(ecs, new_name())
    assert_error(caught.value, code)


def test_missing_service(ecs: ECSClient, cluster: str) -> None:
    missing = new_name()
    answer = ecs.describe_services(cluster=cluster, services=[missing])
    assert answer["services"] == []
    arn = f"{ARN}:service/{cluster}/{missing}"
    assert answer["failures"] == [{"arn": arn, "reason": "MISSING"}]
    for request in (
        lambda: ecs.update_service(cluster=cluster, service=missing, desiredCount=0),
        lambda: ecs.delete_service(cluster=cluster, service=missing),
        lambda: ecs.list_tasks(cluster=cluster, serviceName=missing),
    ):
        with pytest.raises(ClientError) as caught:
            request()
        assert_error(caught.value, "ServiceNotFoundException")


# Permissions


@pytest.mark.parametrize(
    ("action", "resource", "request_"),
    [
        ("CreateCluster", "cluster/{}", lambda ecs, name: ecs.create_cluster(clusterName=name)),
        (
            "DescribeClusters",
            "cluster/{}",
            lambda ecs, name: ecs.describe_clusters(clusters=[name]),
        ),
        ("ListClusters", "*", lambda ecs, name: ecs.list_clusters()),
        ("RegisterTaskDefinition", "task-definition/{}:*", lambda ecs, name: register(ecs, name)),
        ("ListTaskDefinitions", "*", lambda ecs, name: ecs.list_task_definitions()),
        ("ListServices", "*", lambda ecs, name: ecs.list_services(cluster=name)),
        ("ListTasks", "*", lambda ecs, name: ecs.list_tasks(cluster=name)),
        (
            "DescribeServices",
            "service/{}/web",
            lambda ecs, name: ecs.describe_services(cluster=name, services=["web"]),
        ),
        ("DeleteCluster", "cluster/{}", lambda ecs, name: ecs.delete_cluster(cluster=name)),
    ],
    ids=lambda value: value if isinstance(value, str) and "/" not in value else "",
)
def test_operation_needs_its_permission(
    user: User, cluster: str, action: str, resource: str, request_: Request
) -> None:
    with pytest.raises(ClientError) as caught:
        request_(user.ecs(), cluster)
    assert_error(caught.value, "AccessDeniedException")
    arn = "*" if resource == "*" else f"{ARN}:{resource.format(cluster)}"
    user.set_policy({"Effect": "Allow", "Action": f"ecs:{action}", "Resource": arn})
    request_(user.ecs(), cluster)


def test_passing_an_execution_role_needs_permission(server: Server, user: User) -> None:
    """Otherwise a user could read secrets with the permissions of any role."""
    role = f"arn:aws:iam::000000000000:role/{new_name()}"
    allow: dict[str, object] = {"Effect": "Allow", "Resource": "*"}
    user.set_policy(allow | {"Action": "ecs:*"})
    register(user.ecs(), new_name())
    with pytest.raises(ClientError) as caught:
        register(user.ecs(), new_name(), executionRoleArn=role)
    assert_error(caught.value, "AccessDeniedException")
    user.set_policy(allow | {"Action": ["ecs:*", "iam:PassRole"]})
    register(user.ecs(), new_name(), executionRoleArn=role)
