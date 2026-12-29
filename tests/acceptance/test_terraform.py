"""OpenTofu and Terraform manage the server with the unmodified hashicorp/aws provider.

SPEC.md, milestone 9. The first run downloads both tools and the provider, about 250 MB, and keeps
them in the user's cache directory. The versions are fixed, and checked against their checksums.

Reference:
- https://registry.terraform.io/providers/hashicorp/aws/latest/docs
- https://opentofu.org/docs/language/settings/backends/s3/
- https://developer.hashicorp.com/terraform/language/backend/s3
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import boto3
import psycopg
import pytest
from botocore.exceptions import ClientError
from image_client import ImageClient, new_image
from service_client import push_image, wait_until, write_tar

if TYPE_CHECKING:
    from conftest import Installation, Server

# The provider refuses names that are not real regions, such as the default `home-1`.
REGION = "eu-west-2"
GUIDE = Path(__file__).parents[2] / "docs" / "terraform.md"
DATABASE_GUIDE = GUIDE.with_name("databases.md")
PARAMETER_GUIDE = GUIDE.with_name("parameters.md")
IMAGE_GUIDE = GUIDE.with_name("images.md")
SERVICE_GUIDE = GUIDE.with_name("services.md")
MOVING_GUIDE = GUIDE.with_name("moving.md")
ARCHITECTURE = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
PROVIDER_VERSION = "6.75.0"

# By name: where a zip file comes from, and its SHA-256 for each architecture.
DOWNLOADS = {
    "tofu": (
        (
            "https://github.com/opentofu/opentofu/releases/download/v1.13.13/"
            f"tofu_1.13.13_linux_{ARCHITECTURE}.zip"
        ),
        {
            "amd64": "fd5382d25a14f19fd03c6190407bd1e940492b81cbf72c00a6d0743a0eba7068",
            "arm64": "166c14e6ac6f13425a17f6167a2871f319ce6064c010d80b20138cc9047da235",
        },
    ),
    "terraform": (
        (
            "https://releases.hashicorp.com/terraform/1.17.3/"
            f"terraform_1.17.3_linux_{ARCHITECTURE}.zip"
        ),
        {
            "amd64": "c020da3e2b9e6ab1484119034bfe4233aa2b1669fc10e2455edded020ccd0510",
            "arm64": "f776c79bfd8ab9c2ddef36a2a2c27b8b44f9cd0ab56f7e6ce1e39e5884a985db",
        },
    ),
    "provider": (
        (
            f"https://releases.hashicorp.com/terraform-provider-aws/{PROVIDER_VERSION}/"
            f"terraform-provider-aws_{PROVIDER_VERSION}_linux_{ARCHITECTURE}.zip"
        ),
        {
            "amd64": "6b59582cebdf72fbd59bb5d857c2e6c9e1621d3e6aac0ebd74ec86616de80c6a",
            "arm64": "928abd221fddebbe04b4a0f7ac65649b67cd56c4a4a49f941aa79103612f53a1",
        },
    ),
}

SETTINGS = """
terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

provider "aws" {
  s3_use_path_style           = true
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}
"""

# Every resource that SPEC.md lists. The variables are what the test changes later.
EVERYTHING = (
    SETTINGS
    + """
variable "content" { default = "first" }
variable "large" { default = "large-1" }
variable "suffix" { default = ".png" }
variable "action" { default = "s3:GetObject" }
variable "services" {
  type    = list(string)
  default = ["lambda.amazonaws.com"]
}
variable "code" { default = "first.zip" }
variable "timeout" { default = 5 }
variable "greeting" { default = "hello" }
variable "expression" { default = "rate(1 day)" }

locals {
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = var.action, Resource = "*" }]
  })
}

resource "aws_s3_bucket" "all" {
  bucket = "everything"
}

resource "aws_s3_object" "all" {
  bucket  = aws_s3_bucket.all.id
  key     = "folder/a name.txt"
  content = var.content
}

# Large enough for the provider to upload it in parts.
resource "aws_s3_object" "large" {
  bucket = aws_s3_bucket.all.id
  key    = "large"
  source = var.large
}

resource "aws_s3_bucket_notification" "all" {
  bucket = aws_s3_bucket.all.id
  lambda_function {
    lambda_function_arn = aws_lambda_function.all.arn
    events              = ["s3:ObjectCreated:*"]
    filter_suffix       = var.suffix
  }
}

