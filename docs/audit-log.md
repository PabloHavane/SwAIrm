# Audit log

Every state-changing action is recorded in `audit_event`. Entries cannot be changed or removed through the database, and each entry carries the hash of the previous one, so an isolated change is detected by `swairm-audit verify`. This page describes how entries are written, hashed, protected and verified, and what the alpha does not protect against.

## Writing an event

One function writes audit events: `swairm_server.audit.record_event`. A test fails if any other server module creates an `AuditEvent`.

```python
from swairm_server.audit import record_event

record_event(
    session,
    actor_type="operator",  # operator, agent or system
    actor_id=operator.id,  # empty for the system only
    actor_name=operator.display_name,
    action="project.create",
    target=f"project/{project.id}",
    details={"name": project.name},
    project_id=project.id,
)
```

- Call it in the **same transaction** as the change it records: both are committed, or neither is.
- `details` holds strings, integers, booleans, null, lists and objects with string keys. Floats are refused: their text form may change once stored as JSONB, which would break the hash. Text that comes from an agent stays untrusted data.
- Writers are serialized with a PostgreSQL advisory lock taken for the transaction, so each entry chains on the latest one.

## Hash and canonical serialization

Each entry stores `previous_hash`, the hash of the entry before it (empty for the first entry only), and `hash`, its own.

- Algorithm: **SHA-256**, stored as 64 lowercase hexadecimal characters.
- Input: the UTF-8 bytes of a JSON object with these keys, sorted, and no whitespace (`separators=(",", ":")`, non-ASCII characters kept as is, NaN and infinities refused):

| Key | Value |
|---|---|
| `action` | text |
| `actor_id` | lowercase UUID string, or `null` |
| `actor_name` | text |
| `actor_type` | `operator`, `agent` or `system` |
| `created_at` | UTC timestamp, ISO 8601 with microseconds, e.g. `2026-12-20T12:00:00.123456+00:00` |
| `details` | JSON object, array, string, integer, boolean, or `null` |
| `previous_hash` | hex string, or `null` |
| `project_id` | lowercase UUID string, or `null` |
| `target` | text, or `null` |

The database `id` is not hashed: the order of entries comes from the `previous_hash` links. Ids may have gaps, because a rolled-back insert uses up its id; verification relies on the links only.

Example input, for an operator creating a project:

```json
{"action":"project.create","actor_id":"01890000-0000-7000-8000-000000000002","actor_name":"Ada","actor_type":"operator","created_at":"2026-12-20T12:00:00.123456+00:00","details":{"a":"é","b":1},"previous_hash":null,"project_id":"01890000-0000-7000-8000-000000000001","target":"project/alpha"}
```

## Protection in the database

Migration `0002` adds several layers:

- **Triggers** refuse `UPDATE`, `DELETE` and `TRUNCATE` on `audit_event`, whoever runs them, the table owner included. The trigger functions use a fixed `search_path` and qualified table names.
- **Least privilege**: the `swairm_app` group role may only read audit events and insert them, on every column but `id`: the sequence alone numbers entries. The server's login role must be a member of `swairm_app` and must not own the tables. The owner role runs the migrations only.
- **Chain constraints**: `hash` and `previous_hash` must be SHA-256 hex. A trigger refuses an entry that does not come after the latest one or does not link to it. A `previous_hash` appears at most once, so the chain cannot fork, and only one entry may have none.

Every new table needs its grants to `swairm_app` in its own migration (see [migrations/README.md](../migrations/README.md)).

## Verifying the chain

```sh
SWAIRM_DATABASE_URL=postgresql+psycopg://user:password@host:5432/swairm swairm-audit verify
```

`python -m swairm_server.audit verify` does the same. The command reads every entry in id order and reports:

- an entry whose content no longer matches its `hash`;
- an entry whose `previous_hash` is not the hash of the entry before it (an entry was removed or inserted);
- a first entry that has a `previous_hash` (the start of the log was removed).

It prints `Audit log verified: N entries, chain intact.` and exits with status 0, or lists the problems and exits with status 1. A missing `SWAIRM_DATABASE_URL` exits with status 2.

## Limits of the alpha

The alpha detects **an isolated change**. Some threats remain, and later phases address them ([Security model](security.md#audit-log-integrity)):

- The **instance administrator** controls the database: they can disable the triggers, rewrite entries and recompute every hash after them. Verification cannot detect a consistent rewrite. In the beta, witnesses address this: each daemon keeps the head hash that the server publishes regularly.
- **Removing the latest entries** leaves a valid, shorter chain. Witnesses address this too.
- Until the server connects with a login role that belongs to `swairm_app` rather than the owner role, the server process itself could disable the triggers. Connecting as a `swairm_app` member is part of the first issue in which the server opens a database connection.

## See also

- [Security model](security.md#audit-log-integrity)
- [Data model](data-model.md)
- [ADR 0009](decisions/0009-data-access-and-schema-conventions.md): why `audit_event.id` is a sequence
