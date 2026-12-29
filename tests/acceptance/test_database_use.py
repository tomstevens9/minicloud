"""What programs and functions can do with a PostgreSQL instance, and what they can't.

SPEC.md, milestone 10. test_databases.py has the API.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg
import pytest

if TYPE_CHECKING:
    from conftest import Database, Installation, Server

pytestmark = pytest.mark.timeout(180)

MIB = 1024 * 1024
# PostgreSQL 17 with pgvector, as recipe-store uses today.
OLD_IMAGE = "docker.io/pgvector/pgvector:pg17"

# A client in pure Python, because a function's zip file can't have libraries for its machine.
CLIENT_PACKAGES = ["pg8000", "scramp", "asn1crypto", "dateutil"]
USES_A_TABLE = """
import pg8000.native

def handler(event, context):
    with pg8000.native.Connection(**event["connection"]) as database:
        database.run("INSERT INTO visits (name) VALUES (:name)", name=event["name"])
        return database.run("SELECT name FROM visits ORDER BY name")
"""


def podman(*arguments: str, input: bytes = b"") -> bytes:
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    result = subprocess.run([program, *arguments], check=False, input=input, capture_output=True)
    assert result.returncode == 0, (result.stdout + result.stderr).decode()
    return result.stdout


def client_files() -> dict[str, str]:
    """The source code of the client and what it needs, for a function's zip file."""
    files: dict[str, str] = {}
    for package in CLIENT_PACKAGES:
        spec = importlib.util.find_spec(package)
        assert spec and spec.origin
        path = Path(spec.origin)
        found = path.parent.rglob("*.py") if path.name == "__init__.py" else [path]
        root = path.parent.parent if path.name == "__init__.py" else path.parent
        files |= {str(source.relative_to(root)): source.read_text() for source in found}
    # They look for their own version in their packages' metadata.
    for package in ("pg8000", "scramp"):
        files[f"{package}-1.0.dist-info/METADATA"] = f"Name: {package}\nVersion: 1.0\n"
    return files


# The master user


def test_master_user_manages_databases_and_roles(database: Database) -> None:
    with database.connect() as master:
        master.execute("CREATE ROLE reader LOGIN PASSWORD 'reader-password'")
        master.execute("CREATE DATABASE library")
        with database.connect(dbname="library") as library:
            library.execute("CREATE TABLE books (title text)")
            library.execute("INSERT INTO books VALUES ('a title')")
            library.execute("GRANT SELECT ON books TO reader")

        reader = {"user": "reader", "password": "reader-password", "dbname": "library"}
        assert database.query("SELECT title FROM books", **reader) == [("a title",)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            database.query("DELETE FROM books", **reader)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE ROLE another SUPERUSER",
        "COPY (SELECT 1) TO PROGRAM 'cat'",
        "SELECT pg_read_file('/etc/passwd')",
        "ALTER SYSTEM SET shared_buffers = '10GB'",
        "SELECT rolpassword FROM pg_authid",
        "ALTER ROLE rdsadmin PASSWORD 'mine'",
        "CREATE EXTENSION file_fdw",
    ],
)
def test_master_user_is_not_a_superuser(database: Database, statement: str) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        database.query(statement)


def test_only_the_right_password_is_accepted(database: Database) -> None:
    for settings in (
        {"password": "wrong"},
        {"password": ""},
        {"user": "rdsadmin"},
        {"user": "rdsadmin", "password": ""},
        {"user": "postgres"},
        {"user": "root", "password": ""},
    ):
        with pytest.raises(psycopg.OperationalError):
            database.connect(**settings)


def test_vector_extension(database: Database) -> None:
    with database.connect() as master:
        master.execute("CREATE EXTENSION vector")
        master.execute("CREATE TABLE points (name text, position vector(3))")
        master.execute("INSERT INTO points VALUES ('near', '[1,1,1]'), ('far', '[9,9,9]')")
        master.execute("CREATE INDEX ON points USING hnsw (position vector_l2_ops)")

        found = master.execute("SELECT name FROM points ORDER BY position <-> '[2,2,2]'")

        assert found.fetchall() == [("near",), ("far",)]


