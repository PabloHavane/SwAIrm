#!/usr/bin/env bash
# PreToolUse hook of every session (.claude/settings.json): runs session_guard.py.
# Fails closed: any error (missing Python, crash) blocks the call with exit code 2,
# since Claude Code treats other non-zero codes as non-blocking.
python3 -I "$(dirname "${BASH_SOURCE[0]}")/session_guard.py"
status=$?
if [ "$status" -ne 0 ]; then
    [ "$status" -eq 2 ] || echo "Blocked by the session guard: guard error ($status)." >&2
    exit 2
fi
exit 0
