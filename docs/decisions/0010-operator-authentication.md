# 0010 — Operator authentication

Status: proposed. The owner confirms the registration mode and the parameters below while reviewing #19.

## Context

Issue #19 lets operators sign in to the web UI and the API, with rate limiting on every entry point. It asks for a vetted password hash checked in official documentation, secure session cookies, CSRF protection, documented TLS deployment and a registration mode confirmed with the owner. The alpha runs a single server worker and has no front-end framework. Server-rendered pages and vanilla JavaScript call the same JSON API.

## Decision

- **Password hash**: Argon2id, OWASP's first choice, through `argon2-cffi` (maintained, supports Python 3.14). The parameters are the library's defaults, RFC 9106's low-memory profile (64 MiB, t=3, p=4), above OWASP's minimum of 19 MiB, t=2, p=1. Hashes are upgraded at sign-in when the parameters change. The database also refuses a `password_hash` that is not Argon2id. At most 4 hashes run at once (503 beyond), so memory stays bounded whatever the number of clients.
- **Password length**: 15 to 256 characters. The 15-character minimum is OWASP's figure without multi-factor authentication. The 256-character maximum is above OWASP's "at least 64" and bounds hashing work.
- **Sessions on the server**: a random 256-bit token in a `__Host-swairm_session` cookie (`Secure`, `HttpOnly`, `SameSite=Strict`, `Path=/`, no `Domain`). Only its SHA-256 is stored, in a new `operator_session` table, so sessions can be revoked one by one. Timeouts: 1 hour idle and 12 hours absolute. Both are within the bounds NIST AAL2 sets, as cited by OWASP. Every sign-in issues a new token. Signed tokens such as JWTs were rejected, because they cannot be revoked before they expire.
- **CSRF**: a synchronizer token derived from the session token (HMAC-SHA-256), sent in an `X-CSRF-Token` header. It needs no storage, and only the session holder can compute it. Fetch Metadata (`Sec-Fetch-Site`) is checked on every state-changing request, the sign-in included. OWASP recommends both, and `SameSite=Strict` adds a third layer.
- **Rate limiting**: in-process sliding windows, which a single worker allows. No new dependency is needed. The limits:
  - 300 requests per minute per client address;
  - 10 sign-in or registration attempts per minute per client address;
  - 10 sign-in attempts without success per 15 minutes per account, counted before the check.

  IPv6 clients are counted per /64.

  Behind a proxy, the client address is trusted only from the addresses in `FORWARDED_ALLOW_IPS` (uvicorn).
- **Registration**: `SWAIRM_REGISTRATION=closed` by default (secure default). Accounts are then created by the instance administrator with `swairm-operator create`. `open` lets anyone register. An invitation-only mode would need an invitation table and a way to deliver invitations. It is left for when the owner asks for it.
- **No enumeration**: the same answer for an unknown email and a wrong password, and for a new and a taken email at registration. Unknown emails are verified against a dummy hash, so both cases take the same time.
- **Audit**: sign-ins, failed sign-ins on existing accounts, sign-outs and account creations are audit events. Failed sign-ins on unknown emails are not, so that anyone cannot fill the append-only log with mistyped input.
- **Data access in requests**: synchronous SQLAlchemy sessions, one transaction per request. FastAPI runs synchronous routes in a thread pool. This settles the open point in ADR 0009 for now; WebSocket work (#22) may revisit it.

## Consequences

- One new dependency: `argon2-cffi`, with its bindings and `cffi`.
- New tables and columns: `operator.password_hash`, and `operator_session`, where the application role may update only `last_seen_at` and `revoked_at`.
- An instance must be served over HTTPS (except on localhost): see [TLS](../tls.md).
- With several server workers (beyond alpha), rate-limit counters would need shared storage.
- No multi-factor authentication and no password reset in alpha.
