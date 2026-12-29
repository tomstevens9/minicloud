#!/bin/bash
# Replaces the version of Mini cloud in /opt/minicloud, and restarts it:
#
#   upgrade.sh           the newest version of the branch that is checked out
#   upgrade.sh 0.2.0     that release, which can be older than what is installed
#   upgrade.sh main      the newest version of that branch, for example after using a release
#
# With --before-restoring, it doesn't restart the server, because the version needs a backup to be
# restored first. If something fails before the new version starts, it puts the old one back. Run as
# root. See docs/operations.md.
set -euo pipefail

export UV_PYTHON_INSTALL_DIR=/opt/minicloud-python

install_dependencies() {
  uv sync --locked --no-dev --managed-python --compile-bytecode
}

build_docs() {
  uv run --locked --isolated --only-group docs --managed-python mkdocs build --strict
}

# The value of a command line option in the settings, or the default.
option() {
  local options word previous="" value=$2
  options=$(sed -n 's/^MINICLOUD_OPTIONS=//p' /etc/minicloud/minicloud.env | tail -n 1 | tr -d "\"'")
  for word in $options; do
    case $word in "$1="*) value=${word#*=} ;; esac
    if [ "$previous" = "$1" ]; then value=$word; fi
    previous=$word
  done
  echo "$value"
}

# What to call a commit: its release, if it has one.
describe() {
  git describe --tags --always "$1"
}

# shellcheck disable=SC2329 # The trap below calls it.
put_back() {
  trap - EXIT
  echo "The upgrade failed. Putting $(describe "$old") back. The service was not restarted." >&2
  if [ -n "$branch" ]; then git switch --quiet "$branch"; else git switch --quiet --detach "$old"; fi
  git reset --quiet --keep "$old"
  install_dependencies
  build_docs
  exit 1
}

# Bash reads a script while running it, and git replaces this file. A function is read as a whole.
main() {
  local argument wanted="" restoring=no
  for argument in "$@"; do
    case $argument in
      --before-restoring) restoring=yes ;;
      -*) echo "usage: upgrade.sh [VERSION or BRANCH] [--before-restoring]" >&2; exit 2 ;;
      *) wanted=$argument ;;
    esac
  done
  if [ "$(id -u)" != 0 ]; then echo "run this as root" >&2; exit 1; fi
  # The same lock as offsite-backup.sh, which uses the files that this replaces.
  exec 9> /run/minicloud-offsite.lock
  flock --nonblock 9 || { echo "an off-site backup or another upgrade is running" >&2; exit 1; }
  cd /opt/minicloud
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "/opt/minicloud has changes of its own. Undo them first" >&2
    exit 1
  fi
  git fetch --quiet
  old=$(git rev-parse HEAD)
  branch=$(git symbolic-ref --quiet --short HEAD || true)
  if [ -z "${wanted:=$branch}" ]; then
    echo "$(describe HEAD) is installed, not a branch. Say which version to change to. The newest is" \
      "$(git for-each-ref --count=1 --sort=-version:refname --format='%(refname:short)' 'refs/tags/v*')" >&2
    exit 1
  fi

  local target tag=""
  if [[ $wanted =~ ^v?[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    tag=v${wanted#v}
    git fetch --quiet --tags
    target=$(git rev-parse --verify --quiet "refs/tags/$tag^{commit}" || true)
  else
    target=$(git rev-parse --verify --quiet "$wanted@{upstream}" ||
      git rev-parse --verify --quiet "refs/remotes/origin/$wanted" || true)
  fi
  if [ -z "$target" ]; then echo "there is no version or branch $wanted" >&2; exit 1; fi

  # Updating a branch only ever goes forward. Anything else may go back to a version that can't read
  # what the current one has written. These files define the format of the data.
  if [ "$restoring" = no ] && [ "$wanted" != "$branch" ] &&
    ! git merge-base --is-ancestor "$old" "$target" &&
    ! git diff --quiet "$target" "$old" -- 'src/minicloud/*/schema.py'; then
    echo "The format of the data has changed since $wanted, so it can't use the current data." >&2
    echo "Nothing was changed. See \"Going back\" in docs/operations.md" >&2
    exit 1
  fi

  # With the old version, so before its files are replaced.
  local backup health host
  backup=/var/backups/minicloud/$(date +%Y-%m-%d-%H%M%S).tar
  install -d -o minicloud -g minicloud -m 700 /var/backups/minicloud
  (cd / && runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud backup --data-dir /var/lib/minicloud --min-free-mib "$(option --min-free-mib 1024)" "$backup")

  trap put_back EXIT
  if [ -n "$tag" ]; then
    git switch --quiet --detach "$tag"
  else
    git switch --quiet "$wanted"
    git merge --quiet --ff-only '@{upstream}'
  fi
  install_dependencies
  build_docs
  # Only if this machine runs functions or databases
  if command -v podman > /dev/null && grep -q '^minicloud:' /etc/subuid; then
    (cd / && runuser -u minicloud -- env HOME=/var/lib/minicloud-containers XDG_RUNTIME_DIR=/run/user/65535 TMPDIR=/var/lib/minicloud-containers /opt/minicloud/.venv/bin/python -m minicloud build-runtime)
  fi
  trap - EXIT

  cp deploy/minicloud.service /etc/systemd/system/
  systemctl daemon-reload
  if [ "$restoring" = yes ]; then
    echo "Installed $(describe HEAD), but the server was not restarted. Now restore a backup that this" \
      "version or an older one made. $(describe "$old") made the newest one, $backup, so don't use that"
    exit 0
  fi
  systemctl restart minicloud

  host=$(option --host 127.0.0.1)
  # In a URL, an IPv6 address needs brackets.
  if [[ $host == *:* ]]; then host="[$host]"; fi
  health=http://$host:$(option --management-port 9001)/health
  for _ in $(seq 60); do
    if [ "$(curl --silent --max-time 2 "$health")" = ok ]; then
      echo "Changed from $(describe "$old") to $(describe HEAD). The backup from before is $backup"
      exit 0
    fi
    sleep 1
  done
  echo "The new version is installed, but $health doesn't say ok. See: journalctl -u minicloud" >&2
  echo "The old version was $(describe "$old"), and the backup from before is $backup" >&2
  exit 1
}

main "$@"
