#!/bin/bash
# Proves that the newest off-site backup can be restored: checks the restic repository, restores the
# backup to a new directory, checks what is in it, and removes it again. It doesn't use the server or
# its data. Run as root. See docs/operations.md.
set -euo pipefail
umask 077

environment=/etc/minicloud-offsite/env
python=/opt/minicloud/.venv/bin/python
# Has a copy of everything, with secret keys, while this runs.
work=/var/backups/minicloud-restore-drill

step="starting"
have_lock=no

fail() {
  echo "$*" >&2
  exit 1
}

finish() {
  local status=$? process
  trap - EXIT
  # What this starts ignores them too, so nothing can interrupt removing the copy.
  trap '' HUP INT TERM
  for process in $(jobs -pr); do
    kill "$process" 2> /dev/null || true
    wait "$process" 2> /dev/null || true
  done
  # Without the lock, the directory is another drill's.
  if [ "$have_lock" = yes ] && ! rm -rf --one-file-system "$work"; then
    echo "$work could not be removed. It contains secret keys, so remove it yourself" >&2
    if [ "$status" = 0 ]; then status=1; fi
  fi
  if [ "$status" = 0 ]; then
    echo "The restore drill passed: $summary"
  else
    echo "The restore drill FAILED while $step" >&2
  fi
  exit "$status"
}

# Bash handles a signal only once the command in the foreground has ended, but interrupts `wait`.
run() {
  "$@" &
  wait "$!"
}

# These two replace the shell that `run` starts, so that a signal reaches the command itself.
with_repository() {
  set -a
  # shellcheck source=/dev/null
  . "$environment"
  set +a
  exec "$@"
}

# Without the repository's password and keys, which are in no environment but restic's.
minicloud() {
  cd /
  exec runuser -u minicloud -- env -i PATH="$PATH" "$python" -m minicloud "$@"
}

# A whole number from the settings of the off-site backup, or the default.
number() {
  local value
  # shellcheck source=/dev/null
  value=$(. "$environment" && echo "${!1:-$2}")
  [[ $value =~ ^(0|[1-9][0-9]*)$ ]] || fail "$1 in $environment must be a whole number"
  echo "$value"
}

require_space() {
  local free
  free=$(df --output=avail --block-size=1 "$work" | tail -n 1)
  ((free - $1 >= min_free * 1024 * 1024)) \
    || fail "there is not enough space: this needs $(($1 / 1024 / 1024)) MiB, and $min_free MiB must stay free for the server, but only $((free / 1024 / 1024)) MiB are free"
}

# Bash reads a script while running it, and an upgrade can replace this file. A function is read as a
# whole.
main() {
  trap finish EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  [ "$(id -u)" = 0 ] || fail "run this as root"

  step="reading the settings"
  local max_age min_free sample
  max_age=$(number DRILL_MAX_AGE_HOURS 48)
  min_free=$(number DRILL_MIN_FREE_MIB 1024)
  sample=$(number DRILL_SAMPLE_PERCENT 5)

  # The same lock as the backup's, which would change the repository in the meantime.
  step="waiting for a backup or another drill to finish"
  exec 9> /run/minicloud-offsite.lock
  run flock --timeout 3600 9
  have_lock=yes
  # Left behind if the machine lost power during a drill.
  rm -rf --one-file-system "$work"
  install -d -o root -g minicloud -m 710 "$work"
  install -d -m 700 "$work/snapshot"
  install -d -o minicloud -g minicloud -m 700 "$work/data"

  step="looking for the newest backup"
  local newest snapshot made host age
  run with_repository restic snapshots --tag minicloud --json > "$work/snapshots"
  newest=$("$python" -I -c '
import json, sys
from datetime import datetime

found = [(datetime.fromisoformat(each["time"]), each) for each in json.load(sys.stdin) or []]
if found:
    time, newest = max(found, key=lambda pair: pair[0])
    print(newest["id"], int(time.timestamp()), newest["hostname"])
' < "$work/snapshots")
  [ -n "$newest" ] || fail "there is no backup in the repository"
  read -r snapshot made host <<< "$newest"
  age=$(($(date +%s) - made))
  made=$(date --utc --date="@$made" "+%Y-%m-%d %H:%M UTC")
  ((age >= -3600)) || fail "the newest backup is from the future, $made. Check the clock"
  ((age <= max_age * 3600)) \
    || fail "the newest backup is too old: it is from $made, $((age / 3600)) hours ago, and at most $max_age are allowed. Find out why there is no newer one: journalctl -u minicloud-offsite-backup"
  echo "The newest backup is ${snapshot:0:8} from $made, made on $host"

  step="checking the repository"
  # Removes only locks that a crash left behind.
  run with_repository restic unlock
  run with_repository restic check --read-data-subset="$sample%"

  step="fetching the backup"
  local size
  run with_repository restic stats --mode restore-size --json "$snapshot" > "$work/stats"
  size=$("$python" -I -c 'import json, sys; print(json.load(sys.stdin)["total_size"])' < "$work/stats")
  # The backup is one archive, which is then unpacked beside it.
  require_space $((2 * size))
  run with_repository restic restore "$snapshot" --target "$work/snapshot"
  grep -q "^MINICLOUD_ADMIN_SECRET_ACCESS_KEY=." "$work/snapshot/etc/minicloud/minicloud.env" \
    || fail "the backup doesn't have the settings with the admin's secret"

  step="restoring the backup"
  mv "$work/snapshot/var/backups/minicloud-offsite/minicloud.tar" "$work/minicloud.tar"
  chown minicloud:minicloud "$work/minicloud.tar"
  # The server may have used some of the space since then.
  require_space "$size"
  run minicloud restore --data-dir "$work/data" "$work/minicloud.tar"
  rm "$work/minicloud.tar"

  step="checking what was restored"
  run minicloud verify --data-dir "$work/data"

  step="removing the copy"
  summary="${snapshot:0:8} from $made was restored and checked"
}

main
