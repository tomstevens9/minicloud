#!/bin/bash
# Changes the version of Mini cloud that this machine runs:
#
#   upgrade.sh           the newest version of the branch that is installed
#   upgrade.sh 0.2.0     that release, which can be older than what is installed
#   upgrade.sh main      the newest version of that branch, for example after using a release
#
# With --before-restoring, it doesn't restart the server, because the version needs a backup to be
# restored first. Run as root. See docs/operations.md.
#
# This chooses the version and gets its files. Then switch-release.sh, which comes with the new
# version, does the rest.
set -euo pipefail
# The server's user has to read what this creates.
umask 022

# A link to the version in use. Before the first upgrade with this script, it is a git clone.
current=/opt/minicloud
# Has a directory for each version, and a repository that they share.
releases=/opt/minicloud-releases
repository=$releases/repository

fail() {
  echo "$*" >&2
  exit 1
}

in_repository() {
  git -C "$repository" "$@"
}

# What to call a commit: its release, if it has one.
describe() {
  in_repository describe --tags --always "$1"
}

# The first time, copy the clone's repository with its settings, so that the clone can stay as it is.
prepare_repository() {
  install -d -m 755 "$releases"
  if [ ! -e "$repository" ]; then
    rm -rf "$repository.new"
    cp -a "$current/.git" "$repository.new"
    rm -f "$repository.new/index"
    git -C "$repository.new" config core.bare true
    mv "$repository.new" "$repository"
  fi
  # The clone may have been changed since then, if an earlier upgrade failed.
  if [ ! -L "$current" ]; then in_repository fetch --quiet "$current" HEAD; fi
}

# Whether an earlier upgrade installed all of this commit in the directory, and it is unchanged.
is_prepared() {
  [ -e "$1/.prepared" ] \
    && [ "$(git -C "$1" rev-parse HEAD)" = "$2" ] \
    && [ -z "$(git -C "$1" status --porcelain --untracked-files=no)" ]
}

# A tag alone is not a release. The release workflow makes one only if the checks passed.
require_published() {
  local url
  url=$(in_repository config --get remote.origin.url)
  if [[ $url =~ ^(https://|ssh://git@|git@)github\.com[:/]([^/]+/[^/]+)$ ]]; then
    curl --silent --show-error --fail --max-time 30 --output /dev/null \
      "https://api.github.com/repos/${BASH_REMATCH[2]%.git}/releases/tags/$1" \
      || fail "$1 is not a published release on GitHub, or GitHub can't be asked. Nothing was changed"
  fi
}

main() {
  local argument wanted="" restoring=no
  for argument in "$@"; do
    case $argument in
      --before-restoring) restoring=yes ;;
      -*) echo "usage: upgrade.sh [VERSION or BRANCH] [--before-restoring]" >&2; exit 2 ;;
      *) wanted=$argument ;;
    esac
  done
  [ "$(id -u)" = 0 ] || fail "run this as root"
  local here
  here=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
  cd /
  # The same lock as offsite-backup.sh, which uses the files that this replaces. switch-release.sh
  # inherits it.
  exec 9> /run/minicloud-offsite.lock
  flock --nonblock 9 || fail "an off-site backup or another upgrade is running"
  # If this script or the machine was stopped at the worst moment, deal with that first.
  if [ -e "$releases/unfinished" ]; then
    bash "$here/switch-release.sh" --recover || fail "Once the server works, run this again"
  fi
  [ -L "$current" ] || [ -d "$current/.git" ] \
    || fail "$current is not a git clone. See \"Upgrading\" in docs/operations.md"
  if [ -n "$(git -C "$current" status --porcelain --untracked-files=no)" ]; then
    fail "$current has changes of its own. Undo them first"
  fi
  prepare_repository

  local old branch
  old=$(git -C "$current" rev-parse HEAD)
  if [ -L "$current" ]; then
    branch=$(cat "$current/.prepared")
  else
    branch=$(git -C "$current" symbolic-ref --quiet --short HEAD || true)
  fi
  local fetched=yes
  in_repository fetch --quiet || fetched=no
  if [ -z "${wanted:=$branch}" ]; then
    fail "$(describe "$old") is installed, not a branch. Say which version to change to. The newest is" \
      "$(in_repository for-each-ref --count=1 --sort=-version:refname --format='%(refname:short)' 'refs/tags/v*')"
  fi

  local target name follow=""
  if [[ $wanted =~ ^v?[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    name=v${wanted#v}
    if [ "$fetched" = yes ]; then in_repository fetch --quiet --tags; fi
    target=$(in_repository rev-parse --verify --quiet "refs/tags/$name^{commit}" || true)
  else
    follow=$wanted
    target=$(in_repository rev-parse --verify --quiet "$wanted@{upstream}" \
      || in_repository rev-parse --verify --quiet "refs/remotes/origin/$wanted" || true)
    name=${wanted//\//-}-${target:0:12}
  fi
  [ -n "$target" ] || fail "there is no version or branch $wanted"
  local new=$releases/$name prepared=no
  if is_prepared "$new" "$target"; then prepared=yes; fi
  # Without the internet, only a release that is still here can be installed.
  if [ "$fetched" = no ] && { [ "$prepared" = no ] || [ -n "$follow" ]; }; then
    fail "the new version could not be fetched. Nothing was changed"
  fi
  if [ -L "$current" ] && [ "$(readlink "$current")" = "$new" ]; then
    echo "$name is installed already"
    exit 0
  fi

  local forward=no
  if in_repository merge-base --is-ancestor "$old" "$target"; then forward=yes; fi
  if [ "$forward" = no ] && [ -n "$branch" ] && [ "$follow" = "$branch" ]; then
    fail "the branch $branch doesn't have the version that is installed, $(describe "$old"). Nothing was changed"
  fi
  # An older version can't read what a newer one has written. These files define the format of the data.
  if [ "$restoring" = no ] && [ "$forward" = no ] \
    && ! in_repository diff --quiet "$target" "$old" -- 'src/minicloud/*/schema.py'; then
    echo "The format of the data has changed since $wanted, so it can't use the current data." >&2
    fail "Nothing was changed. See \"Going back\" in docs/operations.md"
  fi

  if [ "$prepared" = no ]; then
    if [ -z "$follow" ]; then require_published "$name"; fi
    # Whatever an interrupted upgrade left there.
    rm -rf "$new"
    in_repository worktree prune
    in_repository worktree add --quiet --detach "$new" "$target"
  fi
  # So that a release's own steps apply when it is installed. An older one may lack some.
  local script=$here/switch-release.sh
  if [ "$forward" = yes ] && [ -e "$new/deploy/switch-release.sh" ]; then
    script=$new/deploy/switch-release.sh
  fi
  exec bash "$script" "$new" "$follow" "$restoring"
}

main "$@"
