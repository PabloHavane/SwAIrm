# Authentication

Operators sign in to the web UI and the API with an email and a password. The server hashes passwords with Argon2id. It keeps sessions on its side and identifies them with a random token in a locked-down cookie. A request that changes state needs a CSRF token. Every route is rate limited. Error messages never tell whether an email is registered. Decisions and their reasons: [ADR 0010](../decisions/0010-operator-authentication.md).

Daemons do not use this. They authenticate with their own revocable tokens ([Daemon registration](../operators/daemons.md)).

## Accounts

The `SWAIRM_REGISTRATION` setting chooses how accounts are created:

| Value | Behavior |
|---|---|
| `closed` (default) | `POST /api/auth/register` does not exist. The instance administrator creates accounts with `swairm-operator create`. |
| `open` | Anyone who can reach the instance may register. |

Any other value stops the server at startup.

Creating an account from the command line (in Compose: `docker compose exec server swairm-operator create ...`):

```sh
swairm-operator create --email ada@example.org --name "Ada"
```

- The command asks for the password twice on a terminal. Otherwise it reads the first line of standard input. The password is never a command-line argument, where other users of the machine could see it.
- It connects with `SWAIRM_DATABASE_URL`, the server's own role is enough, and records an `operator.created` audit event.
- Exit status: 0 when the account is created, 1 when the email is taken, 2 on invalid input or a missing setting.

Rules:

- Passwords must be 15 to 256 characters long. The minimum follows OWASP's guidance without multi-factor authentication. The maximum bounds the hashing work a single request can cause.
- Emails are compared case-insensitively and stored lowercase. They are unique.
- Display names have 1 to 100 characters.

## Passwords

- Passwords are hashed with Argon2id through `argon2-cffi`. The parameters are the library's defaults, RFC 9106's low-memory profile (64 MiB, 3 passes, 4 lanes), which is above OWASP's minimum.
- After a successful sign-in, a hash made with older parameters is replaced.
- The database refuses an `operator.password_hash` that is not an Argon2id hash. A password stored in plain text by mistake is therefore impossible.
- A sign-in with an unknown email still verifies the password against a dummy hash. Both cases take the same time.
- Each hash takes 64 MiB, so at most 4 hashes run at once, whatever the number of clients. A request that waits more than 2 seconds for a free slot gets 503 with `Retry-After: 5`. This bounds memory even against clients that dodge the address-based limits.

## Sessions

`POST /api/auth/login` with `{"email": ..., "password": ...}` returns the operator's id and display name, a CSRF token and the expiry time. It also sets this cookie:

```
__Host-swairm_session=<token>; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200
```

- The token has 256 random bits and is new at every sign-in. The server stores only its SHA-256, in `operator_session`.
- A session ends after 1 hour without use, after 12 hours in any case, or at sign-out.
- `GET /api/auth/session` returns the current session and its CSRF token. Without a valid session it returns 401.
- `POST /api/auth/logout` revokes the session (`revoked_at`) and clears the cookie.
- The `swairm_app` database role may update only `last_seen_at` and `revoked_at`, and cannot delete sessions. A compromised server process therefore cannot extend a session.

`Secure` cookies need HTTPS. Browsers make an exception for `http://localhost`, so a local instance works without TLS. Anything else needs a TLS reverse proxy: see [TLS](../hosting/tls.md).

## CSRF protection

Two independent controls:

- **CSRF token**: a request with a session and a method other than `GET`, `HEAD` or `OPTIONS` must send the header `X-CSRF-Token`. Its value is the session's CSRF token, an HMAC-SHA-256 of the session token, so only the session holder can compute it. Otherwise the answer is 403.
- **Fetch Metadata**: the server refuses (403) a state-changing request whose `Sec-Fetch-Site` header is anything but `same-origin` or `none`, with or without a session. This also protects the sign-in and registration forms.

`SameSite=Strict` on the cookie adds a third layer.

## Rate limiting

| What | Limit | Key |
|---|---|---|
| Every request | 300 per minute | Client address |
| Sign-in and registration attempts | 10 per minute | Client address |
| Sign-in attempts without success | 10 per 15 minutes, then sign-in is refused, even with the right password | Account email |

- Over a limit, the answer is 429 with a generic message.
- An IPv6 client is counted by its /64 block, the block a single host usually gets. An IPv4 client is counted by its address.
- A sign-in attempt is counted before the password is checked, so simultaneous guesses cannot go past the limit. A successful sign-in clears the account's count.
- The counters live in the server process, since the alpha runs a single worker. They are thread-safe. Memory stays bounded: each limiter tracks at most 100,000 keys and drops the least recently used.

The client address comes from the `X-Forwarded-For` header of the instance's proxy, which the server accepts from private addresses only ([Client addresses](../hosting/tls.md#client-addresses)). When the server gets this header from elsewhere, every client shares the sender's address and its limits, and a warning is logged once.

## Caching

Every answer under `/api/` carries `Cache-Control: no-store`: some hold secrets, such as a CSRF token or a daemon token.

## Errors and enumeration

- A failed sign-in answers 401 `Invalid email or password.`, whether the email is unknown or the password is wrong.
- Registration answers 202 with the same message whether the account was created or the email was already taken. It never signs the client in.
- A blocked account answers 429 like any other rate limit, and an unknown email is blocked the same way.
- Request bodies are validated against strict schemas. Unknown fields are refused (422).

## Audit events

| Action | Actor | When |
|---|---|---|
| `operator.registered` | The new operator | Open registration |
| `operator.created` | System (`swairm-operator`) | Command-line creation |
| `auth.login_succeeded` | The operator | Sign-in |
| `auth.login_failed` | The operator | Wrong password for an existing account |
| `auth.logout` | The operator | Sign-out |

Failed sign-ins for unknown emails are not recorded. The audit log is append-only, so recording them would let anyone fill it, and it would keep mistyped emails, or passwords typed into the email field, forever.

## Limits

- No multi-factor authentication and no password reset in alpha. An administrator can create a new account.
- The per-account limit lets someone who knows an email block its sign-in for 15 minutes. This is the price of slowing password guessing.
- An invitation-only registration mode is planned for the beta.
- Open registration does not verify email addresses: someone can register an address that is not theirs. Email verification must come before anything is sent to, or granted by, an email address (such as invitations).
- Many clients spread over many addresses can still use up the hashing slots and slow sign-ins for everyone, but cannot exhaust memory.
