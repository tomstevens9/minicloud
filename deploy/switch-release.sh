#!/bin/bash
# The second half of upgrade.sh, which runs it. Don't run it yourself.
#
#   switch-release.sh DIRECTORY BRANCH RESTORING    install the version whose files are there
#   switch-release.sh --recover                     deal with a change that was interrupted
#
# BRANCH is empty for a release. RESTORING is "yes" to leave the server alone, and otherwise "no".
# The upgrade.sh of older versions runs this too, so these arguments must keep their meaning.
#
# Everything that can be done while the server runs comes first, and the backup last. If something
# fails after that, this puts the old version back, unless the new one may have changed the format of
# the data.
set -euo pipefail
umask 022

export UV_PYTHON_INSTALL_DIR=/opt/minicloud-python

current=/opt/minicloud
# Where the clone goes that was in its place before the first upgrade with releases.
clone=/opt/minicloud.before-releases
releases=/opt/minicloud-releases
units=/etc/systemd/system
settings=/etc/minicloud/minicloud.env
data=/var/lib/minicloud
backups=/var/backups/minicloud
log=/var/log/minicloud-deployments.jsonl

# Exists while the server may be stopped, or running a version that has not been checked.
unfinished=$releases/unfinished
old_units=$releases/units-before
# A Python with boto3, and the smoke test. Not in the release, because older ones have neither.
client=$releases/smoke-client
# What goes in and out of the checks. Only root can read it.
checks=$releases/checks

# For the trap: "preparing", "stopping" until the new version can start, "started" from when it may
# have changed the data, or "finished".
stage=preparing
reason="a command failed"
restoring=no
# Whether /opt/minicloud was still a clone.
moving=no
new=""
old=""
old_name=""
old_commit=""
new_name=""
new_commit=""
backup=""
# What the new version changes in the format of the data. If it is empty, going back is safe.
changes=""
# What the smoke test found working before the change, or nothing if the server wasn't healthy.
works=""

warn() {
  echo "$*" >&2
}

# Ends the script. The trap says why, and puts things right.
fail() {
  reason=$*
  exit 1
}

# The value of a command line option in the settings, or the default.
option() {
  local options word previous="" value=$2
  options=$(sed -n 's/^MINICLOUD_OPTIONS=//p' "$settings" | tail -n 1 | tr -d "\"'")
  for word in $options; do
    case $word in "$1="*) value=${word#*=} ;; esac
    if [ "$previous" = "$1" ]; then value=$word; fi
    previous=$word
  done
  echo "$value"
}

# The address of one of the server's ports.
address() {
  local host
  host=$(option --host 127.0.0.1)
  # In a URL, an IPv6 address needs brackets.
  if [[ $host == *:* ]]; then host="[$host]"; fi
  echo "http://$host:$(option "$1" "$2")"
}

# Runs a command as the server's user, and without the lock.
as_server() {
  (cd / && runuser -u minicloud -- "$@" 9>&-)
}

