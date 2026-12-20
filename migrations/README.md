# Migrations

Alembic migrations for the server database, one file per revision in `versions/`. The database URL comes from `SWAIRM_DATABASE_URL`, never from `alembic.ini`.

- How to run and test them: [docs/development.md](../docs/development.md#migrations).
- What they build: [docs/data-model.md](../docs/data-model.md).
- Conventions: [ADR 0009](../docs/decisions/0009-data-access-and-schema-conventions.md).
