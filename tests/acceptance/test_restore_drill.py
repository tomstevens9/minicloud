"""The restore drill says whether the newest off-site backup can be restored.

It is optional, and the operations guide says how to install it. The machine is the one in
test_deployment_scripts.py. These tests also run the guide's own `bash` blocks as root, and need the
internet. They damage backups in ways that could happen to a real one.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import test_deployment_scripts as deployed
from test_deployment_scripts import guide_commands, process_id, run, s3, wait_until_healthy

if TYPE_CHECKING:
    from conftest import Installation

pytestmark = pytest.mark.timeout(400)

machine = deployed.machine

DRILL = "minicloud-restore-drill"
COPY = "/var/backups/minicloud-restore-drill"
ARCHIVE = "/var/backups/minicloud-offsite/minicloud.tar"
ENVIRONMENT = "/etc/minicloud-offsite/env"
PYTHON = "/opt/minicloud/.venv/bin/python"

# Makes another archive with a list of checksums that fits, so that only its contents are wrong.
ALTER = """
import hashlib, io, json, sys, tarfile

change, path = sys.argv[1:]
with tarfile.open(path) as tar:
    files = {member.name: tar.extractfile(member).read() for member in tar}
del files["manifest.json"]
name = next(name for name in files if name.startswith("storage/objects/"))
if change == "missing":
    del files[name]
else:
    files[name] = bytes(len(files[name]))
checksums = {name: hashlib.sha256(contents).hexdigest() for name, contents in files.items()}
files["manifest.json"] = json.dumps({"format": 1, "sha256": checksums}).encode()
with tarfile.open(path, "w") as tar:
    for name, contents in files.items():
        member = tarfile.TarInfo(name)
        member.size = len(contents)
        tar.addfile(member, io.BytesIO(contents))