# The same with the server's settings, which only systemd reads exactly as it does for the service.
# The file "$checks/input" is its input. Not systemd-run, which can't wait without D-Bus.
with_settings() {
  local unit=minicloud-check-$BASHPID.service status=0
  mkdir -p /run/systemd/system
  # If systemd can't even start it, those from the last time would still be there.
  rm -f "$checks/output" "$checks/errors"
  touch "$checks/output" "$checks/errors"
  # A percent sign has a meaning there, and can be in an IPv6 address.
  cat > "/run/systemd/system/$unit" <<END
[Service]
Type=oneshot
User=minicloud
UMask=0077
WorkingDirectory=/
EnvironmentFile=$settings
Environment=TMPDIR=$backups
StandardInput=file:$checks/input
StandardOutput=truncate:$checks/output
StandardError=truncate:$checks/errors
ExecStart=${*//%/%%}
END
  systemctl start "$unit" 2> /dev/null || status=$?
  rm "/run/systemd/system/$unit"
  # Otherwise, systemd remembers one that failed.
  systemctl reset-failed "$unit" 2> /dev/null || true
  cat "$checks/errors" >&2
  cat "$checks/output"
  return "$status"
}

has_containers() {
  command -v podman > /dev/null && grep -q '^minicloud:' /etc/subuid 2> /dev/null
}

# Adds a line about this change to the log. A failure here must not stop anything.
record() {
  "$current/.venv/bin/python" -I -c '
import json, sys
from datetime import UTC, datetime

names = ["outcome", "reason", "from", "from_commit", "to", "to_commit", "format_changes", "backup"]
entry = dict(zip(names, sys.argv[2:], strict=True))
entry["format_changes"] = entry["format_changes"].splitlines()
time = datetime.now(UTC).isoformat(timespec="seconds")
with open(sys.argv[1], "a") as file:
    file.write(json.dumps({"time": time} | entry) + "\n")
' "$log" "$1" "$2" "$old_name" "$old_commit" "$new_name" "$new_commit" "$changes" "$backup" \
    || warn "This could not be added to $log"
}

name_versions() {
  old_commit=$(git -C "$old" rev-parse HEAD)
  old_name=$(git -C "$old" describe --tags --always)
  new_commit=$(git -C "$new" rev-parse HEAD)
  new_name=$(git -C "$new" describe --tags --always)
}

# --- Before the server is stopped ---

prepare() {
  local free needed
  install -d -o minicloud -g minicloud -m 700 "$backups"
  rm -rf "$checks"
  install -d -m 700 "$checks"
  touch "$checks/input"
  free=$(df --output=avail --block-size=1M "$releases" | tail -n 1)
  needed=$((500 + $(option --min-free-mib 1024)))
  ((free >= needed)) || fail "$releases needs $needed MiB of free space, but has only $((free))"

  # The one that belongs to this script, whatever version it installs.
  UV_PROJECT_ENVIRONMENT=$client uv sync --directory "$here/.." --locked --only-group smoke --managed-python \
    || fail "the client for the smoke test could not be installed"
  cp "$here/../tests/smoke/check_server.py" "$client/"
  if [ ! -e "$new/.prepared" ]; then
    uv sync --directory "$new" --locked --no-dev --managed-python --compile-bytecode \
      || fail "the dependencies could not be installed"
    uv run --directory "$new" --locked --isolated --only-group docs --managed-python mkdocs build --strict \
      || fail "the doc site could not be built"
    # Last, because it shows that everything is there. It also says which branch this follows.
    echo "$1" > "$new/.prepared.new"
    mv "$new/.prepared.new" "$new/.prepared"
  fi
  if has_containers; then
    as_server env HOME=/var/lib/minicloud-containers XDG_RUNTIME_DIR=/run/user/65535 \
      TMPDIR=/var/lib/minicloud-containers "$new/.venv/bin/python" -m minicloud build-runtime \
      || fail "the images for containers could not be built"
  fi
}

check_machine() {
  local version
  # Otherwise, changing the link would not change what runs.
  [[ $(systemctl show --property ExecStart --value minicloud) == *"path=$current/.venv/bin/python "* ]] \
    || fail "the service doesn't run $current/.venv/bin/python. Look at: systemctl cat minicloud"
  if [ "$moving" = yes ]; then
    if mountpoint --quiet "$current"; then fail "$current is a separate file system, so it can't be replaced by a link"; fi
    # Not every file system can do this.
    rm -rf "$clone.try" "$clone.link"
    mkdir "$clone.try"
    ln -s "$clone.try" "$clone.link"
    exchange "$clone.try" "$clone.link" || fail "$current can't be replaced by a link"
    rm "$clone.try"
    rmdir "$clone.link"
  fi
  if has_containers; then
    version=$(podman --version | grep -o '[0-9]*' | head -n 1)
    if ((version < 5)); then warn "Podman $version is untested. Mini cloud needs version 5 or later"; fi
    version=$(systemctl --version | head -n 1 | cut -d ' ' -f 2)
    if ((version < 254)); then warn "systemd $version is too old for containers. They need version 254 or later"; fi
  fi
}

# The installed units that the new version has a different copy of. One that is a link to
# /opt/minicloud changes by itself.
outdated_units() {
  local file name
  for file in "$new"/deploy/*.service "$new"/deploy/*.timer; do
    name=${file##*/}
    if [ -f "$units/$name" ] && [ ! -L "$units/$name" ] && ! cmp --quiet "$file" "$units/$name"; then
      echo "$name"
    fi
  done
}

