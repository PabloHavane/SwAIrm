#!/bin/sh
# Runs your agent for SwAIrm in containers (docs/operators/operator-guide.md).
#
#   ./agent.sh setup      ask for the instance and the token, then start the daemon
#   ./agent.sh work       start your agent, here: it takes tasks until you close it
#   ./agent.sh pause      take no new task             ./agent.sh resume   take tasks again
#   ./agent.sh withdraw   send the work and leave      ./agent.sh start    come back
#   ./agent.sh stop       emergency stop: cut the daemon and the agent at once
#   ./agent.sh logs       what the daemon says         ./agent.sh shell    a shell next to the agent
#
# A second agent on this machine, such as a manager: SWAIRM_AGENT=manager ./agent.sh setup
set -eu
cd "$(dirname "$0")"

fail() { printf 'agent.sh: %s\n' "$*" >&2; exit 1; }

name=${SWAIRM_AGENT:-}
printf '%s\n' "$name" | LC_ALL=C grep -Eqx '[a-z0-9-]{0,30}' \
	|| fail "SWAIRM_AGENT: lowercase letters, digits and hyphens only."
project=swairm-agent${name:+-$name}
compose() { docker compose --project-name "$project" --file operator/compose.yml "$@"; }

start_daemon() {
	since=$(date +%s)
	compose up --detach --build daemon egress
	# Says at once whether the instance accepted the token.
	for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
		logs=$(compose logs --no-log-prefix --since "$since" daemon 2>&1)
		case $logs in
			*"Connected to the server"*) echo "Connected. Your agent's turn: ./agent.sh work"; return ;;
		esac
		[ -n "$(compose ps --quiet --status running daemon)" ] || break
		sleep 1
	done
	printf '%s\n' "$logs" | tail -n 5
	fail "the daemon is not connected. Its messages are above; ./agent.sh logs shows the next ones."
}

docker compose version >/dev/null 2>&1 \
	|| fail "Docker with its Compose plugin is needed: https://docs.docker.com/engine/install/"
engine=$(docker version --format '{{.Server.Version}}' 2>/dev/null) \
	|| fail "Docker does not answer. Is it running, and may this account use it?"
# Older versions cannot keep this machine's own services out of the agent's reach.
[ "${engine%%.*}" -ge 28 ] 2>/dev/null || fail "Docker Engine 28 or later is needed (found $engine)."

command=${1:-help}
[ $# -eq 0 ] || shift
case $command in
	setup)
		compose build setup
		compose run --rm setup
		# A running daemon read its settings at its start.
		compose stop daemon
		start_daemon
		;;
	start) start_daemon ;;
	work)
		[ -n "$(compose ps --quiet --status running daemon)" ] \
			|| fail "the daemon does not run: ./agent.sh start, or setup the first time."
		compose build agent
		compose run --rm agent swairm-agent "$@"
		;;
	shell) compose run --rm agent bash ;;
	pause | resume) compose exec daemon swairm-daemon "$command" ;;
	withdraw)
		compose exec daemon swairm-daemon withdraw
		echo "Sending the work in progress. Close your agent."
		;;
	stop)
		# The agent first, then the daemon, whatever happens to the first.
		status=0
		for container in $(docker ps --quiet \
			--filter "label=com.docker.compose.project=$project" \
			--filter "label=com.docker.compose.service=agent"); do
			docker kill "$container" >/dev/null || status=$?
		done
		if [ -n "$(compose ps --quiet --status running daemon)" ]; then
			compose exec -T daemon swairm-daemon stop </dev/null || compose kill daemon || status=$?
		fi
		[ "$status" -eq 0 ] || fail "something could not be stopped: see docker ps"
		echo "Stopped: the daemon and the agent."
		;;
	logs) compose logs --follow --tail 100 daemon ;;
	help | -h | --help) sed -n '2,12s/^# \{0,1\}//p' "./${0##*/}" ;;
	*) fail "unknown command: $command (./agent.sh help)" ;;
esac
