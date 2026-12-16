#!/usr/bin/env bash
# PreToolUse hook of the developer sub-agent (.claude/agents/developer.md).
# Blocks the Bash commands that agent must never run: pushing, any GitHub CLI
# call, and bypassing or forcing Git. Exit code 2 blocks the call and shows
# stderr to the agent. The main session is not affected: the hook is declared
# in the sub-agent's frontmatter only.
set -euo pipefail

command=$(python3 -I -c 'import json, sys; print(json.load(sys.stdin).get("tool_input", {}).get("command", ""))')

block() {
    echo "Blocked for the developer sub-agent: $1. Report it to the supervising session instead." >&2
    exit 2
}

if grep -Eq '(^|[^[:alnum:]_])git([[:space:]].*)?[[:space:]]push([[:space:]]|$)' <<<"$command"; then
    block "git push"
fi
if grep -Eq '(^|[^[:alnum:]_./-])gh([[:space:]]|$)' <<<"$command"; then
    block "GitHub CLI (gh)"
fi
if grep -Eq -- '--no-verify|--force([[:space:]=]|$)|--force-with-lease' <<<"$command"; then
    block "--no-verify or --force"
fi
exit 0