# Whether an installed unit is a copy of ours, from any version. Older versions of upgrade.sh didn't
# update all of them.
is_ours() {
  local hash
  hash=$(git hash-object --no-filters "$units/$1")
  cmp --quiet "$units/$1" "$current/deploy/$1" \
    || git -C "$new" log --all -m --format= --raw --no-abbrev -- "deploy/$1" | grep "$hash" > /dev/null
}

check_units() {
  local name
  for name in $(outdated_units); do
    if ! is_ours "$name"; then
      diff --unified "$units/$name" "$new/deploy/$name" >&2 || true
      fail "$units/$name was edited, and the new version would replace it. Undo that, and put your changes in: systemctl edit $name"
    fi
  done
  # Someone may have changed the ports in it, so it is never replaced.
  local rules=minicloud-firewall.nft
  if [ -e "/etc/$rules" ] && ! cmp --quiet "$current/deploy/$rules" "$new/deploy/$rules" \
    && ! cmp --quiet "/etc/$rules" "$new/deploy/$rules"; then
    warn "The new version has other firewall rules. Look at the differences, and change /etc/$rules yourself:"
    diff --unified "/etc/$rules" "$new/deploy/$rules" >&2 || true
  fi
}

# The new version upgrades copies of the databases, and reads the settings.
check_data() {
  if grep --quiet check-upgrade "$new/src/minicloud/__main__.py"; then
    # systemd replaces the variable, and splits it into words.
    # shellcheck disable=SC2016
    changes=$(with_settings "$new/.venv/bin/python" -m minicloud check-upgrade --data-dir "$data" '$MINICLOUD_OPTIONS') \
      || fail "the new version can't use the current data or settings"
  elif ! git -C "$new" diff --quiet "$old_commit" "$new_commit" -- 'src/minicloud/*/schema.py'; then
    changes="unknown, because $new_name can't tell"
  fi
  if [ -z "$changes" ]; then return; fi
  warn "$new_name changes the format of the data:"
  warn "$changes"
  warn "Once it has started, going back needs a backup, and loses everything written since then."
  # Nobody can answer if this isn't run by hand.
  if [ -t 0 ]; then
    local answer
    read -r -p "Continue? [y/N] " answer
    [[ $answer == [yY]* ]] || fail "you chose not to continue"
  fi
}

# Whatever works now has to work afterwards.
note_what_works() {
  local functions=()
  if has_containers; then functions=(--functions); fi
  if is_healthy; then
    works=$(with_settings "$client/bin/python" "$client/check_server.py" note "$(address --port 9000)" "${functions[@]}") \
      || fail "the smoke test could not be tried on the version that is running"
  else
    warn "The server doesn't work now, so there will be no smoke test. Only the health check has to pass."
  fi
}

make_backup() {
  local file
  # The date comes first, because the newest one is found by its name.
  file=$backups/$(date +%Y-%m-%d-%H%M%S)-before-${new##*/}.tar
  as_server "$current/.venv/bin/python" -m minicloud backup --data-dir "$data" \
    --min-free-mib "$(option --min-free-mib 1024)" "$file" || fail "the backup failed"
  backup=$file
}

# --- The change itself ---

# Notes on the disk what --recover needs to know. The stage is for a machine that has lost power, and
# starts whichever version is there.
save_stage() {
  printf '%s\n' "$1" "$old" "$new" "$moving" "$restoring" "$backup" "$changes" > "$unfinished.new"
  mv "$unfinished.new" "$unfinished"
  # On the disk before anything else changes, in case the power fails.
  sync --file-system "$releases"
}

is_switched() {
  [ -L "$current" ] && [ "$(readlink "$current")" = "$new" ]
}

# Puts two files or directories in each other's place at once, so that neither is ever missing.
exchange() {
  "$client/bin/python" -I -c '
import ctypes, os, sys

libc = ctypes.CDLL(None, use_errno=True)
AT_FDCWD, RENAME_EXCHANGE = -100, 2
first, second = map(os.fsencode, sys.argv[1:])
if libc.renameat2(AT_FDCWD, first, AT_FDCWD, second, RENAME_EXCHANGE):
    sys.exit(f"can not exchange {sys.argv[1:]}: {os.strerror(ctypes.get_errno())}")
' "$1" "$2"
}

# Replaces the link at once, so that it is never missing.
link_to() {
  ln -sfn "$1" "$current.new" && mv --no-target-directory "$current.new" "$current"
}

switch_to_new() {
  if [ "$moving" = yes ]; then
    ln -s "$new" "$clone"
    exchange "$clone" "$current"
    old=$clone
  else
    link_to "$new"
  fi
}

switch_to_old() {
  if [ "$moving" = no ]; then
    link_to "$old"
  elif is_switched; then
    exchange "$clone" "$current" && rm "$clone"
  else
    rm -f "$clone"
  fi
}

save_old_units() {
  local name
  rm -rf "$old_units"
  install -d "$old_units"
  for name in $(outdated_units); do cp -p "$units/$name" "$old_units/"; done
}

# Copies the units in a directory to where systemd finds them, if the names are in the second one.
install_units() {
  local file name
  for file in "$old_units"/*; do
    name=${file##*/}
    if [ -e "$file" ]; then cp "$1/$name" "$units/" || return; fi
  done
  systemctl daemon-reload || return
  for file in "$old_units"/*.timer; do
    # One that is running keeps its old times otherwise.
    if [ -e "$file" ]; then systemctl try-restart "${file##*/}"; fi
  done
}

