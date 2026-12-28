#!/bin/bash
# Upgrades Mini cloud to the newest version of the branch that is checked out in /opt/minicloud.
# If something fails before the new version starts, it puts the old one back. Run as root. See
# docs/operations.md.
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

# shellcheck disable=SC2329 # The trap below calls it.
put_back() {
  trap - EXIT
  echo "The upgrade failed. Putting $old back. The service was not restarted." >&2
  git reset --quiet --keep "$old"
  install_dependencies
  build_docs
  exit 1
}

# Bash reads a script while running it, and git replaces this file. A function is read as a whole.
main() {
  if [ "$(id -u)" != 0 ]; then echo "run this as root" >&2; exit 1; fi
  cd /opt/minicloud
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "/opt/minicloud has changes of its own. Undo them first" >&2
    exit 1
  fi
  git fetch --quiet
  old=$(git rev-parse HEAD)

  # With the old version, so before its files are replaced.
  local backup health
  backup=/var/backups/minicloud/$(date +%Y-%m-%d-%H%M%S).tar
  install -d -o minicloud -g minicloud -m 700 /var/backups/minicloud
  (cd / && runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud backup --data-dir /var/lib/minicloud "$backup")

  trap put_back EXIT
  git merge --quiet --ff-only '@{upstream}'
  install_dependencies
  build_docs
  # Only if this machine runs functions or databases
  if command -v podman > /dev/null && grep -q '^minicloud:' /etc/subuid; then
    (cd / && runuser -u minicloud -- env HOME=/var/lib/minicloud-containers XDG_RUNTIME_DIR=/run/user/65535 TMPDIR=/var/lib/minicloud-containers /opt/minicloud/.venv/bin/python -m minicloud build-runtime)
  fi
  trap - EXIT

  cp deploy/minicloud.service /etc/systemd/system/
  systemctl daemon-reload
  systemctl restart minicloud

  health=http://$(option --host 127.0.0.1):$(option --management-port 9001)/health
  for _ in $(seq 60); do
    if [ "$(curl --silent --max-time 2 "$health")" = ok ]; then
      echo "Upgraded from $old to $(git rev-parse HEAD). The backup from before is $backup"
      exit 0
    fi
    sleep 1
  done
  echo "The new version is installed, but $health doesn't say ok. See: journalctl -u minicloud" >&2
  echo "The old version was $old, and the backup from before is $backup" >&2
  exit 1
}

main
