# Daemon connection and protocol

The daemon connects out to the server over a TLS WebSocket (`wss://`), authenticated by its token ([Daemon registration](daemons.md)). It opens no listening port. Once connected, it keeps a heartbeat, and it reconnects with backoff when the connection drops. Every message on either side is validated against the schemas in `swairm_shared.protocol`, and anything else closes the connection.

## Running the daemon

1. Register the daemon and copy its token ([Daemon registration](daemons.md)).
2. Save the token in a file that only your account can read:

   ```
   mkdir -p ~/.config/swairm
   install -m 600 /dev/null ~/.config/swairm/daemon-token
   # paste the token into the file with your editor
   ```

3. Write your local policy and acknowledge the isolation checklist ([Daemon local policy](daemon-policy.md)).
4. Start the daemon:

   ```
   swairm-daemon run --server wss://swairm.example.org
   ```

   `--token-file PATH` and `--policy PATH` read the token and the policy from other files.

Ctrl+C is the local emergency stop. Ctrl+\ withdraws the agent. Other local commands: [Daemon local policy](daemon-policy.md#local-commands).

The daemon refuses to start in any of these cases:

- **The server address**:
  - it does not use `wss://`;
  - it contains credentials, a path or a query.
- **The token file**:
  - it is a symbolic link or not a regular file;
  - it belongs to another user;
  - group or other users can access it (`chmod 600` fixes that);
  - it does not hold a daemon token.

The daemon uses the system's trusted certificate authorities to check the server's certificate. It honours the usual proxy environment variables (`https_proxy`, `wss_proxy`, `no_proxy`). The token file checks rely on POSIX file permissions: Linux and macOS.

## Connecting

The daemon opens `wss://<server>/api/daemon/connect` with the header `Authorization: Bearer <token>`. The token never appears in the address, so it does not end up in access logs. The daemon follows no redirect: its token goes to the configured server only.

Before accepting the connection, the server refuses it with an HTTP status in these cases:

| Status | When | The daemon |
|---|---|---|
| 403 | The request carries an `Origin` header. Browsers always send one, so a web page cannot connect even with a stolen token. | Stops |
| 429 | The client exceeded the request or authentication-attempt rate limit ([Authentication](authentication.md)); `Retry-After: 60`. Only refused tokens count as authentication attempts, so daemons that reconnect never use up the attempts that logins share. | Retries with backoff |
| 401 | The token is missing, unknown or revoked | Stops: register the daemon again |

An ASGI server without the WebSocket denial response extension cannot send these statuses: it answers 403 to every refusal. On such a server, a rate-limited connection is accepted and closed at once with code 1013 (try again later) instead, so that the daemon retries. Uvicorn, as started by the Docker image, supports the extension.

Once the token is accepted, the server:

1. registers the connection, so that a revocation can close it;
2. closes any other connection of the same daemon, so the newest connection wins;
3. checks the token again, in a new transaction, so that a revocation committed in between is not missed;
4. accepts the connection.

## Messages

Each message is a JSON text frame of at most 64 KiB, with a `type` field. Protocol version: **1**.

| Type | From | Fields | Meaning |
|---|---|---|---|
| `hello` | daemon | `protocol`, `daemon_version` | First message, within 10 s of connecting |
| `welcome` | server | `protocol`, `daemon_id`, `heartbeat_seconds` | The connection is ready |
| `ping` | daemon | none | Heartbeat |
| `report` | daemon | `event`, and optionally `reason`, `task_id`, `tool` | Something the local policy did, recorded in the audit log ([Daemon local policy](daemon-policy.md#reports-to-the-server)); at most 20 a minute |
| `pong` | server | none | Answer to `ping` |
| `error` | server | `code`: `malformed_message`, `unexpected_message` or `unsupported_protocol` | Sent just before the server closes the connection |

Example:

```
→ {"type": "hello", "protocol": 1, "daemon_version": "0.1.0"}
← {"type": "welcome", "protocol": 1, "daemon_id": "6f1c…", "heartbeat_seconds": 20}
→ {"type": "ping"}
← {"type": "pong"}
```

Unknown types, unknown or missing fields, wrong types, binary frames and frames over 64 KiB are refused. The server closes the connection with code 1008 (policy violation) in these cases:

- after an `error`;
- when the daemon sends no `hello` within 10 s;
- when the daemon sends nothing for 60 s;
- when the daemon sends more than 60 messages, or more than 20 reports, in a minute;
- when 60 s pass without a `ping`, even if reports keep arriving.

The server checks the size of a frame once it is received. Uvicorn refuses larger frames before receiving them in full, with `--ws-max-size 65536` as set in the Docker image: start the server with that option if you run it another way.

A daemon speaking another protocol version gets `unsupported_protocol` and stops: update it.

## Heartbeat

The daemon sends `ping` every `heartbeat_seconds`, 20 s by default, and never more often than every 5 s, whatever the server says. On each `ping` and each `report`, the server checks the token again and records the daemon as seen (`last_seen_at`, at most once a minute). If the daemon was revoked in the meantime, the server closes the connection and records nothing. It answers each `ping` with `pong`.

The daemon drops the connection when a `pong` takes more than 60 s, or when the server sends anything unexpected.

## Reconnection

The daemon retries after a network error, a timeout, a protocol error or an HTTP status other than 401 and 403. It waits a random delay with exponential backoff before each retry: up to 1 s, 2 s, 4 s and so on, capped at 60 s, and never less than 1 s. A connection that lasted at least a minute resets the backoff.

## Connection tracking

The server keeps the live connections in memory, one per daemon (`LiveConnections`, single server worker in alpha). Revoking a daemon closes its connection at once ([Daemon registration](daemons.md#revoking-a-daemon)).
