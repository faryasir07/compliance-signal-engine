# ADR 0007: Analytics go to a DuckDB warehouse that never receives free text

Status: accepted

## Context

Analysts need SQL over scores and trends without touching the operational database or any personal data.

## Decision

`cse warehouse refresh` exports counts, scores and timestamps to DuckDB with an atomic file swap. No payloads, snippets or notes are exported (a test enforces this). Ad-hoc SQL runs read-only with file access disabled.

## Consequences

Safe to share with analysts and cheap to rebuild. It is a snapshot, not a stream; freshness depends on the schedule.
