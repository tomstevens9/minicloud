"""PostgreSQL instances, managed through part of the RDS API.

SPEC.md, milestone 10. test_database_use.py has what happens inside an instance, and
test_database_durability.py what survives a crash.

Reference:
- https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_CreateDBInstance.html
- https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_ModifyDBInstance.html
- https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DeleteDBInstance.html
- https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/CommonErrors.html
"""

from __future__ import annotations

import functools
import re
import socket
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from conftest import Database, Installation, Server

pytestmark = pytest.mark.timeout(180)

VALID: dict[str, Any] = {
    "DBInstanceClass": "db.t4g.micro",
    "Engine": "postgres",
    "AllocatedStorage": 20,
    "MasterUsername": "master",
    "MasterUserPassword": "correct horse battery",
}


def new_name() -> str:
    return f"db-{uuid.uuid4().hex}"


def assert_error(call: Callable[[], object], code: str, status: int = 400) -> str:
    with pytest.raises(ClientError) as caught:
        call()
    error = caught.value.response
    assert (error["Error"]["Code"], error["ResponseMetadata"]["HTTPStatusCode"]) == (code, status)
    return error["Error"]["Message"]


def names(server: Server) -> list[str]:
    pages = server.rds().get_paginator("describe_db_instances").paginate()
    return [found["DBInstanceIdentifier"] for page in pages for found in page["DBInstances"]]


def database_arn(name: str) -> str:
    return f"arn:aws:rds:home-1:000000000000:db:{name}"


# Creating and describing


def test_create_with_the_usual_waiter(database_server: Server) -> None:
    rds = database_server.rds()
    name = new_name()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    created = rds.create_db_instance(
        DBInstanceIdentifier=name.upper(), DBName="recipes", Port=port, **VALID
    )["DBInstance"]

    assert created["DBInstanceIdentifier"] == name, "names are stored in lower case"
    assert created["DBInstanceStatus"] == "creating"
    rds.get_waiter("db_instance_available").wait(DBInstanceIdentifier=name)
    [described] = rds.describe_db_instances(DBInstanceIdentifier=name)["DBInstances"]
    assert described["Endpoint"]["Address"] == "127.0.0.1"
    assert described["Endpoint"]["Port"] == port
    address = f"host=127.0.0.1 port={port} user=master dbname=recipes"
    with psycopg.connect(address, password=VALID["MasterUserPassword"]) as connection:
        assert connection.execute("SELECT current_user, current_database()").fetchone() == (
            "master",
            "recipes",
        )
    rds.delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True)


def test_description(database: Database) -> None:
    found = database.describe()

    assert found["DBInstanceIdentifier"] == database.name
    assert found["DBInstanceArn"] == database_arn(database.name)
    assert found["DBInstanceClass"] == "db.t4g.micro"
    assert found["Engine"] == "postgres"
    assert re.fullmatch(r"18\.\d+", found["EngineVersion"])
    assert found["AllocatedStorage"] == 20
    assert found["MasterUsername"] == "master"
    assert "DBName" not in found
    assert found["StorageType"] == "gp3"
    assert found["BackupRetentionPeriod"] == 0
    assert re.fullmatch(r"db-[A-Z0-9]+", found["DbiResourceId"])
    for setting in ("PubliclyAccessible", "StorageEncrypted", "DeletionProtection", "MultiAZ"):
        assert found[setting] is False
    assert found["CopyTagsToSnapshot"] is False
    assert found["AutoMinorVersionUpgrade"] is True
    assert datetime.now(UTC) - found["InstanceCreateTime"] < timedelta(minutes=10)
    assert found["PendingModifiedValues"] == {}


def test_find_by_resource_id_and_arn(database: Database) -> None:
    rds = database.server.rds()
    resource_id = database.describe()["DbiResourceId"]

    def find(*ids: str) -> list[str]:
        filters: Any = [{"Name": "dbi-resource-id", "Values": list(ids)}]
        found = rds.describe_db_instances(Filters=filters)["DBInstances"]
        return [entry["DBInstanceIdentifier"] for entry in found]

    assert find(resource_id) == [database.name]
    assert find("db-UNKNOWN", resource_id) == [database.name]
    assert find("db-UNKNOWN") == []
    [found] = rds.describe_db_instances(DBInstanceIdentifier=database_arn(database.name))[
        "DBInstances"
    ]
    assert found["DbiResourceId"] == resource_id


