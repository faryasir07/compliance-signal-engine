# Architecture decision records

- [0001: Public sources only; contacts are roles, never people](0001-public-sources-and-roles-only.md)
- [0002: Postgres is the job queue (no broker)](0002-postgres-as-the-queue.md)
- [0003: Scoring is a fallback chain, and every LLM reason is fact-checked](0003-scoring-chain-with-fact-check.md)
- [0004: Schema is created only by Alembic migrations](0004-alembic-only-schema.md)
- [0005: Hashed API keys, derived session keys and refusals instead of warnings](0005-api-key-auth-and-secure-defaults.md)
- [0006: All outbound HTTP goes through one polite, SSRF-guarded client](0006-single-outbound-choke-point.md)
- [0007: Analytics go to a DuckDB warehouse that never receives free text](0007-duckdb-warehouse-without-free-text.md)
