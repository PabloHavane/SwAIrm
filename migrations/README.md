# Migrations

Alembic migrations for the server database, one file per revision in `versions/`. The database URL comes from `SWAIRM_DATABASE_URL`, never from `alembic.ini`. On an instance, `swairm-db setup` runs them as the owner ([docs/hosting/database-roles.md](../docs/hosting/database-roles.md)).

- How to run and test them: [docs/development.md](../docs/development.md#migrations).
- What they build: [docs/concepts/data-model.md](../docs/concepts/data-model.md).
- Conventions: [ADR 0009](../docs/decisions/0009-data-access-and-schema-conventions.md).

- Every new table grants its privileges to the `swairm_app` role in the same migration (by default `SELECT, INSERT, UPDATE, DELETE`; less when the table needs less). `audit_event` only gets `SELECT`, and `INSERT` on every column but `id` ([docs/internals/audit-log.md](../docs/internals/audit-log.md)).