resource "aws_iam_user" "all" {
  name = "everything"
}

resource "aws_iam_access_key" "all" {
  user = aws_iam_user.all.name
}

resource "aws_iam_user_policy" "all" {
  name   = "everything"
  user   = aws_iam_user.all.name
  policy = local.policy
}

resource "aws_iam_role" "all" {
  name = "everything"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = var.services }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "all" {
  name   = "everything"
  role   = aws_iam_role.all.name
  policy = local.policy
}

resource "aws_iam_role" "scheduler" {
  name = "scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_lambda_function" "all" {
  function_name    = "everything"
  role             = aws_iam_role.all.arn
  runtime          = "python3.14"
  handler          = "main.handler"
  filename         = var.code
  source_code_hash = filebase64sha256(var.code)
  timeout          = var.timeout
  environment {
    variables = { GREETING = var.greeting }
  }
}

resource "aws_scheduler_schedule" "all" {
  name                = "everything"
  schedule_expression = var.expression
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_lambda_function.all.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ greeting = var.greeting })
  }
}
"""
)

CHANGES = {
    "content": "second",
    "large": "large-2",
    "suffix": ".jpg",
    "action": "s3:PutObject",
    "services": '["lambda.amazonaws.com", "scheduler.amazonaws.com"]',
    "code": "second.zip",
    "timeout": "9",
    "greeting": "goodbye",
    "expression": "rate(2 days)",
}

# Needs no provider, so it is quick.
ONLY_STATE = """
terraform {
  backend "s3" {
    bucket       = "state"
    key          = "folder/terraform.tfstate"
    use_lockfile = true

    use_path_style              = true
    skip_credentials_validation = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
  }
}

variable "value" {}

resource "terraform_data" "value" {
  input = var.value
}
"""
LOCK = "folder/terraform.tfstate.tflock"

pytestmark = pytest.mark.timeout(400)


@dataclass(frozen=True)
class Tool:
    """OpenTofu or Terraform, in a directory with a configuration."""

    program: Path
    settings: Path
    directory: Path

    def command(self, *arguments: str) -> list[str]:
        return [str(self.program), *arguments]

    def environment(self, server: Server) -> dict[str, str]:
        """What docs/terraform.md says to set, and what keeps the tools from using the internet."""
        return os.environ | {
            "AWS_ENDPOINT_URL": server.endpoint_url,
            "AWS_REGION": REGION,
            "AWS_ACCESS_KEY_ID": server.access_key_id,
            "AWS_SECRET_ACCESS_KEY": server.secret_access_key,
            "CHECKPOINT_DISABLE": "1",
            "TF_CLI_CONFIG_FILE": str(self.settings),
            "TF_IN_AUTOMATION": "1",
        }

    def run(self, server: Server, *arguments: str, status: int = 0) -> str:
        """The output of a command, which must exit with `status`."""
        result = subprocess.run(
            self.command(*arguments, "-no-color"),
            check=False,
            cwd=self.directory,
            env=self.environment(server),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert result.returncode == status, result.stdout
        return result.stdout

    def apply(self, server: Server, variables: Mapping[str, str] = MappingProxyType({})) -> str:
        """How many resources it says were added, changed and destroyed."""
        output = self.run(server, "apply", "-auto-approve", *_options(variables))
        found = re.search(r"Resources: (.*)\.", output)
        assert found, output
        return found[1]

    def assert_nothing_to_do(
        self, server: Server, variables: Mapping[str, str] = MappingProxyType({})
    ) -> None:
        # With this option, the status is 2 if there are changes.
        self.run(server, "plan", "-detailed-exitcode", *_options(variables))


def _options(variables: Mapping[str, str]) -> list[str]:
    return [f"-var={name}={value}" for name, value in variables.items()]


def download(name: str) -> Path:
    """A directory with what is in one of the zip files."""
    url, checksums = DOWNLOADS[name]
    checksum = checksums[ARCHITECTURE]
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "minicloud-tests"
    target = cache / f"{name}-{checksum[:16]}"
    if target.is_dir():
        return target
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as temporary:
        archive, contents = Path(temporary) / "archive.zip", Path(temporary) / "contents"
        curl = shutil.which("curl")
        assert curl, "these tests need curl"
        command = [curl, "--fail", "--silent", "--show-error", "--location", "--retry", "3"]
        subprocess.run([*command, "--output", str(archive), url], check=True)
        with archive.open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == checksum, url
        with zipfile.ZipFile(archive) as opened:
            opened.extractall(contents)
        for path in contents.iterdir():
            path.chmod(0o755)
        try:
            contents.rename(target)
        except OSError:
            # Another test run was faster.
            assert target.is_dir()
    return target


@pytest.fixture(scope="session")
def tool_settings(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Makes both tools take the provider from this machine instead of a registry."""
    directory = tmp_path_factory.mktemp("terraform")
    mirror = directory / "mirror"
    for registry in ("registry.opentofu.org", "registry.terraform.io"):
        versions = mirror / registry / "hashicorp" / "aws" / PROVIDER_VERSION
        versions.mkdir(parents=True)
        (versions / f"linux_{ARCHITECTURE}").symlink_to(download("provider"))
    settings = directory / "settings.tfrc"
    settings.write_text(
        f"provider_installation {{\n  filesystem_mirror {{\n    path = {json.dumps(str(mirror))}\n"
        "  }\n}\n"
    )
    return settings


