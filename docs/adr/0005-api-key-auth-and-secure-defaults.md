# ADR 0005: Hashed API keys, derived session keys and refusals instead of warnings

Status: accepted

## Context

The API and dashboard expose a scored account list; the first version had no authentication.

## Decision

API keys are 256-bit random values shown once and stored as SHA-256 digests, with scopes `read`, `feedback`, `metrics`, `admin`. Session and CSRF keys are derived per purpose from the configured secret, so the webhook secret cannot forge a session. `cse serve` refuses a non-loopback bind with a default secret or with auth disabled. `cse init-env` generates the secrets.

## Consequences

Secure by default, with some friction for first-time users. No TLS in the app (terminate at a proxy) and rate limiters are per process; both are listed in SECURITY.md.
