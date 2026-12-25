"""Functions survive crashes, backups and upgrades.

These come from "Requirements for every milestone" in SPEC.md rather than from AWS.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from conftest import Installation

# Written by the server from milestone 4. It has the object "old" in the bucket "photos", and the
# role "reader", which may read that bucket.
MILESTONE_4 = Path(__file__).parent / "data" / "milestone-4"

SOURCE = """
import os

def handler(event, context):
    return [event, os.environ["GREETING"]]
"""
GREETING = {"Variables": {"GREETING": "hello"}}

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(300)]


def test_function_survives_the_server_being_killed(installation: Installation) -> None:
    with installation.run() as server:
        function = server.deploy(SOURCE, Environment=GREETING)
        server.kill()
    with installation.run() as server:
        function = type(function)(server, function.name, function.role)
        assert function.result(1) == [1, "hello"]
        function.update("def handler(event, context): return 'updated'")
        server.kill()
    with installation.run() as server:
        function = type(function)(server, function.name, function.role)
        assert function.result() == "updated"
        server.functions().delete_function(FunctionName=function.name)
        server.kill()
    with installation.run() as server:
        with pytest.raises(ClientError) as caught:
            server.functions().get_function(FunctionName=function.name)
        assert caught.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_functions_are_in_a_backup(installation: Installation, tmp_path: Path) -> None:
    command = [sys.executable, "-m", "minicloud"]
    backup, data_dir = tmp_path / "backup", tmp_path / "restored"
    with installation.run() as server:
        function = server.deploy(SOURCE, Environment=GREETING)
        original = server.functions().get_function_configuration(FunctionName=function.name)
        subprocess.run(
            [*command, "backup", "--data-dir", installation.data_dir, backup], check=True
        )
    subprocess.run([*command, "restore", "--data-dir", data_dir, backup], check=True)

    with type(installation)(data_dir, tmp_path / "restored.log").run() as server:
        restored = server.functions().get_function_configuration(FunctionName=function.name)
        assert restored["CodeSha256"] == original["CodeSha256"]
        assert restored["LastModified"] == original["LastModified"]
        assert type(function)(server, function.name, function.role).result(1) == [1, "hello"]


def test_data_from_milestone_4_is_kept(installation: Installation) -> None:
    shutil.copytree(MILESTONE_4, installation.data_dir, dirs_exist_ok=True)
    source = """
import boto3

def handler(event, context):
    return boto3.client("s3").get_object(Bucket="photos", Key="old")["Body"].read().decode()
"""

    # The second time, the directory has already been upgraded.
    for _ in range(2):
        with installation.run() as server:
            function = server.deploy(source, role="reader")
            assert function.result() == "written by milestone 4"
