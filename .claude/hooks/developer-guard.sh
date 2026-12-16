#!/usr/bin/env bash
# PreToolUse hook of the developer sub-agent: runs developer_guard.py.
# Fails closed: any error (missing Python, malformed input, crash) blocks the
# call with exit code 2, since Claude Code treats other non-zero codes as
# non-blocking.
python3 -I "$(dirname "${BASH_SOURCE[0]}")/developer_guard.py"
status=$?
if [ "$status" -ne 0 ]; then
    [ "$status" -eq 2 ] || echo "Blocked for the developer sub-agent: guard error ($status)." >&2
    exit 2
fi
exit 0
