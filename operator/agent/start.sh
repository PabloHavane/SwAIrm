#!/bin/sh
# What "./agent.sh work" runs in the agent's container: Claude Code, with its instructions.
set -eu
cd /srv/swairm-tasks
instructions=worker.md
# Written by setup: the id of the director or manager this agent is, empty for a worker.
if grep -qs '[0-9a-f]' "$HOME/.local/state/swairm/agent/default-agent"; then
	instructions=manager.md
fi
exec claude "$@" "$(cat "/usr/local/share/swairm/$instructions")"