def test_restore_a_dump_of_postgresql_17(database: Database) -> None:
    name = f"minicloud-test-{uuid.uuid4().hex}"
    password = "old-password"
    podman(
        *("run", "--detach", "--rm", "--name", name, "--network=host"),
        *("--env", f"POSTGRES_PASSWORD={password}", OLD_IMAGE),
        # Only its Unix socket, so that it needs no port.
        *("postgres", "-c", "listen_addresses="),
    )
    try:
        psql = ("exec", "--interactive", "--user=postgres", name, "psql", "-v", "ON_ERROR_STOP=1")
        deadline = time.monotonic() + 60
        # The image starts a temporary server first, which its log tells apart.
        while b"init process complete" not in podman("logs", name):
            assert time.monotonic() < deadline
            time.sleep(0.2)
        time.sleep(1)
        podman(
            *psql,
            input=b"CREATE EXTENSION vector; CREATE TABLE recipes (id serial PRIMARY KEY,"
            b" title text, embedding vector(3)); INSERT INTO recipes (title, embedding)"
            b" VALUES ('soup', '[1,2,3]'), ('cake', '[7,8,9]');"
            b" CREATE INDEX recipes_by_embedding ON recipes"
            b" USING hnsw (embedding vector_cosine_ops);",
        )
        dump = podman(
            *("exec", "--user=postgres", name, "pg_dump", "--format=custom", "--no-owner")
        )
        database.query("CREATE DATABASE moved")
        address = f"postgresql://master:{database.password}@127.0.0.1:{database.port}/moved"
        podman(
            *("exec", "--interactive", name, "pg_restore", "--exit-on-error", "--no-owner"),
            *("--dbname", address),
            input=dump,
        )
    finally:
        podman("rm", "--force", "--volumes", "--time=1", name)

    nearest = "SELECT title FROM recipes ORDER BY embedding <=> '[7,8,8]' LIMIT 1"
    assert database.query(nearest, dbname="moved") == [("cake",)]
    indexes = "SELECT count(*) FROM pg_indexes WHERE indexname = 'recipes_by_embedding'"
    assert database.query(indexes, dbname="moved") == [(1,)]


def test_large_results_and_many_connections(database: Database) -> None:
    def fetch(number: int) -> int:
        [(text,)] = database.query(f"SELECT repeat('{number % 10}', 20000000)")
        return str(text).count(str(number % 10))

    with ThreadPoolExecutor(8) as executor:
        assert list(executor.map(fetch, range(16))) == [20_000_000] * 16


# Where it can be reached


def test_ports_are_only_on_localhost(installation: Installation, function_runtime: None) -> None:
    with installation.run() as server:
        database = server.create_database()
        listing = Path("/proc/net/tcp").read_text() + Path("/proc/net/tcp6").read_text()

        addresses = {
            line.split()[1].rpartition(":")[0]
            for line in listing.splitlines()
            if line.split()[1].endswith(f":{database.port:04X}") and line.split()[3] == "0A"
        }

        assert addresses == {"0100007F"}


def test_no_network_inside(database: Database) -> None:
    [container] = database.containers()

    routes = podman("exec", container, "cat", "/proc/net/route").decode().splitlines()

    assert len(routes) <= 1, "there is more than the heading"


def test_function_reads_and_writes_a_table(database_server: Server, database: Database) -> None:
    database.query("CREATE TABLE visits (name text)")
    database.query("INSERT INTO visits VALUES ('a program')")
    function = database_server.deploy(
        USES_A_TABLE, files=client_files(), Timeout=20, MemorySize=256
    )
    connection = {
        "host": "127.0.0.1",
        "port": database.port,
        "user": database.user,
        "password": database.password,
        "database": "postgres",
    }

    result = function.result({"connection": connection, "name": "function"})

    assert result == [["a program"], ["function"]]
    refused = function.error({"connection": {**connection, "password": "wrong"}, "name": "x"})
    assert "password" in json.dumps(refused)


# Limits


