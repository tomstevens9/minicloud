#!/bin/bash
# Makes a backup of Mini cloud and its settings, sends it to a restic repository, and removes the
# local copy and old backups. Run as root. See docs/operations.md.
set -euo pipefail

exec 9> /run/minicloud-offsite.lock
flock --nonblock 9 || { echo "a backup is already running" >&2; exit 1; }

set -a
# shellcheck source=/dev/null
. /etc/minicloud-offsite/env
set +a

# Always the same name, so that restic can compare it with the backup before.
directory=/var/backups/minicloud-offsite
backup=$directory/minicloud.tar
install -d -o minicloud -g minicloud -m 700 "$directory"
rm -f "$backup"
trap 'rm -f "$backup"' EXIT

cd /
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud backup --data-dir /var/lib/minicloud "$backup"
restic backup --tag minicloud "$backup" /etc/minicloud/minicloud.env

# Only once there is a new one. "unlock" removes only locks that a crash left behind.
restic unlock
restic forget --tag minicloud --group-by host,tags --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
