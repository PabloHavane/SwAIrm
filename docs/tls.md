# TLS

A SwAIrm instance is reached over HTTPS only. The server speaks plain HTTP on `127.0.0.1:8000`. A TLS reverse proxy on the same machine terminates HTTPS and forwards requests to it. This page shows one setup with Caddy, which obtains and renews certificates automatically. Any reverse proxy that does the same works.

## Why it is required

- Session cookies are `Secure` ([Authentication](authentication.md)). Browsers send them only over HTTPS, except to `http://localhost`.
- Passwords and session tokens must never cross a network in clear text.
- Daemons connect over TLS too ([Architecture](architecture.md)).

## Caddy

The `Caddyfile`, with your domain name in place of `swairm.example.org`:

```
swairm.example.org {
	reverse_proxy 127.0.0.1:8000
	header Strict-Transport-Security "max-age=31536000"
}
```

- When Caddy knows a domain name, it gets a certificate for it and redirects HTTP to HTTPS. Ports 80 and 443 must be reachable from the Internet, and Caddy's data directory must be persistent.
- `reverse_proxy` sends `X-Forwarded-For` and `X-Forwarded-Proto` to the server, passes the original `Host` header, which the [dashboard](dashboard.md) needs, and by default ignores the values a client sends.
- The `Strict-Transport-Security` header tells browsers to use HTTPS only for this domain for one year. Add it once HTTPS works: browsers remember it.

Sources: Caddy's documentation on [automatic HTTPS](https://caddyserver.com/docs/automatic-https), [`reverse_proxy`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) and [`header`](https://caddyserver.com/docs/caddyfile/directives/header).

## Client addresses

Rate limits apply per client address. The server (uvicorn) reads the client address from `X-Forwarded-For` only when the request comes from an address listed in `FORWARDED_ALLOW_IPS`. The default is `127.0.0.1,::1`.

With Docker Compose, a proxy on the host reaches the server container through Docker's network, from the Compose network's gateway address rather than from `127.0.0.1`. Find it with:

```sh
docker network inspect swairm_backend --format '{{(index .IPAM.Config 0).Gateway}}'
```

Then set it in `.env`, for example `FORWARDED_ALLOW_IPS=172.18.0.1`, and restart the server. Without this, every client shares the proxy's address, and so its rate limits. Never set `*`: any client could then pick its own address and dodge the limits.

## Checks

- `https://swairm.example.org/health` answers `{"status":"ok"}`.
- `http://swairm.example.org/` redirects to HTTPS.
- Port 8000 is not reachable from another machine. Compose publishes it on `127.0.0.1` only.

## Limits

- The connection between the server and PostgreSQL is not encrypted: in alpha both stay on Compose's private network ([Database roles](database-roles.md)).

## Request size

Daemons upload Git bundles of up to 50 MiB to `PUT /api/daemon/tasks/{task_id}/work` ([Bundles](daemon-protocol.md#bundles)). If your proxy limits request bodies, allow at least that much on this route. The server checks the size itself.
