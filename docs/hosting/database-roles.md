# Database roles

The server never connects to PostgreSQL as the database owner. A one-shot setup step applies the migrations as the owner, then sets `swairm_server`, the login role the server uses. That role belongs to the `swairm_app` group and has nothing else. At startup the server checks its own role and refuses to run with more rights than that.

## Roles

| Role | Kind | Used by | Rights |
|---|---|---|---|
| Owner (`POSTGRES_USER`) | Login, owns the database and the tables | `swairm-db setup`, `swairm-forge` and the other administration commands | Everything: migrations, role management |
| `swairm_app` | Group, no login | Created by migration 0002 | Read and write the tables; read and insert audit events only ([Audit log](../internals/audit-log.md)); read the connected repositories only ([Forge connector](forge.md)); read the schema revision |
| `swairm_server` | Login | The server | Member of `swairm_app` only; no superuser, role, database or replication rights |

Why: the owner can disable triggers and rewrite any table. A compromised server process that connected as the owner could, for example, rewrite the audit log. With `swairm_server`, the database's own controls still hold.

## Setup

`swairm-db setup` runs as the owner, before the server starts:

1. applies the migrations (`alembic upgrade head`);
2. creates `swairm_server`, or updates it if it exists: login, no extra attributes, and the password from `SWAIRM_SERVER_DB_PASSWORD`;
3. removes any membership other than `swairm_app`, then grants `swairm_app` without the admin option.

```sh
SWAIRM_DATABASE_URL=postgresql+psycopg://owner:password@host:5432/swairm \
SWAIRM_SERVER_DB_PASSWORD=... \
swairm-db setup
```

- The password must be at least 24 characters long. Use URL-safe characters, since the server's database URL embeds it. `.env.example` shows how to generate one.
- The SCRAM-SHA-256 verifier is computed on the client side, so the password itself never reaches PostgreSQL or its logs.
- Running setup again rotates the password and resets the role's attributes and memberships.
- The owner needs the right to create roles. The PostgreSQL user of the Compose stack is a superuser and has it.
- Exit status: 0 on success, 2 when a variable is missing or the password is too short.

In Docker Compose, the `migrate` service runs `swairm-db setup` and exits. The server starts only once that service has completed successfully (`service_completed_successfully`). Only the `db` and `migrate` services receive the owner's password. The server receives `swairm_server`'s password only.

## Startup check

The server reads `SWAIRM_DATABASE_URL` and refuses to start without it. Before serving anything, it refuses to run if its role:

- is a superuser, or may create roles or databases, replicate, or bypass row security;
- is not a member of `swairm_app`, belongs to any other role, or may grant `swairm_app` (admin option); `swairm_app` itself must belong to no role;
- holds privileges of its own on a table, a column or a function, rather than through `swairm_app`;
- may create schemas in the database;
- owns the database or the `public` schema, or may create objects in it;
- owns a table, sequence or function in the `public` schema.

It also refuses to run if the schema is not at the latest migration, and if any check fails with an error (fail closed). The error message names each problem. Fix the role with `swairm-db setup`.

## Limits

- The owner's credentials stay with the instance administrator. Anyone who holds them can bypass every control above.
- The connection between the server and PostgreSQL is not encrypted. In alpha, both run on the same private Compose network.