"""


def log(machine: str) -> str:
    """What drills have written since this was last called."""
    return run(
        machine,
        "journalctl --sync\n"
        f"journalctl --unit {DRILL} --output cat --no-pager --cursor-file /root/drill-cursor",
    )


@pytest.fixture(scope="module")
def ready(machine: str) -> str:
    """The name of the machine, once it makes off-site backups and has done a first drill."""
    s3(machine, "bucket", "--request PUT")
    for number in range(3):
        s3(machine, f"bucket/{number}", "--request PUT", f"--data-binary original-{number}")
    # The guide asks for this file between two blocks. A directory stands in for the other place.
    run(
        machine,
        "install -d -m 700 /etc/minicloud-offsite\n"
        f"cat > {ENVIRONMENT} <<END\n"
        "RESTIC_REPOSITORY=/srv/restic\n"
        "RESTIC_PASSWORD_FILE=/etc/minicloud-offsite/password\n"
        "END\n",
    )
    run(machine, guide_commands("Backing up off-site"))
    run(machine, guide_commands("Testing off-site backups"))
    log(machine)
    return machine


def assert_nothing_left(machine: str) -> None:
    run(machine, f"[ ! -e {COPY} ]")


def drill(machine: str, *, passes: bool) -> str:
    """Run a drill, and return its log. Whatever happens, nothing may be left of the backup."""
    process = process_id(machine)
    run(machine, f"systemctl start {DRILL} || true")
    written = log(machine)
    result = run(machine, f"systemctl show --property Result --value {DRILL}").strip()
    assert result == ("success" if passes else "exit-code"), written
    assert ("The restore drill passed" in written) == passes, written
    assert ("The restore drill FAILED" in written) != passes, written
    assert_nothing_left(machine)
    assert process_id(machine) == process, "the server was not restarted"
    return written


@contextmanager
def repository(machine: str, *settings: str) -> Iterator[None]:
    """Use a new, empty repository, and add lines to the settings, until the block ends."""
    lines = "\n".join(["RESTIC_REPOSITORY=/srv/other", *settings])
    run(
        machine,
        f"cp --preserve {ENVIRONMENT} /root/env\n"
        f"cat >> {ENVIRONMENT} <<'END'\n{lines}\nEND\n"
        f"(set -a; . {ENVIRONMENT}; restic init --quiet)",
    )
    try:
        yield
    finally:
        run(machine, f"mv /root/env {ENVIRONMENT}; rm -rf /srv/other")


def back_up(machine: str, change: str = "", time: str = "now") -> None:
    """Do what offsite-backup.sh does, but change the archive before it is sent."""
    run(
        machine,
        "cd /\n"
        f"trap 'rm -f {ARCHIVE}' EXIT\n"
        f"runuser -u minicloud -- {PYTHON} -m minicloud backup --data-dir /var/lib/minicloud "
        f"{ARCHIVE}\n"
        f"cat > /root/alter.py <<'END'\n{ALTER}\nEND\n"
        f"{change}\n"
        f"set -a; . {ENVIRONMENT}; set +a\n"
        f"time=$(date --date '{time}' '+%Y-%m-%d %H:%M:%S')\n"
        f'restic backup --quiet --tag minicloud --time "$time" {ARCHIVE} '
        "/etc/minicloud/minicloud.env\n",
    )


def test_good_backup_passes(ready: str) -> None:
    written = drill(ready, passes=True)

    assert "3 objects" in written
    run(ready, f"systemctl is-active {DRILL}.timer")
    wait_until_healthy(ready)
    assert s3(ready, "bucket/0") == "original-0"
    # The repository still works, and has the next backup.
    run(ready, "systemctl start minicloud-offsite-backup")
    drill(ready, passes=True)


def test_corrupted_repository_fails(ready: str) -> None:
    with repository(ready):
        back_up(ready)
        run(
            ready,
            "find /srv/other/data -type f | while read -r file; do\n"
            '  chmod u+w "$file"\n'
            '  printf damaged | dd of="$file" bs=1 seek=50 conv=notrunc status=none\n'
            "done",
        )

        drill(ready, passes=False)


def test_missing_part_of_the_repository_fails(ready: str) -> None:
    with repository(ready):
        back_up(ready)
        run(ready, "find /srv/other/data -type f -delete")

        assert "FAILED while checking the repository" in drill(ready, passes=False)


def test_corrupted_archive_fails(ready: str) -> None:
    """It was damaged before restic got it, so the repository itself is fine."""
    damage = f"printf damaged | dd of={ARCHIVE} bs=1 seek=5000 conv=notrunc status=none"
    with repository(ready):
        back_up(ready, damage)

        written = drill(ready, passes=False)

    assert "the file is damaged, or is not a backup" in written
    assert "FAILED while restoring the backup" in written


@pytest.mark.parametrize(
    ("change", "problem"), [("missing", "can't be read"), ("other", "doesn't match its checksum")]
)
def test_object_that_is_not_what_was_stored_fails(ready: str, change: str, problem: str) -> None:
    """The archive has a list of checksums that fits, so only looking at each object shows it."""
    with repository(ready):
        back_up(ready, f"{PYTHON} /root/alter.py {change} {ARCHIVE}")

        written = drill(ready, passes=False)

    assert f"in bucket {problem}" in written
    assert "FAILED while checking what was restored" in written


def test_old_backup_fails(ready: str) -> None:
    with repository(ready):
        back_up(ready, time="3 days ago")

        assert "the newest backup is too old" in drill(ready, passes=False)

    with repository(ready, "DRILL_MAX_AGE_HOURS=100"):
        back_up(ready, time="3 days ago")

        drill(ready, passes=True)


def test_repository_without_a_backup_fails(ready: str) -> None:
    with repository(ready):
        assert "there is no backup" in drill(ready, passes=False)


def test_invalid_setting_fails(ready: str) -> None:
    """If it were ignored, an old backup could pass."""
    with repository(ready, "DRILL_MAX_AGE_HOURS='2 days'"):
        back_up(ready)

        assert "must be a whole number" in drill(ready, passes=False)


def test_drill_that_would_fill_the_disk_is_refused(ready: str) -> None:
    with repository(ready, "DRILL_MIN_FREE_MIB=999999999"):
        back_up(ready)

        assert "there is not enough space" in drill(ready, passes=False)


@pytest.mark.parametrize(
    "stop", [f"systemctl kill --kill-whom=main --signal=TERM {DRILL}", f"systemctl stop {DRILL}"]
)
def test_nothing_is_left_after_a_signal(ready: str, stop: str) -> None:
    # The settings are read before each command of restic, so this makes a later one hang.
    with repository(ready, f"[ ! -e {COPY}/stats ] || exec sleep 300"):
        back_up(ready)
        run(
            ready,
            f"systemctl start --no-block {DRILL}\n"
            f"for attempt in $(seq 300); do [ -e {COPY}/stats ] && break; sleep 0.1; done\n"
            f"[ -e {COPY}/data ]\n"
            f"{stop}\n"
            "for attempt in $(seq 100); do\n"
            f"  state=$(systemctl show --property ActiveState --value {DRILL})\n"
            '  [ "$state" = failed ] || [ "$state" = inactive ] && break\n'
            "  sleep 0.1\n"
            "done",
        )

        assert_nothing_left(ready)
        assert "FAILED while fetching the backup" in log(ready)


@pytest.mark.parametrize("unit", [DRILL, "minicloud-offsite-backup"])
def test_drill_and_backup_wait_for_each_other(ready: str, unit: str) -> None:
    states = run(
        ready,
        "exec 8> /run/minicloud-offsite.lock\n"
        "flock 8\n"
        f"systemctl start --no-block {unit}\n"
        "sleep 3\n"
        f"systemctl show --property ActiveState --value {unit}\n"
        f"[ ! -e {COPY} ]\n"
        f"[ ! -e {ARCHIVE} ]\n"
        "exec 8>&-\n"
        # This waits for the one that has started already.
        f"systemctl start {unit}\n"
        f"systemctl show --property Result --value {unit}\n",
    )

    assert states.split() == ["activating", "success"]


def minicloud(command: str, *arguments: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "minicloud", command, "--data-dir", *arguments],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_whatever_clients_store_passes(installation: Installation, tmp_path: Path) -> None:
    """The check knows every kind of checksum that the server keeps. This needs no container."""
    with installation.run() as server:
        client = server.client()
        client.create_bucket(Bucket="bucket")
        client.put_object(Bucket="bucket", Key="plain", Body=b"body")
        client.put_object(Bucket="bucket", Key="empty")
        client.put_object(
            Bucket="bucket", Key="a/../\u00e9\n", Body=b"x", ChecksumAlgorithm="CRC32"
        )
        for key in "parts", "unfinished":
            upload_id = client.create_multipart_upload(Bucket="bucket", Key=key)["UploadId"]
            etags = [
                client.upload_part(
                    Bucket="bucket", Key=key, UploadId=upload_id, PartNumber=number, Body=body
                )["ETag"]
                for number, body in enumerate([bytes(5 * 1024 * 1024), b"the end"], 1)
            ]
            if key == "parts":
                client.complete_multipart_upload(
                    Bucket="bucket",
                    Key=key,
                    UploadId=upload_id,
                    MultipartUpload={
                        "Parts": [
                            {"PartNumber": number, "ETag": etag}
                            for number, etag in enumerate(etags, 1)
                        ]
                    },
                )
        server.create_user("reader")
        backup = minicloud("backup", installation.data_dir, tmp_path / "backup")
        assert backup.returncode == 0, backup.stderr

    restored = minicloud("restore", tmp_path / "restored", tmp_path / "backup")
    assert restored.returncode == 0, restored.stderr
    result = minicloud("verify", tmp_path / "restored")

    assert result.returncode == 0, result.stderr
    assert "4 objects" in result.stdout
    assert "2 parts of unfinished uploads" in result.stdout