@pytest.fixture(params=["tofu", "terraform"])
def tool(request: pytest.FixtureRequest, tool_settings: Path, tmp_path: Path) -> Tool:
    directory = tmp_path / "configuration"
    directory.mkdir()
    return Tool(download(request.param) / request.param, tool_settings, directory)


def client(server: Server, service: Any) -> Any:
    return boto3.client(
        service,
        endpoint_url=server.endpoint_url,
        region_name=REGION,
        aws_access_key_id=server.access_key_id,
        aws_secret_access_key=server.secret_access_key,
    )


def create_state_bucket(server: Server) -> None:
    client(server, "s3").create_bucket(
        Bucket="state", CreateBucketConfiguration={"LocationConstraint": REGION}
    )


def write_zip(path: Path, files: Mapping[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)


def assert_empty(server: Server, *buckets: str) -> None:
    """Nothing is left but these buckets."""
    iam = client(server, "iam")
    listed = client(server, "s3").list_buckets()["Buckets"]
    assert [bucket["Name"] for bucket in listed] == list(buckets)
    assert iam.list_users()["Users"] == []
    assert iam.list_roles()["Roles"] == []
    assert client(server, "lambda").list_functions()["Functions"] == []
    assert client(server, "scheduler").list_schedules()["Schedules"] == []


def test_every_resource(installation: Installation, tool: Tool) -> None:
    """Create, update and destroy all of them, with a clean plan after each step."""
    (tool.directory / "main.tf").write_text(EVERYTHING)
    write_zip(tool.directory / "first.zip", {"main.py": "def handler(event, context): return 1"})
    write_zip(tool.directory / "second.zip", {"main.py": "def handler(event, context): return 2"})

    large = os.urandom(12 * 1024 * 1024)
    (tool.directory / "large-1").write_bytes(os.urandom(12 * 1024 * 1024))
    (tool.directory / "large-2").write_bytes(large)

    with ExitStack() as running:
        server = running.enter_context(installation.run(region=REGION))
        tool.run(server, "init")
        assert tool.apply(server) == "12 added, 0 changed, 0 destroyed"
        tool.assert_nothing_to_do(server)
        functions, iam = client(server, "lambda"), client(server, "iam")
        before = functions.get_function_configuration(FunctionName="everything")
        role = iam.get_role(RoleName="everything")["Role"]

        # All but the bucket, the user, its key and the scheduler's role.
        assert tool.apply(server, CHANGES) == "0 added, 8 changed, 0 destroyed"
        # On another port, which the state must not depend on.
        running.close()
        server = running.enter_context(installation.run(region=REGION))
        tool.assert_nothing_to_do(server, CHANGES)

        functions, iam = client(server, "lambda"), client(server, "iam")
        s3, scheduler = client(server, "s3"), client(server, "scheduler")
        after = functions.get_function_configuration(FunctionName="everything")
        assert after["Timeout"] == 9
        assert after["Environment"] == {"Variables": {"GREETING": "goodbye"}}
        assert after["CodeSha256"] != before["CodeSha256"]
        updated = iam.get_role(RoleName="everything")["Role"]
        assert updated["RoleId"] == role["RoleId"]
        [statement] = updated["AssumeRolePolicyDocument"]["Statement"]
        assert len(statement["Principal"]["Service"]) == 2
        got = s3.get_object(Bucket="everything", Key="folder/a name.txt")
        assert got["Body"].read() == b"second"
        assert s3.get_object(Bucket="everything", Key="large")["Body"].read() == large
        schedule = scheduler.get_schedule(Name="everything")
        assert schedule["ScheduleExpression"] == "rate(2 days)"

        tool.run(server, "destroy", "-auto-approve", *_options(CHANGES))
        assert_empty(server)


@pytest.mark.usefixtures("function_runtime")
def test_finish_line(installation: Installation, tool: Tool) -> None:
    """The example in the guide makes thumbnails, and keeps its state in a bucket."""
    [example] = re.findall(r"^```hcl\n(.*?)^```", GUIDE.read_text(), re.M | re.S)
    (tool.directory / "main.tf").write_text(example)
    finish_line = runpy.run_path(str(Path(__file__).with_name("test_finish_line.py")))
    write_zip(
        tool.directory / "function.zip",
        {"main.py": finish_line["THUMBNAIL"], "png.py": finish_line["PNG_MODULE"]},
    )

    with ExitStack() as running:
        server = running.enter_context(installation.run(region=REGION))
        create_state_bucket(server)
        tool.run(server, "init")
        assert tool.apply(server) == "9 added, 0 changed, 0 destroyed"
        running.close()
        server = running.enter_context(installation.run(region=REGION))
        tool.assert_nothing_to_do(server)

        output = tool.run(server, "output", "-json", "photographer_key")
        access_key_id, secret_access_key = json.loads(output)
        photographer = boto3.client(
            "s3",
            endpoint_url=server.endpoint_url,
            region_name=REGION,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
        )
        image = finish_line["write_png"](finish_line["picture"](64, 32))
        photographer.put_object(Bucket="photos", Key="holiday/beach 1.png", Body=image)
        thumbnail = finish_line["wait_for_thumbnail"](photographer, within_seconds=30)
        assert finish_line["read_png"](thumbnail["Body"].read()) == finish_line["picture"](16, 8)

        # A bucket has to be empty before it can be destroyed.
        s3 = client(server, "s3")
        for bucket in ("photos", "thumbnails"):
            s3.delete_object(Bucket=bucket, Key="holiday/beach 1.png")
        tool.run(server, "destroy", "-auto-approve")
        assert_empty(server, "state")


@pytest.mark.timeout(900)
@pytest.mark.usefixtures("function_runtime")
def test_databases(installation: Installation, tool: Tool) -> None:
    """The example in the guide, which the test then changes.

    The provider waits for more than a minute after each change of an instance.
    """
    examples = re.findall(r"^```hcl\n(.*?)^```", DATABASE_GUIDE.read_text(), re.M | re.S)
    [example] = [text for text in examples if "aws_db_instance" in text]
    # Another port than the default, which something else on this machine may have.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert re.search(r"^  port += 5432$", example, re.M)
    example = re.sub(r"^(  port += )5432$", rf"\g<1>{port}", example, flags=re.M)
    (tool.directory / "main.tf").write_text(SETTINGS + example)

    def connect(password: str) -> psycopg.Connection:
        return psycopg.connect(
            host="127.0.0.1", port=port, user="recipes", password=password, dbname="recipes"
        )

    first = {"password": "first-password"}
    with ExitStack() as running:
        server = running.enter_context(installation.run(region=REGION))
        tool.run(server, "init")
        assert tool.apply(server, first) == "1 added, 0 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, first)
        with connect("first-password") as connection:
            connection.execute("CREATE TABLE kept AS SELECT 1 AS value")
        [before] = client(server, "rds").describe_db_instances()["DBInstances"]

        running.close()
        server = running.enter_context(installation.run(region=REGION))
        tool.assert_nothing_to_do(server, first)

        # Each in its place, and all at once.
        changed = example.replace("db.t4g.micro", "db.t4g.small")
        changed, count = re.subn(r"(allocated_storage += )20", r"\g<1>40", changed)
        assert count == 1 and changed != example
        (tool.directory / "main.tf").write_text(SETTINGS + changed)
        second = {"password": "second-password"}
        assert tool.apply(server, second) == "0 added, 1 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, second)
        [after] = client(server, "rds").describe_db_instances()["DBInstances"]
        assert after["DbiResourceId"] == before["DbiResourceId"]
        assert (after["DBInstanceClass"], after["AllocatedStorage"]) == ("db.t4g.small", 40)
        with connect("second-password") as connection:
            assert connection.execute("SELECT value FROM kept").fetchone() == (1,)

        client(server, "rds").stop_db_instance(DBInstanceIdentifier="recipes")
        tool.run(server, "destroy", "-auto-approve", *_options(second))
        assert client(server, "rds").describe_db_instances()["DBInstances"] == []


# The provider refuses to change a parameter with an insecure_value, as in the guide, to a secret.
TYPE_CHANGES = """
resource "aws_ssm_parameter" "changes" {
  name        = "changes"
  description = "First"
  type        = "String"
  value       = "text"
}
"""


def test_parameters(installation: Installation, tool: Tool) -> None:
    """The example in the guide, which the test then changes. The state never has the secret."""
    examples = re.findall(r"^```hcl\n(.*?)^```", PARAMETER_GUIDE.read_text(), re.M | re.S)
    [example] = [text for text in examples if "aws_ssm_parameter" in text]
    configuration = tool.directory / "main.tf"
    configuration.write_text(SETTINGS + example + TYPE_CHANGES)

    def change(old: str, new: str) -> None:
        text = configuration.read_text()
        assert text.count(old) == 1
        configuration.write_text(text.replace(old, new))

    def value(server: Server, name: str) -> str:
        got = client(server, "ssm").get_parameter(Name=name, WithDecryption=True)
        return str(got["Parameter"]["Value"])

    key, language = "/recipe-store/api-key", "/recipe-store/language"
    first, second = {"api_key": "first-5ecret"}, {"api_key": "second-5ecret"}
    with ExitStack() as running:
        server = running.enter_context(installation.run(region=REGION))
        tool.run(server, "init")
        assert tool.apply(server, first) == "3 added, 0 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, first)
        assert (value(server, key), value(server, language)) == ("first-5ecret", "en")

        running.close()
        server = running.enter_context(installation.run(region=REGION))
        tool.assert_nothing_to_do(server, first)

        # Only the values
        change("value_wo_version = 1", "value_wo_version = 2")
        change('insecure_value = "en"', 'insecure_value = "fr"')
        assert tool.apply(server, second) == "0 added, 2 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, second)
        assert (value(server, key), value(server, language)) == ("second-5ecret", "fr")
        got = client(server, "ssm").get_parameter(Name=language)["Parameter"]
        assert got["Version"] == 2

        # Only the description, and then only what kind of parameter it is
        change('description = "First"', 'description = "Second"')
        assert tool.apply(server, second) == "0 added, 1 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, second)
        change('type        = "String"', 'type        = "SecureString"')
        assert tool.apply(server, second) == "0 added, 1 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, second)
        [described] = client(server, "ssm").describe_parameters(
            ParameterFilters=[{"Key": "Name", "Values": ["changes"]}]
        )["Parameters"]
        assert (described["Type"], described["Description"]) == ("SecureString", "Second")
        change('description = "Second"', "")
        assert tool.apply(server, second) == "0 added, 1 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, second)

        for path in tool.directory.glob("*.tfstate*"):
            assert "5ecret" not in path.read_text()
        assert "5ecret" not in server.log_path.read_text()

        # One that was deleted in the meantime is created again.
        client(server, "ssm").delete_parameter(Name=key)
        assert tool.apply(server, second) == "1 added, 0 changed, 0 destroyed"
        tool.run(server, "destroy", "-auto-approve", *_options(second))
        assert client(server, "ssm").describe_parameters()["Parameters"] == []


# With the only values that these settings can have.
STRICT_REPOSITORY = """
resource "aws_ecr_repository" "strict" {
  name                 = "strict"
  image_tag_mutability = "MUTABLE"
  image_scanning_configuration {
    scan_on_push = false
  }
}

output "strict_url" { value = aws_ecr_repository.strict.repository_url }
"""


def test_images(installation: Installation, tool: Tool) -> None:
    """The example in the guide, and a repository that isn't deleted while it has images."""
    examples = re.findall(r"^```hcl\n(.*?)^```", IMAGE_GUIDE.read_text(), re.M | re.S)
    [example] = [text for text in examples if "aws_ecr_repository" in text]
    configuration = tool.directory / "main.tf"
    configuration.write_text(SETTINGS + example + STRICT_REPOSITORY)
    with ExitStack() as running:
        server = running.enter_context(installation.run(region=REGION))
        tool.run(server, "init")
        assert tool.apply(server) == "2 added, 0 changed, 0 destroyed"
        tool.assert_nothing_to_do(server)
        address = urlsplit(server.endpoint_url).netloc
        assert tool.run(server, "output", "-raw", "strict_url") == f"{address}/strict"

        ecr = client(server, "ecr")
        images = ImageClient.sign_in(ecr)
        for repository in ("recipe-store", "strict"):
            images.push(repository, new_image(), "latest")
        tool.assert_nothing_to_do(server)

        tool.run(server, "destroy", "-auto-approve", status=1)
        assert [
            found["repositoryName"] for found in ecr.describe_repositories()["repositories"]
        ] == ["strict"]
        ecr.batch_delete_image(repositoryName="strict", imageIds=[{"imageTag": "latest"}])
        tool.run(server, "destroy", "-auto-approve")
        assert ecr.describe_repositories()["repositories"] == []


# Stands for both images of the guide. Each start leaves a line in the volume, once the database can
# be reached, with what only this container should know.
APP = """
import json, os, pathlib, signal, socket, sys, time, urllib.parse
signal.signal(signal.SIGTERM, lambda *_: sys.exit())
if "DATABASE_URL" in os.environ:
    database = urllib.parse.urlsplit(os.environ["DATABASE_URL"])
    socket.create_connection((database.hostname, database.port), timeout=5).close()
    found = {name: os.environ.get(name) for name in ("LANGUAGE", "VERSION", "TS_AUTHKEY")}
    found["password"] = database.password
else:
    serve = json.loads(pathlib.Path(os.environ["TS_SERVE_CONFIG"]).read_text())
    found = {"key": os.environ["TS_AUTHKEY"], "serve": serve}
with open(sys.argv[1], "a") as file:
    print(json.dumps(found), file=file)
time.sleep(100000)
"""
MAKE_APP = """
printf %s "$1" > /app.py
cd /usr/local/bin
printf '#!/bin/sh\\nexec python3 /app.py /var/lib/tailscale/started\\n' > containerboot
chmod 755 containerboot
"""


@pytest.mark.timeout(900)
@pytest.mark.usefixtures("function_runtime")
def test_services(
    installation: Installation, tool: Tool, podman: Callable[..., str], runtime_image: str
) -> None:
    """The example in the guide: a web app with a database, a secret, a volume and a sidecar."""
    examples = re.findall(r"^```hcl\n(.*?)^```", SERVICE_GUIDE.read_text(), re.M | re.S)
    [example] = [text for text in examples if "aws_ecs_service" in text]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    example, count = re.subn(r"^(  port += )5432$", rf"\g<1>{port}", example, flags=re.M)
    assert count == 1
    (tool.directory / "main.tf").write_text(SETTINGS + example)

    def push(server: Server, version: str) -> str:
        """An image that only differs in one variable."""
        name = f"app-{time.time_ns()}"
        podman("run", f"--name={name}", runtime_image, "sh", "-euc", MAKE_APP, "sh", APP)
        try:
            command = json.dumps(["python3", "/app.py", "/data/started"])
            changes = [f"--change=ENV VERSION={version}", f"--change=CMD {command}"]
            podman("commit", "--quiet", *changes, name, f"localhost/{name}")
        finally:
            podman("rm", "--force", name)
        try:
            return push_image(server, podman, f"localhost/{name}", client(server, "ecr"))
        finally:
            podman("rmi", f"localhost/{name}")

    def started(volume: str) -> list[dict[str, Any]]:
        files = installation.data_dir / "services" / "volumes" / volume / "data" / "started"
        content = podman("unshare", "sh", "-c", 'cat "$1" 2> /dev/null || true', "sh", str(files))
        return [json.loads(line) for line in content.splitlines()]

    def wait_for_starts(count: int) -> dict[str, Any]:
        """Wait for the web app to start for the `count`th time. Return what it found."""
        wait_until(lambda: len(started("photos")) >= count, "the web app has started", 90)
        found = started("photos")
        assert len(found) == count
        return found[-1]

    def containers() -> str:
        """The IDs of those that use an image of this test."""
        return podman("ps", "--all", "--quiet", *(f"--filter=ancestor={image}" for image in images))

    images: list[str] = []
    with ExitStack() as running:
        server = running.enter_context(installation.run(region=REGION))
        images.append(push(server, "1"))
        variables = {
            "image": images[0],
            "tailscale_image": images[0],
            "password": "pass-5ecret",
            "tailscale_key": "key-5ecret",
        }
        tool.run(server, "init")
        assert tool.apply(server, variables) == "8 added, 0 changed, 0 destroyed"
        first = {"LANGUAGE": "en", "VERSION": "1", "TS_AUTHKEY": None, "password": "pass-5ecret"}
        assert wait_for_starts(1) == first
        [sidecar] = wait_until(lambda: started("tailscale"), "the sidecar has started")
        assert sidecar["key"] == "key-5ecret"
        assert list(sidecar["serve"]["Web"]) == ["${TS_CERT_DOMAIN}:443"]
        tool.assert_nothing_to_do(server, variables)

        running.close()
        server = running.enter_context(installation.run(region=REGION))
        assert wait_for_starts(2) == first
        tool.assert_nothing_to_do(server, variables)

        # Another setting, and then another image
        variables["language"] = "fr"
        assert tool.apply(server, variables) == "1 added, 1 changed, 1 destroyed"
        assert wait_for_starts(3) == first | {"LANGUAGE": "fr"}
        tool.assert_nothing_to_do(server, variables)
        images.append(push(server, "2"))
        variables["image"] = images[1]
        assert tool.apply(server, variables) == "1 added, 1 changed, 1 destroyed"
        assert wait_for_starts(4) == first | {"LANGUAGE": "fr", "VERSION": "2"}
        tool.assert_nothing_to_do(server, variables)
        assert "5ecret" not in server.log_path.read_text()

        assert len(containers().split()) == 2, "the web app and the sidecar"
        tool.run(server, "destroy", "-auto-approve", *_options(variables))
        ecs = client(server, "ecs")
        assert ecs.list_clusters()["clusterArns"] == []
        assert ecs.list_task_definitions()["taskDefinitionArns"] == []
        assert containers() == ""
        # Only the shared volumes are left.
        assert len(started("photos")) == 4
    podman("rmi", "--force", "--ignore", *images)


# Stands for both containers of the app that moves in. It adds to a file that was there before.
MOVED = """
import json, os, pathlib, signal, socket, sys, time, urllib.parse
signal.signal(signal.SIGTERM, lambda *_: sys.exit())
found = {name: os.environ.get(name) for name in ("API_KEY", "UPLOAD_DIR", "TS_STATE_DIR")}
if "DATABASE_URL" in os.environ:
    database = urllib.parse.urlsplit(os.environ["DATABASE_URL"])
    socket.create_connection((database.hostname, database.port), timeout=5).close()
else:
    found["serve"] = json.loads(pathlib.Path(os.environ["TS_SERVE_CONFIG"]).read_text())
directory = pathlib.Path(found["UPLOAD_DIR"] or found["TS_STATE_DIR"])
old = directory / "old"
found |= {"old": old.read_text(), "owner": old.stat().st_uid, "arguments": sys.argv[1:]}
(directory / "found").write_text(json.dumps(found))
time.sleep(100000)
"""
MAKE_MOVED = """
printf %s "$1" > /app.py
cd /usr/local/bin
for name in alembic uvicorn containerboot; do
    printf '#!/bin/sh\\nexec python3 /app.py "$@"\\n' > $name
    chmod 755 $name
done
printf '#!/bin/sh\\n' > alembic
"""


@pytest.mark.timeout(900)
@pytest.mark.usefixtures("function_runtime")
def test_moving_an_app_in(
    installation: Installation,
    tool: Tool,
    podman: Callable[..., str],
    runtime_image: str,
    tmp_path: Path,
) -> None:
    """The configuration in the guide: first without the app, then with its old files."""
    [example] = re.findall(r"^```hcl\n(.*?)^```", MOVING_GUIDE.read_text(), re.M | re.S)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    example, count = re.subn(r"^(  port += )5432$", rf"\g<1>{port}", example, flags=re.M)
    assert count == 1
    (tool.directory / "main.tf").write_text(SETTINGS + example)
    volumes = installation.data_dir / "services" / "volumes"

    def found(volume: str) -> dict[str, Any]:
        path = str(volumes / volume / "data" / "found")
        content = podman("unshare", "sh", "-c", 'cat "$1" 2> /dev/null || true', "sh", path)
        return dict(json.loads(content or "{}"))

    name = f"app-{time.time_ns()}"
    with installation.run(region=REGION) as server:
        podman("run", f"--name={name}", runtime_image, "sh", "-euc", MAKE_MOVED, "sh", MOVED)
        try:
            podman("commit", "--quiet", name, f"localhost/{name}")
        finally:
            podman("rm", "--force", name)
        image = push_image(server, podman, f"localhost/{name}", client(server, "ecr"))
        podman("rmi", f"localhost/{name}")
        variables = {
            "image": image,
            "tailscale_image": image,
            "password": "pass-5ecret",
            "api_key": "key-5ecret",
        }
        tool.run(server, "init")
        assert tool.apply(server, variables) == "9 added, 0 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, variables)

        for volume, owner in {"photos": 1000, "tailscale": 0}.items():
            file = tmp_path / f"{volume}.tar"
            write_tar(file, "./old", volume, owner)
            command = [sys.executable, "-m", "minicloud", "import-volume"]
            command += ["--data-dir", str(installation.data_dir), volume, str(file)]
            subprocess.run(command, check=True)

        variables["running"] = "true"
        assert tool.apply(server, variables) == "0 added, 1 changed, 0 destroyed"
        web = wait_until(lambda: found("photos"), "the web app has started", 90)
        assert (web["old"], web["owner"], web["API_KEY"]) == ("photos", 1000, "key-5ecret")
        assert web["arguments"][0] == "app:app"
        sidecar = wait_until(lambda: found("tailscale"), "the sidecar has started")
        assert (sidecar["old"], sidecar["owner"]) == ("tailscale", 0)
        assert list(sidecar["serve"]["Web"]) == ["${TS_CERT_DOMAIN}:443"]
        tool.assert_nothing_to_do(server, variables)

        variables["running"] = "false"
        assert tool.apply(server, variables) == "0 added, 1 changed, 0 destroyed"
        tool.assert_nothing_to_do(server, variables)
        tool.run(server, "destroy", "-auto-approve", *_options(variables))
    podman("rmi", "--force", "--ignore", image)


def test_only_one_apply_at_a_time(installation: Installation, tool: Tool) -> None:
    (tool.directory / "main.tf").write_text(ONLY_STATE)
    with installation.run(region=REGION) as server:
        create_state_bucket(server)
        s3 = client(server, "s3")
        tool.run(server, "init")

        # It locks the state, and then asks whether to go on.
        with subprocess.Popen(
            tool.command("apply", "-no-color", "-var=value=first"),
            cwd=tool.directory,
            env=tool.environment(server),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as first:
            try:
                wait_for_lock(s3)
                second = tool.run(server, "apply", "-auto-approve", "-var=value=second", status=1)
                assert "Error acquiring the state lock" in second
                output, _ = first.communicate("yes\n", timeout=60)
            finally:
                first.kill()
        assert first.returncode == 0, output

        listed = s3.list_objects_v2(Bucket="state")["Contents"]
        assert [entry["Key"] for entry in listed] == ["folder/terraform.tfstate"]
        tool.assert_nothing_to_do(server, {"value": "first"})
        assert tool.apply(server, {"value": "second"}) == "0 added, 1 changed, 0 destroyed"


def test_large_state(installation: Installation, tool: Tool) -> None:
    """Terraform uploads a state of more than 5 MB in parts, for which it needs the guide's setting.

    Without skip_s3_checksum, it asks for SHA-256 checksums of the parts.
    """
    assert re.search(r"^    skip_s3_checksum += true$", GUIDE.read_text(), re.M)
    (tool.directory / "main.tf").write_text(
        ONLY_STATE.replace(
            "use_lockfile = true", "use_lockfile = true\n    skip_s3_checksum = true"
        )
        .replace('variable "value" {}', "")
        .replace("var.value", 'file("value")')
    )
    # The state has it twice: as the input and as the output.
    (tool.directory / "value").write_text("x" * 3 * 1024 * 1024)
    with installation.run(region=REGION) as server:
        create_state_bucket(server)
        tool.run(server, "init")
        assert tool.apply(server) == "1 added, 0 changed, 0 destroyed"
        [entry] = client(server, "s3").list_objects_v2(Bucket="state")["Contents"]
        assert entry["Size"] > 5 * 1024 * 1024
        tool.assert_nothing_to_do(server)


def wait_for_lock(s3: Any) -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            s3.head_object(Bucket="state", Key=LOCK)
            return
        except ClientError:
            assert time.monotonic() < deadline, "the state was not locked"
            time.sleep(0.05)
