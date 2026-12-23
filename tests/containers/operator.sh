#!/bin/bash
# Checks on real containers what operator/ promises (docs/operators/containers.md). Run by CI.
# Uses a project of its own, and deletes its volumes at the end.
set -euo pipefail
cd "$(dirname "$0")/../.."
export SWAIRM_AGENT=ci-check
compose() {
	docker compose --project-name swairm-agent-ci-check --file operator/compose.yml "$@"
}
agent() { compose run --rm -T agent "$@" </dev/null; }
check() { echo "ok: $1"; }
refuse() { echo "FAILED: $1" >&2; exit 1; }
trap 'compose logs --tail 50 || true; compose --profile agent --profile setup down --volumes' EXIT

compose --profile agent --profile setup build
printf 'swairm.example.org\nswd_ci-only-token\n1\nyes\n' | compose run --rm -T setup
compose up --detach --wait egress
compose up --detach daemon

! agent grep -rqs swd_ci-only-token /home /srv /etc /tmp /run /app || refuse "the agent finds the token"
agent sh -c 'test ! -e ~/.config/swairm/policy.toml && test ! -e ~/.config/swairm/server' \
	|| refuse "the agent sees the daemon's settings"
check "neither the token nor the policy is in the agent's container"

agent sh -c '! touch /app/.venv/x /etc/claude-code/x /usr/local/bin/x 2>/dev/null' || refuse "the agent can change its image"
test "$(agent id -u)" = 10011
agent sh -c 'grep -q "^CapEff:.*0000000000000000$" /proc/self/status' || refuse "the agent has capabilities"
agent claude --version | grep -F 2.1.352
check "the agent runs without privilege, on a read-only image"

status() { agent curl --silent --output /dev/null --max-time 20 --write-out "%{http_connect} %{http_code}" "$@" || true; }
[[ $(status https://api.anthropic.com/) == 200\ * ]] || refuse "the allowed domain is out of reach"
[[ $(status https://example.org/) == 403\ * ]] || refuse "another domain is within reach"
[[ $(status https://1.1.1.1/) == 403\ * ]] || refuse "a bare address is within reach"
[[ $(status https://api.anthropic.com:8443/) == 403\ * ]] || refuse "another port is within reach"
[[ $(status --proxy http://egress:3128 http://api.anthropic.com/) == *403 ]] || refuse "plain HTTP is within reach"
! agent curl --silent --max-time 5 --noproxy '*' https://1.1.1.1/ || refuse "the agent goes around the proxy"
! agent getent hosts example.org || refuse "the agent resolves names by itself"
gateway=$(docker network inspect swairm-agent-ci-check_agent --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}')
[ -z "$gateway" ] || ! agent curl --silent --max-time 5 --noproxy '*' "telnet://$gateway:22" \
	|| refuse "the agent reaches this machine"
check "the agent reaches the allowed domains only"

request() {
	printf '%s\n' \
		'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"ci","version":"0"}}}' \
		'{"jsonrpc":"2.0","method":"notifications/initialized"}' \
		'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"wait_for_task","arguments":{"timeout_seconds":1}}}'
	sleep 8
}
answer=$(request | compose run --rm -T agent swairm-daemon mcp)
grep -q '"id":2' <<<"$answer" && ! grep -q '"isError":true' <<<"$answer" || refuse "the tools do not answer: $answer"
compose logs daemon | grep -q "An agent connected from its own container" || refuse "the daemon does not see the agent's container"
request | compose exec -T daemon swairm-daemon mcp >/dev/null || true
compose logs daemon | grep -q "Refused an agent that runs in the daemon's container" || refuse "an agent may run next to the token"
check "the daemon serves the agent of the other container only"

./agent.sh pause
./agent.sh resume
compose run --rm --detach agent sleep 600 >/dev/null
./agent.sh stop
for _ in $(seq 20); do
	running=$(docker ps --quiet --filter label=com.docker.compose.project=swairm-agent-ci-check --filter label=com.docker.compose.service=agent)
	running+=$(compose ps --quiet --status running daemon)
	[ -n "$running" ] || break
	sleep 1
done
[ -z "$running" ] || refuse "the emergency stop leaves something running"
check "the emergency stop ends the daemon and the agent"