# --- Whether the server works ---

is_healthy() {
  [ "$(curl --silent --max-time 2 "$(address --management-port 9001)/health")" = ok ]
}

wait_until_healthy() {
  for _ in $(seq 60); do
    if is_healthy; then return 0; fi
    sleep 1
  done
  return 1
}

# One "ok" isn't enough, because systemd keeps starting a server that crashes.
stays_healthy() {
  local process
  process=$(systemctl show --property MainPID --value minicloud)
  sleep 15
  [ "$(systemctl show --property MainPID --value minicloud)" = "$process" ] && is_healthy
}

check_new_version() {
  wait_until_healthy || fail "the new version's health check didn't say ok within a minute"
  stays_healthy || fail "the new version stopped soon after it had started"
  if [ -n "$works" ]; then
    echo "$works" > "$checks/input"
    with_settings "$client/bin/python" "$client/check_server.py" check "$(address --port 9000)" \
      || fail "the smoke test failed"
  fi
}

# --- When something went wrong. The trap calls these, and errors don't end them ---

go_back() {
  warn "Putting $old_name back."
  if [ "$restoring" = no ]; then systemctl stop minicloud; fi
  if ! switch_to_old || ! install_units "$old_units"; then
    warn "THAT FAILED TOO, so the server may be stopped. Solve what is above, and run upgrade.sh again."
    record "going back failed" "$reason"
    return
  fi
  rm -f "$unfinished"
  if [ "$restoring" = no ]; then
    systemctl start minicloud
    if ! wait_until_healthy; then
      warn "$old_name is back, BUT ITS HEALTH CHECK DOESN'T SAY OK. See: journalctl -u minicloud"
      record "went back, but the old version is not healthy" "$reason"
      return
    fi
  fi
  warn "$old_name is back, and nothing that was written is lost."
  record "went back" "$reason"
}

# Restoring loses data, so someone has to decide that.
explain_restoring() {
  local back="ln -sfn $old $current"
  if [ "$moving" = yes ]; then back="rm $current; mv $clone $current"; fi
  record "failed, and needs someone to decide" "$reason"
  rm -f "$unfinished"
  cat >&2 <<END
$new_name is still installed. It may have changed the format of the data, and $old_name can't use it
then. If a newer version solves the problem, install that. Otherwise, these commands go back to
$old_name and to the backup from before the upgrade. EVERYTHING WRITTEN SINCE THEN IS LOST:

(
set -e
cd /
systemctl stop minicloud
$back
find $old_units -type f -exec cp {} $units/ ';'
systemctl daemon-reload
install -d -o minicloud -g minicloud -m 700 $data.restored
runuser -u minicloud -- $current/.venv/bin/python -m minicloud restore --data-dir $data.restored $backup
mv $data "$data.before-\$(date +%Y-%m-%d-%H%M%S)"
mv $data.restored $data
systemctl start minicloud
)
END
}

