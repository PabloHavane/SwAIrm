# TLS

A SwAIrm instance is reached over HTTPS only. The `proxy` service of `compose.yml` runs [Caddy](https://caddyserver.com/), which gets the certificate, renews it, and forwards the requests to the server. It is always on: there is nothing to install or configure beside the domain name.

## Why it is required

- Session cookies are `Secure` ([Authentication](../internals/authentication.md)). Browsers send them only over HTTPS, except to `http://localhost`.
- Passwords and session tokens must never cross a network in clear text.
- Daemons connect over TLS too ([Architecture](../concepts/architecture.md)).

## The domain name

`SWAIRM_DOMAIN` in `.env`, which `install.sh` writes, is the name only, without `https://`, a port or a path.

| Value | Certificate |
|---|---|
| `swairm.example.org` | From a public authority (Let's Encrypt or ZeroSSL), obtained at the first start and renewed by itself. The name must point to this machine, and ports 80 and 443 must be reachable from the Internet |
| `localhost` | Signed by an authority that Caddy creates on this machine: browsers show a warning. For a trial only |

`SWAIRM_BIND` goes with it: `0.0.0.0` lets other machines reach the instance, `127.0.0.1` keeps it to this one. The script writes the latter for `localhost`.

After a change, run `./install.sh` again. The certificates and their keys are in the `proxy-data` volume. Keep it: authorities limit how many certificates they give for one name.

## What the proxy does

The configuration is `proxy/Caddyfile`:

- it redirects HTTP to HTTPS, and tells browsers to use HTTPS only for this domain for one year (`Strict-Transport-Security`, except on `localhost`);
- it passes the original `Host` header, which the [dashboard](../coordination/dashboard.md) needs, and replaces the `X-Forwarded-*` headers that a client sends;
- it bounds slow and numerous clients: see [Connection limits](#connection-limits).

It faces the Internet, so it can do little else. It runs without any capability, as its own user, on a read-only filesystem, with Caddy's remote control off. It reaches the server, not the database.

Never publish the server's own port: it speaks plain HTTP. The proxy's are published on IPv4 only. Through Docker's usual networks, all IPv6 clients would come from one same address, and share one client's limits. Give the domain an `A` record, and no `AAAA` record.

Sources: Caddy's documentation on [automatic HTTPS](https://caddyserver.com/docs/automatic-https), [`reverse_proxy`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy), [`header`](https://caddyserver.com/docs/caddyfile/directives/header) and [global options](https://caddyserver.com/docs/caddyfile/options).

## Client addresses

Rate limits apply per client address, which the server (uvicorn) reads from the `X-Forwarded-For` header set by the proxy. It accepts this header from the proxy only, which has a fixed address on a private network of its own with the server (`FORWARDED_ALLOW_IPS` in `compose.yml`). Whoever else reaches the server cannot pick an address.

That network is `10.213.77.0/29`. If Docker answers `Pool overlaps with other one on this address space`, or if your own network uses these addresses, set `SWAIRM_EDGE_PREFIX` in `.env` to three other numbers, such as `10.99.12`, then run `docker compose down` and `./install.sh`.

If Docker hides the clients' addresses, as its rootless mode may, every client shares the same limits. Check with `docker compose logs server`: the requests must show different addresses.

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
- The server knows a client by its address only, before it checks who is calling: the people and daemons behind one address share its 40 places, and leave the other addresses theirs. A client with several addresses, or several IPv6 /64 blocks, has as many shares: block it with the machine's firewall. The cap bounds connections, not the database's work, which all requests share. If Docker hides the clients' addresses, everyone shares them ([Client addresses](#client-addresses)).
- uvicorn has no timeout for request headers: the proxy's is the only one. This is one more reason never to publish the server's port.
- Caddy's documentation lists no cap on the connections of clients themselves, and does not say whether `read_body` applies to an open WebSocket. If it closes one, daemons and dashboards reconnect by themselves. To cap connections per address, use the machine's firewall.

Source for uvicorn: its [settings](https://uvicorn.dev/settings/).

## Checks

- `https://swairm.example.org/health` answers `{"status":"ok"}`.
- `http://swairm.example.org/` redirects to HTTPS.
- `docker compose ps` shows published ports for `proxy` only.

## Limits

- The connection between the server and PostgreSQL is not encrypted: in alpha both stay on Compose's private network ([Database roles](database-roles.md)).

## Request size

Daemons upload Git bundles of up to 50 MiB to `PUT /api/daemon/tasks/{task_id}/work` ([Bundles](../internals/daemon-protocol.md#bundles)). The proxy does not limit the size of requests: the server does.
