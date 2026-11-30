# ADR 0004: Schema is created only by Alembic migrations

Status: accepted

## Context

Tests used `create_all` while production used migrations, which lets the two drift.

## Decision

Everything, including tests, goes through Alembic (`upgrade_schema`). Migrations are forward-only.

## Consequences

One path to test and ship. Tests are slightly slower. Downgrades are not supported; restore from backup instead.
