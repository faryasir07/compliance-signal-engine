# ADR 0003: Scoring is a fallback chain, and every LLM reason is fact-checked

Status: accepted

## Context

An LLM gives better "why call today" prose but can invent facts, and the project must run with no API key.

## Decision

Chain: Anthropic API, then the `claude -p` CLI, then deterministic rules. Scores are keyed by `input_hash` so unchanged accounts are never re-scored. Every LLM reason must match stored facts (frameworks, roles, counts, flags) or it is dropped; if nothing survives the chain falls back to rules. Words like "velocity" or "surge" are only allowed with two snapshots behind them.

## Consequences

Safe default offline and honest output. The live fact-check kept 66% of Claude's reasons (54 of 161 dropped). The checker verifies facts, not legal claims.