def test_too_much_memory_affects_only_the_one_database(
    database_server: Server, bucket_name: str
) -> None:
    greedy = database_server.create_database()
    other = database_server.create_database()
    s3 = database_server.client()
    s3.create_bucket(Bucket=bucket_name)
    greedy.query("CREATE TABLE kept AS SELECT 1 AS value")

    def use_memory() -> bool:
        """Whether it was stopped. Each uses up to 1 GB, which is all that the instance has."""
        try:
            greedy.query(
                "SELECT length(string_agg(repeat('x', 1000000), '')) FROM generate_series(1, 1000)"
            )
        except psycopg.OperationalError:
            return True
        return False

    with other.connect() as connected, ThreadPoolExecutor(3) as executor:
        running = [executor.submit(use_memory) for _ in range(3)]
        for number in range(20):
            assert connected.execute(f"SELECT {number}").fetchone() == (number,)
            s3.put_object(Bucket=bucket_name, Key="key", Body=b"body")
            time.sleep(0.1)
        assert any(future.result() for future in running)
        assert connected.execute("SELECT 1").fetchone() == (1,)

    greedy.wait_for("available")
    deadline = time.monotonic() + 30
    while True:
        try:
            assert greedy.query("SELECT value FROM kept") == [(1,)]
            break
        except psycopg.OperationalError:
            assert time.monotonic() < deadline, "it didn't recover"
            time.sleep(0.2)
    greedy.delete()
    other.delete()


def test_limits_come_from_the_class(database: Database) -> None:
    [container] = database.containers()

    def limit(name: str) -> list[str]:
        return podman("exec", container, "cat", f"/sys/fs/cgroup/{name}").decode().split()

    assert limit("memory.max") == [str(1024 * MIB)]
    assert limit("memory.swap.max") == ["0"]
    [quota, period] = limit("cpu.max")
    assert int(quota) == 2 * int(period)
    assert int(limit("pids.max")[0]) < 1000


def test_nearly_full_disk_stops_databases(
    installation: Installation, function_runtime: None
) -> None:
    """Instead of filling the disk, this asks the server to keep more of it free."""
    with installation.run() as server:
        database = server.create_database()
        database.query("CREATE TABLE kept AS SELECT 1 AS value")
        server.client().create_bucket(Bucket="bucket")
        server.client().put_object(Bucket="bucket", Key="key", Body=b"body")

    enormous = 4 * shutil.disk_usage(installation.data_dir).total // MIB
    with installation.run(min_free_mib=enormous) as server:
        database.on(server).wait_for("storage-full")
        assert database.on(server).containers() == []
        assert server.client().get_object(Bucket="bucket", Key="key")["Body"].read() == b"body"

    with installation.run() as server:
        database.on(server).wait_for("available")
        assert database.query("SELECT value FROM kept") == [(1,)]


def test_more_storage_for_a_database_that_is_full(
    installation: Installation, function_runtime: None
) -> None:
    with installation.run() as server:
        database = server.create_database()
        database.query("CREATE TABLE kept AS SELECT 1 AS value")
        [data] = (installation.data_dir / "databases").glob("*/data")
        # It takes no space on the disk, but counts as if it did.
        podman("unshare", "truncate", "--size=20G", str(data / "large"))
        database.wait_for("storage-full")
        assert database.containers() == []

        server.rds().modify_db_instance(
            DBInstanceIdentifier=database.name, AllocatedStorage=30, ApplyImmediately=True
        )

        database.wait_for("available")
        assert database.query("SELECT value FROM kept") == [(1,)]


# Without Podman


@pytest.fixture
def without_podman(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    yield


def test_everything_else_works_without_podman(
    installation: Installation, without_podman: None
) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="key", Body=b"body")
        with closing(s3.get_object(Bucket="bucket", Key="key")["Body"]) as body:
            assert body.read() == b"body"
        assert server.rds().describe_db_instances()["DBInstances"] == []
        with pytest.raises(server.rds().exceptions.ClientError) as caught:
            server.create_database()
        assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] >= 500
        assert server.rds().describe_db_instances()["DBInstances"] == []
