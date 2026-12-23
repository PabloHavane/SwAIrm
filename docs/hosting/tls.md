# TLS

A SwAIrm instance is reached over HTTPS only. The server speaks plain HTTP on `127.0.0.1:8000`. A TLS reverse proxy on the same machine terminates HTTPS and forwards requests to it. This page shows one setup with Caddy, which obtains and renews certificates automatically. Any reverse proxy that does the same works.

## Why it is required

- Session cookies are `Secure` ([Authentication](../internals/authentication.md)). Browsers send them only over HTTPS, except to `http://localhost`.
- Passwords and session tokens must never cross a network in clear text.
- Daemons connect over TLS too ([Architecture](../concepts/architecture.md)).

## Caddy

The `Caddyfile`, with your domain name in place of `swairm.example.org`:

```
{
	servers {
		timeouts {
			read_header 10s
			read_body 10m
			idle 2m
		}
		max_header_size 16KB
	}
}

swairm.example.org {
	reverse_proxy 127.0.0.1:8000 {
		transport http {
			max_conns_per_host 400
		}
	}
	header Strict-Transport-Security "max-age=31536000"
}
```

- When Caddy knows a domain name, it gets a certificate for it and redirects HTTP to HTTPS. Ports 80 and 443 must be reachable from the Internet, and Caddy's data directory must be persistent.
- `reverse_proxy` sends `X-Forwarded-For` and `X-Forwarded-Proto` to the server, passes the original `Host` header, which the [dashboard](../coordination/dashboard.md) needs, and by default ignores the values a client sends.
- The `servers` block and `max_conns_per_host` bound slow and numerous clients: see [Connection limits](#connection-limits).
- The `Strict-Transport-Security` header tells browsers to use HTTPS only for this domain for one year. Add it once HTTPS works: browsers remember it.

Sources: Caddy's documentation on [automatic HTTPS](https://caddyserver.com/docs/automatic-https), [`reverse_proxy`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) [`header`](https://caddyserver.com/docs/caddyfile/directives/header) and [global options](https://caddyserver.com/docs/caddyfile/options).

## Client addresses

Rate limits apply per client address. The server (uvicorn) reads the client address from `X-Forwarded-For` only when the request comes from an address listed in `FORWARDED_ALLOW_IPS`. The default is `127.0.0.1,::1`.

With Docker Compose, a proxy on the host reaches the server container through Docker's network, from the Compose network's gateway address rather than from `127.0.0.1`. Find it with:

```sh
docker network inspect swairm_backend --format '{{(index .IPAM.Config 0).Gateway}}'
```

Then set it in `.env`, for example `FORWARDED_ALLOW_IPS=172.18.0.1`, and restart the server. Without this, every client shares the proxy's address, and so its rate limits. Never set `*`: any client could then pick its own address and dodge the limits.

## Connection limits

The server's [rate limits](../internals/authentication.md) count requests per client address. They do not see a client that opens connections and sends nothing, or slowly, nor how long each request lasts, so the proxy, uvicorn and the server bound these. The values are provisional technical limits.

| Where | Option | Effect |
|---|---|---|
| Caddy | `read_header 10s` | Closes a connection whose request headers, a WebSocket handshake's included, take longer. Caddy's default is 1 minute |
| Caddy | `read_body 10m` | The same for request bodies. Keep it above the 5 minutes the server gives an upload. No limit by default |
| Caddy | `idle 2m` | Closes a connection without a request for that long. Caddy's default is 5 minutes |
| Caddy | `max_header_size 16KB` | Refuses larger headers (431) |
| Caddy | `max_conns_per_host 400` | At most 400 requests in progress to the server, WebSocket handshakes included; the next ones wait for a place. An open WebSocket no longer counts. No limit by default |
| Server | 20 seconds and 1 MiB per request body | Answers 408 to a body that takes longer, 413 to a larger one, before it even checks who is calling. When it answers without reading the whole body, it closes the connection. An upload of work has [its own limits](../internals/daemon-protocol.md), once the daemon is authenticated |
| Server | 40 requests in progress per client address | Answers 429 with `Retry-After: 1` to the next ones, until one ends. An IPv6 client is its /64 block, as for the rate limits. The health check and WebSockets are not counted |
| uvicorn | `--limit-concurrency 512` | Beyond 512 connections, answers 503 to HTTP requests at once. Open WebSockets count, but a WebSocket handshake is not refused by it |
| uvicorn | `--timeout-keep-alive 5` | Closes a connection without a request for 5 seconds |
| uvicorn | `--h11-max-incomplete-event-size 16384` | Refuses request headers over 16 KiB, with `--http h11` |

The uvicorn options are in `server/Dockerfile`. Its limit stays above Caddy's, so that requests alone, at the proxy's limit, leave room for the health check.

- Each connected daemon and each open dashboard holds one WebSocket, which only uvicorn's limit counts. They are authenticated before they are kept open; a dashboard's connection without a session is accepted only to say so, at most 10 times a minute per client address. With more than about a hundred, raise `--limit-concurrency` by as many: past it, requests get 503, the health check included.
- The server knows a client by its address only, before it checks who is calling: the people and daemons behind one address share its 40 places, and leave the other addresses theirs. A client with several addresses, or several IPv6 /64 blocks, has as many shares: block it with the machine's firewall. The cap bounds connections, not the database's work, which all requests share. If `FORWARDED_ALLOW_IPS` is wrong, everyone shares them ([Client addresses](#client-addresses)).
- uvicorn has no timeout for request headers: the proxy's is the only one. This is one more reason never to expose port 8000.
- Caddy's documentation lists no cap on the connections of clients themselves, and does not say whether `read_body` applies to an open WebSocket. If it closes one, daemons and dashboards reconnect by themselves. To cap connections per address, use the machine's firewall.

With another proxy, set the equivalents: a header timeout of a few seconds, a body timeout above 5 minutes, and a cap on connections to the server.

Source for uvicorn: its [settings](https://uvicorn.dev/settings/).

## Checks

- `https://swairm.example.org/health` answers `{"status":"ok"}`.
- `http://swairm.example.org/` redirects to HTTPS.
- Port 8000 is not reachable from another machine. Compose publishes it on `127.0.0.1` only.

## Limits

- The connection between the server and PostgreSQL is not encrypted: in alpha both stay on Compose's private network ([Database roles](database-roles.md)).

## Request size

Daemons upload Git bundles of up to 50 MiB to `PUT /api/daemon/tasks/{task_id}/work` ([Bundles](../internals/daemon-protocol.md#bundles)). If your proxy limits request bodies, allow at least that much on this route. The server checks the size itself.
