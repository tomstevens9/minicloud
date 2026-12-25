#!/bin/sh
# Asks the user before Claude changes a committed file in tests/acceptance, which is the contract.
# New files that are still being drafted are not affected.
set -eu

path=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["tool_input"]["file_path"])')

case $path in
*/tests/acceptance/*) ;;
*) exit 0 ;;
esac

# Fails if the last commit doesn't have the file.
git -C "$(dirname "$path")" cat-file -e "HEAD:./$(basename "$path")" 2>/dev/null || exit 0

cat <<'JSON'
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "ask",
    "permissionDecisionReason": "This changes a committed acceptance test. Approved tests are the contract, so allow it only if you agree that the test should change."
  }
}
JSON