# shellcheck disable=SC2329 # The trap calls it.
finish() {
  local status=$?
  trap - EXIT
  # Nothing may stop this halfway.
  trap '' HUP INT TERM PIPE
  set +e
  if [ "$stage" = finished ]; then exit "$status"; fi
  warn "The upgrade failed: $reason."
  if [ "$stage" = preparing ]; then
    warn "Nothing was changed, and the server was not stopped."
    record "failed before the change" "$reason"
  elif [ -z "$changes" ] || [ "$stage" = stopping ] || ! is_switched; then
    go_back
  else
    explain_restoring
  fi
  exit 1
}

# shellcheck disable=SC2329 # The traps call it.
interrupted() {
  reason="it was interrupted"
  exit "$1"
}

# Something ended this script, or the machine, between stopping the server and the last check.
recover() {
  {
    read -r stage
    read -r old
    read -r new
    read -r moving
    read -r restoring
    read -r backup
    # The last, because it can have several lines.
    changes=$(cat)
  } < "$unfinished"
  if [ "$moving" = yes ] && is_switched; then old=$clone; fi
  name_versions
  reason="the change from $old_name to $new_name was interrupted"
  # Whoever ran it may have been using the new version since then.
  if ! is_switched || { [ "$restoring" = no ] && ! wait_until_healthy; }; then exit 1; fi
  stage=finished
  warn "The change from $old_name to $new_name was interrupted, but $new_name is there. There was no smoke test."
  record "interrupted, but the new version is there" ""
  rm -f "$unfinished"
}

# --- Afterwards ---

# Keeps this version and the two that were used before it, and three backups.
remove_old() {
  local path
  # Sorted by when they were last used, which these say.
  if [ -e "$old/.prepared" ]; then touch --date="1 second ago" "$old/.prepared"; fi
  touch "$new/.prepared"
  for path in "$releases"/*/.git; do
    # A version that was never finished.
    if [ -f "$path" ] && [ ! -e "${path%.git}.prepared" ]; then rm -rf "${path%/.git}"; fi
  done
  find "$releases" -mindepth 2 -maxdepth 2 -name .prepared -printf '%T@ %h\n' \
    | sort --reverse --numeric-sort | tail -n +4 | cut -d ' ' -f 2- \
    | while read -r path; do rm -rf "$path"; done
  git -C "$releases/repository" worktree prune
  # Only those that this script made.
  find "$backups" -maxdepth 1 -type f -regextype posix-extended \
    -regex '.*/[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}-before-[^/]*\.tar' \
    | sort --reverse | tail -n +4 | while read -r path; do rm -f "$path"; done
}

main() {
  trap finish EXIT
  trap 'interrupted 129' HUP
  trap 'interrupted 130' INT
  trap 'interrupted 141' PIPE
  trap 'interrupted 143' TERM
  here=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
  if [ "$1" = --recover ]; then
    recover
    return
  fi
  new=$1
  restoring=$3
  old=$(realpath "$current")
  if [ ! -L "$current" ]; then moving=yes; fi
  name_versions
  if [ "$moving" = yes ] && { [ -e "$clone" ] || [ -L "$clone" ]; }; then
    fail "$clone exists, but $current has to go there. Move it somewhere else"
  fi

  prepare "$2"
  check_machine
  check_units
  if [ "$restoring" = no ]; then
    check_data
    note_what_works
  fi
  make_backup

  save_old_units
  save_stage stopping
  stage=stopping
  if [ "$restoring" = no ]; then
    echo "Stopping the server, to change from $old_name to $new_name"
    systemctl stop minicloud || fail "the server could not be stopped"
  fi
  # From here on, the machine would start the new version after a power cut.
  save_stage started
  switch_to_new
  install_units "$new/deploy"
  if [ "$restoring" = yes ]; then
    stage=finished
    rm -f "$unfinished"
    record "installed, to restore a backup" ""
    echo "Installed $new_name, but the server was not restarted. Now restore a backup that this" \
      "version or an older one made. $old_name made the newest one, $backup, so don't use that"
    return
  fi
  stage=started
  systemctl start minicloud || fail "the new version could not be started"
  check_new_version

  stage=finished
  rm -f "$unfinished"
  record "succeeded" ""
  remove_old || warn "Some old versions or backups could not be removed"
  echo "Changed from $old_name to $new_name. The backup from before is $backup"
}

main "$@"
