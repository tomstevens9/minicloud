#!/bin/bash
# Gives the minicloud user a range of user and group IDs, which rootless Podman runs containers as.
# Does nothing if it has one. Run as root. See docs/operations.md.
set -euo pipefail

# How many IDs there are. Inside a container, such as an LXC one, there may be only 65,536.
available=$(awk '{ if ($1 + $3 > last) last = $1 + $3 } END { print last }' /proc/self/uid_map)

for file in /etc/subuid /etc/subgid; do
  touch "$file"
  if grep -q '^minicloud:' "$file"; then
    continue
  fi
  # After every range that is taken, and above the IDs of ordinary users.
  start=$(awk -F: '$2 + $3 > next_id { next_id = $2 + $3 } END { print next_id + 0 }' "$file")
  if [ "$available" -ge 200000 ]; then
    count=65536
    if [ "$start" -lt 100000 ]; then start=100000; fi
  else
    count=40000
    if [ "$start" -lt 20000 ]; then start=20000; fi
  fi
  if [ $((start + count)) -gt "$available" ]; then
    echo "there are not enough free IDs for minicloud in $file" >&2
    exit 1
  fi
  # Otherwise, a last line that isn't finished would run into the new one.
  if [ -n "$(tail -c 1 "$file")" ]; then echo >> "$file"; fi
  echo "minicloud:$start:$count" >> "$file"
done
