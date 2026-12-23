#!/bin/sh
# Writes the list of allowed domains, then starts the proxy.
set -eu
umask 077
# What Claude Code needs to work and to sign in (its documentation, "network-config").
set -f
: >/tmp/allowed-domains
for domain in api.anthropic.com claude.ai claude.com platform.claude.com ${SWAIRM_ALLOWED_DOMAINS:-}; do
	if ! printf '%s\n' "$domain" | LC_ALL=C grep -Eqx '\.?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*'; then
		echo "SWAIRM_ALLOWED_DOMAINS: \"$domain\" is not a domain name in lowercase." >&2
		exit 1
	fi
	# Squid refuses a name listed twice.
	grep -Fqx -e "$domain" /tmp/allowed-domains || printf '%s\n' "$domain" >>/tmp/allowed-domains
done
exec squid -N -f /etc/swairm/squid.conf
