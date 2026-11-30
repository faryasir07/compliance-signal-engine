# ADR 0001: Public sources only; contacts are roles, never people

Status: accepted

## Context

Compliance buying signals are visible in public hiring data. LinkedIn scraping and personal contact data are both legally risky under GDPR and against site terms.

## Decision

Only official ATS job-board APIs (Greenhouse, Lever, Ashby, Personio) and robots.txt-respecting GETs of `/.well-known/security.txt`, `/trust` and `/security`. Buying committee members are inferred **roles** (for example "Head of GRC"); no personal names or emails are stored. The inbound-lead model has no name/email fields and redacts free text.

## Consequences

Lower coverage than a people-data vendor, but nothing in the system is personal data, which removes a whole class of GDPR obligations. Reviewer notes can still contain a name by accident (documented in SECURITY.md).
