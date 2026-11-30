# ADR 0002: Postgres is the job queue (no broker)

Status: accepted

## Context

Work is a few thousand jobs a day; the data already lives in Postgres. A broker (Redis, RabbitMQ, SQS) adds a second system to run, back up and secure.

## Decision

A `jobs` table claimed with `FOR UPDATE SKIP LOCKED`, leases with heartbeats, retries with backoff, a dead-letter table and a schedules table. All queue SQL lives in `jobs/store.py`.

## Consequences

Simple, transactional with the data, observable with SQL. It does not scale to very high throughput and workers must share the database. If volume grew 100x, this is the first thing to replace; the store interface is small on purpose.
