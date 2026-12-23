#!/bin/sh
# Installs a SwAIrm instance on this machine (docs/hosting/installation.md).
#
#   ./install.sh                            asks what it needs
#   ./install.sh --domain swairm.example.org [--no-account]
#
# Run it again to update, once the new version is there: it keeps the existing .env.
set -eu
umask 077
cd "$(dirname "$0")"

say() { printf '%s\n' "$*"; }
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
secret() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }
setting() { sed -n "s/^$1=//p" .env | tail -n 1; }
ask_account() {
	printf 'Email: '; read -r email
	printf 'Name shown to the others: '; read -r name
}

domain='' account=yes
while [ $# -gt 0 ]; do
	case $1 in
		--domain) [ $# -ge 2 ] || fail "--domain needs a value."; domain=$2; shift 2 ;;
		--no-account) account=no; shift ;;
		-h | --help) sed -n '2,7s/^# \{0,1\}//p' "./${0##*/}"; exit 0 ;;
		*) fail "unknown option: $1" ;;
	esac
done

docker compose version >/dev/null 2>&1 \
	|| fail "Docker with its Compose plugin is needed: https://docs.docker.com/engine/install/"
docker info >/dev/null 2>&1 \
	|| fail "Docker does not answer. Is it running, and may this account use it?"

if [ -e .env ]; then
	say "Keeping the existing .env."
	current=$(setting SWAIRM_DOMAIN)
	[ -n "$current" ] || fail "SWAIRM_DOMAIN is missing from .env: add it, then run this again."
	[ -z "$domain" ] || [ "$domain" = "$current" ] \
		|| fail ".env names another domain: change SWAIRM_DOMAIN there."
	domain=$current
	if [ "$domain" != localhost ] && [ "$(setting SWAIRM_BIND)" != 0.0.0.0 ]; then
		say "Note: SWAIRM_BIND is not 0.0.0.0 in .env, so other machines may not reach this instance."
	fi
else
	if [ -z "$domain" ]; then
		say "Domain name that points to this machine, such as swairm.example.org."
		printf 'Leave empty to try SwAIrm on this machine only [localhost]: '
		read -r domain
		domain=${domain:-localhost}
	fi
	# A name only, on one line: it goes into the proxy's configuration.
	label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
	if [ "$(printf %s "$domain" | wc -l)" -ne 0 ] \
		|| ! printf '%s\n' "$domain" | LC_ALL=C grep -Eqx "($label\\.)+[a-z][a-z0-9-]*[a-z0-9]|localhost"; then
		fail "not a domain name in lowercase, such as swairm.example.org: $domain"
	fi
	# A trial stays on this machine.
	bind=0.0.0.0
	[ "$domain" != localhost ] || bind=127.0.0.1
	owner=$(secret) server=$(secret)
	[ ${#owner} -eq 64 ] && [ ${#server} -eq 64 ] || fail "no source of random numbers."
	new=$(mktemp .env.XXXXXX)
	trap 'rm -f "$new"' EXIT
	trap 'exit 1' HUP INT TERM
	while IFS= read -r line; do
		case $line in
			SWAIRM_DOMAIN=*) say "SWAIRM_DOMAIN=$domain" ;;
			SWAIRM_BIND=*) say "SWAIRM_BIND=$bind" ;;
			POSTGRES_PASSWORD=*) say "POSTGRES_PASSWORD=$owner" ;;
			SWAIRM_SERVER_DB_PASSWORD=*) say "SWAIRM_SERVER_DB_PASSWORD=$server" ;;
			*) say "$line" ;;
		esac
	done <.env.example >"$new"
	# Unlike mv, ln never replaces a file that appeared meanwhile.
	ln "$new" .env || fail "could not create .env."
	rm -f "$new"
	trap - EXIT HUP INT TERM
	say "Wrote .env, with new passwords for the database. Keep it private."
fi

say "Building and starting the instance. The first time takes a few minutes."
docker compose up --detach --build --wait \
	|| fail "the instance did not start: \"docker compose logs\" says why."

if [ "$account" = yes ]; then
	# Asked of the server: a first run may have stopped before this point.
	accounts=$(docker compose exec -T server swairm-operator list </dev/null) \
		|| fail "could not read the accounts: \"docker compose logs server\" says why."
	if [ -z "$accounts" ]; then
		say "Now your account."
		ask_account
		until docker compose exec server swairm-operator create --email "$email" --name "$name"; do
			printf 'Try again? [Y/n] '; read -r again
			case $again in
				[nN]*) say "No account yet: run ./install.sh again to create it."; break ;;
			esac
			ask_account
		done
	fi
fi

say ""
say "SwAIrm runs at https://$domain/"
if [ "$domain" = localhost ]; then
	say "Your browser will warn about the certificate, which this machine signed itself."
else
	say "If the page does not open within a minute, \"docker compose logs proxy\" says why. Ports"
	say "80 and 443 must be open, and the domain name must point to this machine."
fi
