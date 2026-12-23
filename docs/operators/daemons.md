# Daemon registration and tokens

An operator registers each machine that runs their daemon and gets a token for it. The token is shown once, and the server keeps only its hash. The daemon presents the token when it connects ([Daemon connection and protocol](../internals/daemon-protocol.md)). Revoking a daemon is immediate and final: its token stops working, and its live connections are closed.

## Registering a daemon

On the web, page **My agents** ([operator guide](operator-guide.md)), or with the API ([Authentication](../internals/authentication.md)):

```
POST /api/daemons
X-CSRF-Token: <the session's CSRF token>

{"name": "laptop"}
```

The answer (201) holds the daemon's `id`, `name`, `created_at`, `last_seen_at`, `revoked_at` and its `token`, for example `swd_Zk3…`. Copy the token into the daemon's configuration at once. It is never shown again, and nothing can retrieve it. If it is lost, revoke the daemon and register a new one. The answer carries `Cache-Control: no-store`, like every API answer, so no cache keeps it.

- Names have 1 to 100 characters.
- `GET /api/daemons` lists the signed-in operator's own daemons, without tokens.
- An operator sees and revokes only their own daemons. Another operator's daemon answers 404, like an unknown one.

## Tokens

- A token is `swd_` followed by 256 random bits in base64url. The prefix lets secret scanners recognize a leaked token.
- The server stores only its SHA-256, in `daemon.token_hash`, which is unique. The database refuses any value that is not a SHA-256 digest.
- To authenticate, the server hashes the token it receives, looks the hash up, and compares it in constant time. A revoked daemon's token is refused. A successful authentication updates `last_seen_at`, at most once a minute.
- A token never travels between operators. Only its owner's daemon holds it.

## Revoking a daemon

```
POST /api/daemons/<id>/revoke
X-CSRF-Token: <the session's CSRF token>
```

The answer is 204, also when the daemon was already revoked.

1. The server sets `revoked_at` and records a `daemon.revoked` audit event, in one transaction, and commits it.
2. It then closes every live connection of that daemon. Since the revocation is already committed, a reconnection attempt finds the token revoked.
3. Last, its agents' tasks go back to their teams, and their pending requests to humans and their merges are cancelled. If this fails, the revocation stands, and the next heartbeat of another daemon of the same projects does it; sending the request again does it too.

Revocation is final. A database trigger refuses to change `revoked_at` once it is set, whoever runs the update, the table owner included. The same trigger protects revoked operator sessions.

## For the connection layer

A connection authenticated just before a revocation must not survive it. The connection layer therefore registers each connection in `LiveConnections` first, then checks again, in a new transaction, that the daemon is not revoked. It also commits the `last_seen_at` update made by `authenticate_daemon`. Each heartbeat checks the token again ([Daemon connection and protocol](../internals/daemon-protocol.md#connecting)).

## Database rights

The `swairm_app` role, which the server uses ([Database roles](../hosting/database-roles.md)), may read and insert daemons. It may update only `name`, `last_seen_at`, `revoked_at` and the columns of the [operator controls](operator-controls.md). It may not change a token hash, reassign a daemon to another operator, or delete a daemon: daemons are revoked, never deleted.

## Audit events

| Action | Actor | When |
|---|---|---|
| `daemon.registered` | The operator | Registration (details: the daemon's name) |
| `daemon.revoked` | The operator | First revocation of a daemon |
