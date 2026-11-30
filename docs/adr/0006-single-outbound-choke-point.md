# ADR 0006: All outbound HTTP goes through one polite, SSRF-guarded client

Status: accepted

## Context

Fetching third-party URLs needs politeness (robots, pacing, retries) and protection against requests into private networks.

## Decision

`PoliteClient.request` is the only way out: scheme and host checks, no internal or numeric hosts, names that resolve to private addresses refused, manual redirects with each hop re-vetted and robots.txt re-checked on the final host, per-host pacing, retries with jitter and `Retry-After`. URLs are redacted in logs because a Slack webhook URL is itself a secret.

## Consequences

One place to reason about and test. A DNS-rebinding window between the check and the connection remains (pinning the vetted IP is not implemented) and is documented.