def test_default_port_is_the_first_free_one(database_server: Server) -> None:
    first = database_server.rds().create_db_instance(DBInstanceIdentifier=new_name(), **VALID)
    second = database_server.rds().create_db_instance(DBInstanceIdentifier=new_name(), **VALID)

    ports = []
    for created in (first, second):
        name = created["DBInstance"]["DBInstanceIdentifier"]
        [found] = database_server.rds().describe_db_instances(DBInstanceIdentifier=name)[
            "DBInstances"
        ]
        ports.append(found["Endpoint"]["Port"])
        database_server.rds().delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True)

    assert 5432 <= ports[0] < ports[1]


def test_name_or_port_in_use(database: Database) -> None:
    rds = database.server.rds()

    assert_error(
        lambda: rds.create_db_instance(DBInstanceIdentifier=database.name.upper(), **VALID),
        "DBInstanceAlreadyExists",
    )
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        for port in (database.port, taken.getsockname()[1]):
            name = new_name()
            settings = {"DBInstanceIdentifier": name, "Port": port, **VALID}
            create = functools.partial(rds.create_db_instance, **settings)
            assert_error(create, "InvalidParameterValue")
            assert name not in names(database.server)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"DBInstanceIdentifier": "1st"}, "InvalidParameterValue"),
        ({"DBInstanceIdentifier": "a--b"}, "InvalidParameterValue"),
        ({"DBInstanceIdentifier": "ends-"}, "InvalidParameterValue"),
        ({"DBInstanceIdentifier": "a" * 64}, "InvalidParameterValue"),
        ({"DBInstanceClass": "db.m5.large"}, "InvalidParameterValue"),
        ({"Engine": "mysql"}, "InvalidParameterValue"),
        ({"EngineVersion": "17"}, "InvalidParameterCombination"),
        ({"EngineVersion": "18.999"}, "InvalidParameterCombination"),
        ({"AllocatedStorage": 19}, "InvalidParameterValue"),
        ({"AllocatedStorage": 400}, "InvalidParameterValue"),
        ({"MasterUsername": "1master"}, "InvalidParameterValue"),
        ({"MasterUsername": "a" * 17}, "InvalidParameterValue"),
        ({"MasterUsername": "rdsadmin"}, "InvalidParameterValue"),
        ({"MasterUsername": "pg_master"}, "InvalidParameterValue"),
        ({"MasterUsername": "user"}, "InvalidParameterValue"),
        ({"MasterUserPassword": "7 chars"}, "InvalidParameterValue"),
        ({"MasterUserPassword": "a" * 129}, "InvalidParameterValue"),
        ({"MasterUserPassword": "with/slash"}, "InvalidParameterValue"),
        ({"MasterUserPassword": "with@sign"}, "InvalidParameterValue"),
        ({"MasterUserPassword": 'with"quote'}, "InvalidParameterValue"),
        ({"MasterUserPassword": "with \u00e9"}, "InvalidParameterValue"),
        ({"DBName": "with-hyphen"}, "InvalidParameterValue"),
        ({"DBName": "a" * 64}, "InvalidParameterValue"),
        ({"DBName": "rdsadmin"}, "InvalidParameterValue"),
        ({"Port": 1149}, "InvalidParameterValue"),
        ({"Port": 65536}, "InvalidParameterValue"),
    ],
    ids=str,
)
def test_invalid_settings(database_server: Server, change: dict[str, Any], code: str) -> None:
    before = names(database_server)
    settings = {"DBInstanceIdentifier": new_name(), **VALID, **change}

    message = assert_error(lambda: database_server.rds().create_db_instance(**settings), code)

    assert settings["MasterUserPassword"] not in message
    assert names(database_server) == before


@pytest.mark.parametrize(
    "missing",
    ["DBInstanceClass", "Engine", "AllocatedStorage", "MasterUsername", "MasterUserPassword"],
)
def test_missing_settings(database_server: Server, missing: str) -> None:
    settings = {name: value for name, value in VALID.items() if name != missing}
    if missing in ("DBInstanceClass", "Engine"):
        # boto3 itself asks for these, so send an empty one.
        settings[missing] = ""

    with pytest.raises(ClientError) as caught:
        database_server.rds().create_db_instance(DBInstanceIdentifier=new_name(), **settings)
    assert caught.value.response["Error"]["Code"] in ("MissingParameter", "InvalidParameterValue")


@pytest.mark.parametrize(
    "setting",
    [
        {"BackupRetentionPeriod": 1},
        {"PubliclyAccessible": True},
        {"CopyTagsToSnapshot": True},
        {"DeletionProtection": True},
        {"StorageEncrypted": True},
        {"AutoMinorVersionUpgrade": False},
        {"StorageType": "io1"},
        {"MultiAZ": True},
        {"Iops": 3000},
        {"Tags": [{"Key": "key", "Value": "value"}]},
        {"DBSubnetGroupName": "group"},
        {"ManageMasterUserPassword": True},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_unsupported_settings(database_server: Server, setting: dict[str, Any]) -> None:
    name = new_name()

    assert_error(
        lambda: database_server.rds().create_db_instance(
            DBInstanceIdentifier=name, **VALID, **setting
        ),
        "NotImplemented",
        501,
    )

    assert name not in names(database_server)


def test_settings_that_ask_for_what_happens_anyway(database_server: Server) -> None:
    """The hashicorp/aws provider always sends these."""
    created = database_server.create_database(
        DBName="",
        EngineVersion="",
        BackupRetentionPeriod=0,
        PubliclyAccessible=False,
        CopyTagsToSnapshot=False,
        DeletionProtection=False,
        StorageEncrypted=False,
        AutoMinorVersionUpgrade=True,
        StorageType="gp3",
    )

    found = created.describe()
    assert "DBName" not in found
    again = database_server.create_database(EngineVersion=found["EngineVersion"])
    assert again.describe()["EngineVersion"] == found["EngineVersion"]
    assert database_server.create_database(wait=False, EngineVersion="18")
    for name in names(database_server):
        if name in (created.name, again.name):
            database_server.rds().delete_db_instance(
                DBInstanceIdentifier=name, SkipFinalSnapshot=True, DeleteAutomatedBackups=True
            )


def test_missing_instance(database_server: Server) -> None:
    rds = database_server.rds()
    name = new_name()

    for call in (
        lambda: rds.describe_db_instances(DBInstanceIdentifier=name),
        lambda: rds.modify_db_instance(DBInstanceIdentifier=name),
        lambda: rds.delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True),
        lambda: rds.start_db_instance(DBInstanceIdentifier=name),
        lambda: rds.stop_db_instance(DBInstanceIdentifier=name),
        lambda: rds.reboot_db_instance(DBInstanceIdentifier=name),
    ):
        assert_error(call, "DBInstanceNotFound", 404)


def test_unsupported_operations_and_filters(database: Database) -> None:
    rds = database.server.rds()

    assert_error(
        lambda: rds.create_db_snapshot(
            DBInstanceIdentifier=database.name, DBSnapshotIdentifier="snapshot"
        ),
        "NotImplemented",
        501,
    )
    assert_error(
        lambda: rds.describe_db_instances(Filters=[{"Name": "engine", "Values": ["postgres"]}]),
        "NotImplemented",
        501,
    )
    assert_error(lambda: rds.describe_db_instances(MaxRecords=19), "InvalidParameterValue")
    assert_error(lambda: rds.describe_db_instances(MaxRecords=101), "InvalidParameterValue")


def test_limit_on_memory(installation: Installation, function_runtime: None) -> None:
    """By default, all running instances together may have 2 GiB."""
    with installation.run() as server:
        first = server.create_database()
        server.create_database()

        code = "InsufficientDBInstanceCapacity"
        assert_error(lambda: server.create_database(), code)
        assert_error(
            lambda: server.rds().modify_db_instance(
                DBInstanceIdentifier=first.name,
                DBInstanceClass="db.t4g.small",
                ApplyImmediately=True,
            ),
            code,
        )
        # Stopping one makes room, and then it can't be started again.
        server.rds().stop_db_instance(DBInstanceIdentifier=first.name)
        first.wait_for("stopped")
        third = server.create_database()
        assert_error(lambda: server.rds().start_db_instance(DBInstanceIdentifier=first.name), code)
        third.delete()
        server.rds().start_db_instance(DBInstanceIdentifier=first.name)
        first.wait_for("available")


# Changing


def test_new_password(database_server: Server) -> None:
    database = database_server.create_database()
    with database.connect() as connected:
        changed = database_server.rds().modify_db_instance(
            DBInstanceIdentifier=database.name, MasterUserPassword="a different one"
        )["DBInstance"]
        assert changed["PendingModifiedValues"] == {"MasterUserPassword": "****"}
        database.wait_for("available")

        assert connected.execute("SELECT 1").fetchone() == (1,), "nothing is disconnected"
    assert database.query("SELECT 1", password="a different one") == [(1,)]
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        database.connect()
    database.delete()


def test_new_class_and_storage(database_server: Server) -> None:
    database = database_server.create_database()
    database.query("CREATE TABLE kept AS SELECT 1 AS value")
    before = database.describe()

    database_server.rds().modify_db_instance(
        DBInstanceIdentifier=database.name,
        DBInstanceClass="db.t4g.small",
        AllocatedStorage=30,
        ApplyImmediately=True,
    )

    assert database.describe()["DBInstanceStatus"] == "modifying"
    database.wait_for("available")
    after = database.describe()
    assert after["DBInstanceClass"] == "db.t4g.small"
    assert after["AllocatedStorage"] == 30
    assert after["DbiResourceId"] == before["DbiResourceId"]
    assert database.query("SELECT value FROM kept") == [(1,)]
    database.delete()


def test_changes_that_are_refused(database: Database) -> None:
    rds = database.server.rds()
    before = database.describe()

    def modify(**settings: Any) -> Callable[[], object]:
        return lambda: rds.modify_db_instance(DBInstanceIdentifier=database.name, **settings)

    # There is no maintenance window to wait for.
    for change in ({"DBInstanceClass": "db.t4g.small"}, {"AllocatedStorage": 40}):
        assert_error(modify(**change), "InvalidParameterCombination")
        assert_error(modify(**change, ApplyImmediately=False), "InvalidParameterCombination")
    assert_error(modify(AllocatedStorage=400, ApplyImmediately=True), "InvalidParameterValue")
    assert_error(modify(DBInstanceClass="db.m5.large"), "InvalidParameterValue")
    assert_error(modify(MasterUserPassword="short"), "InvalidParameterValue")
    assert_error(modify(BackupRetentionPeriod=1), "NotImplemented", 501)
    assert_error(modify(EngineVersion="19", ApplyImmediately=True), "NotImplemented", 501)

    assert database.describe() == before


def test_storage_only_grows(database_server: Server) -> None:
    """AWS rounds up an increase of less than 10%."""
    database = database_server.create_database()
    rds = database_server.rds()

    assert_error(
        lambda: rds.modify_db_instance(
            DBInstanceIdentifier=database.name, AllocatedStorage=15, ApplyImmediately=True
        ),
        "InvalidParameterValue",
    )
    rds.modify_db_instance(
        DBInstanceIdentifier=database.name, AllocatedStorage=21, ApplyImmediately=True
    )
    database.wait_for("available")
    assert database.describe()["AllocatedStorage"] == 22
    database.delete()


def test_change_that_changes_nothing(database: Database) -> None:
    """The provider sends one if only `apply_immediately` differs."""
    before = database.describe()
    same: list[dict[str, Any]] = [{}, {"AllocatedStorage": 20, "DBInstanceClass": "db.t4g.micro"}]

    for settings in same:
        for immediately in (True, False):
            database.server.rds().modify_db_instance(
                DBInstanceIdentifier=database.name, ApplyImmediately=immediately, **settings
            )
            assert database.describe() == before


def test_stop_start_and_reboot(database_server: Server) -> None:
    database = database_server.create_database()
    rds = database_server.rds()
    database.query("CREATE TABLE kept AS SELECT 1 AS value")
    assert_error(
        lambda: rds.start_db_instance(DBInstanceIdentifier=database.name), "InvalidDBInstanceState"
    )

    stopping = rds.stop_db_instance(DBInstanceIdentifier=database.name)["DBInstance"]
    assert stopping["DBInstanceStatus"] == "stopping"
    database.wait_for("stopped")
    assert database.containers() == []
    with pytest.raises(psycopg.OperationalError):
        database.connect()
    for call in (
        lambda: rds.stop_db_instance(DBInstanceIdentifier=database.name),
        lambda: rds.reboot_db_instance(DBInstanceIdentifier=database.name),
        # "You can't modify a stopped DB instance, except for changing the DB instance class"
        lambda: rds.modify_db_instance(
            DBInstanceIdentifier=database.name, MasterUserPassword="a different one"
        ),
    ):
        assert_error(call, "InvalidDBInstanceState")
    rds.modify_db_instance(
        DBInstanceIdentifier=database.name, DBInstanceClass="db.t4g.small", ApplyImmediately=True
    )
    database.wait_for("stopped")

    starting = rds.start_db_instance(DBInstanceIdentifier=database.name)["DBInstance"]
    assert starting["DBInstanceStatus"] == "starting"
    database.wait_for("available")
    assert database.describe()["DBInstanceClass"] == "db.t4g.small"
    assert database.query("SELECT value FROM kept") == [(1,)]
    [started] = database.query("SELECT pg_postmaster_start_time()")

    rebooting = rds.reboot_db_instance(DBInstanceIdentifier=database.name)["DBInstance"]
    assert rebooting["DBInstanceStatus"] == "rebooting"
    database.wait_for("available")
    assert database.query("SELECT pg_postmaster_start_time()") > [started]
    database.delete()


# Deleting


def test_delete_needs_to_skip_the_snapshot(database: Database) -> None:
    rds = database.server.rds()

    assert_error(
        lambda: rds.delete_db_instance(DBInstanceIdentifier=database.name),
        "InvalidParameterCombination",
    )
    assert_error(
        lambda: rds.delete_db_instance(
            DBInstanceIdentifier=database.name, FinalDBSnapshotIdentifier="last"
        ),
        "NotImplemented",
        501,
    )
    assert database.query("SELECT 1") == [(1,)]


@pytest.mark.parametrize("stopped", [False, True], ids=["running", "stopped"])
def test_delete_leaves_nothing_behind(database_server: Server, stopped: bool) -> None:
    directory = database_server.data_dir / "databases"
    before = set(directory.iterdir())
    database = database_server.create_database()
    rds = database_server.rds()
    assert set(directory.iterdir()) > before
    if stopped:
        rds.stop_db_instance(DBInstanceIdentifier=database.name)
        database.wait_for("stopped")

    deleted = rds.delete_db_instance(DBInstanceIdentifier=database.name, SkipFinalSnapshot=True)

    assert deleted["DBInstance"]["DBInstanceStatus"] == "deleting"
    # Terraform gives up on any other status that it might see in between.
    try:
        while True:
            assert database.describe()["DBInstanceStatus"] == "deleting"
    except rds.exceptions.DBInstanceNotFoundFault:
        pass
    assert database.containers() == []
    assert set(directory.iterdir()) == before
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", database.port))
    again = database_server.create_database(DBInstanceIdentifier=database.name)
    assert again.query("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") == [(0,)]
    again.delete()


def test_delete_while_creating(database_server: Server) -> None:
    database = database_server.create_database(wait=False)

    database.delete()

    assert database.containers() == []


# Permissions


def test_policies_decide(database: Database) -> None:
    user = database.server.create_user()
    rds = user.rds()
    calls: dict[str, Callable[[], object]] = {
        "CreateDBInstance": lambda: rds.create_db_instance(
            DBInstanceIdentifier=database.name, **VALID
        ),
        "DescribeDBInstances": lambda: rds.describe_db_instances(
            DBInstanceIdentifier=database.name
        ),
        "ModifyDBInstance": lambda: rds.modify_db_instance(DBInstanceIdentifier=database.name),
        "DeleteDBInstance": lambda: rds.delete_db_instance(DBInstanceIdentifier=database.name),
        "StartDBInstance": lambda: rds.start_db_instance(DBInstanceIdentifier=database.name),
        "StopDBInstance": lambda: rds.stop_db_instance(DBInstanceIdentifier=database.name),
        "RebootDBInstance": lambda: rds.reboot_db_instance(DBInstanceIdentifier=database.name),
    }
    for action, call in calls.items():
        user.set_policy(
            {"Effect": "Allow", "Action": "rds:*", "Resource": database_arn("another")},
            {"Effect": "Allow", "Action": "rds:*", "Resource": "*"},
            {"Effect": "Deny", "Action": f"rds:{action}", "Resource": database_arn(database.name)},
        )
        assert_error(call, "AccessDenied", 403)

    allowed = {"Effect": "Allow", "Resource": database_arn(database.name)}
    user.set_policy({**allowed, "Action": "rds:DescribeDBInstances"})
    assert calls["DescribeDBInstances"]()
    # The list of all of them needs permission for all of them.
    assert_error(lambda: rds.describe_db_instances(), "AccessDenied", 403)
    user.set_policy({**allowed, "Action": "rds:StartDBInstance"})
    assert_error(calls["StartDBInstance"], "InvalidDBInstanceState")


def test_wrong_credentials(database_server: Server) -> None:
    assert_error(
        lambda: database_server.rds(secret_access_key="wrong").describe_db_instances(),
        "SignatureDoesNotMatch",
        403,
    )
    assert_error(
        lambda: database_server.rds(access_key_id="unknown").describe_db_instances(),
        "InvalidClientTokenId",
        403,
    )
