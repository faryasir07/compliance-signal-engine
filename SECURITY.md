# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for a security problem. Use GitHub's private reporting:
repository **Security -> Report a vulnerability** (private vulnerability reporting). If that is not available to you,
open a public issue that says only "security contact requested" and nothing else; I will reach out privately.

Expect an acknowledgement within 5 working days and a fix or a written mitigation plan within 30 days for anything
exploitable. This is a portfolio project maintained by one person: there is no bug bounty, but credit is gladly given.

## Supported versions

Only the latest release and `main`. Fixes are not back-ported.

## What this project protects

| Asset | How |
|---|---|
| The scored account list, briefs and reviewer verdicts | API-key authentication on the JSON API, the dashboard and `/metrics`; scopes `read`, `feedback`, `metrics`, `admin` |
| API keys | 256-bit random, shown once, stored only as a SHA-256 digest; revocation takes effect on the next request, including live dashboard sessions |
| Dashboard sessions | HMAC-signed with a key **derived for sessions** (not the webhook secret), `HttpOnly`, `SameSite=Strict`, 12 h, looked up live on every request (revocation is immediate), accepted only under `/ui` |
| The one dashboard write (feedback) | HMAC-signed CSRF token, same-origin check, `Host` allow-list (DNS rebinding), 4 KB streaming body cap, rate limit |
| Inbound-lead webhook | HMAC-SHA256 over the body, constant-time compare, rate limit; the payload model has no name/email fields and redacts free text |
| Outbound fetching | Official ATS APIs and robots.txt-respecting GETs of `/.well-known/security.txt`, `/trust`, `/security`; **every redirect hop** is re-checked against robots.txt and an SSRF guard (http/https only; no loopback, private, link-local or internal hosts; names resolving to such addresses are refused) |
| Personal data | Not collected: contacts are inferred **roles**, notes and lead text are redacted for emails/phones, the warehouse exports counts and timestamps only |
| Untrusted input | Jinja2 autoescaping, strict CSP (no inline script/style, no CDN), only `http(s)` links, `defusedxml` for the Personio feed, a read-only/no-file-access DuckDB for ad-hoc SQL |
| Supply chain | `pip-audit` and `bandit` (medium+ must be zero) in CI, Dependabot, GitHub Actions pinned to commit SHAs, least-privilege workflow tokens, a pinned and checksummed vendored htmx |

## Out of scope / known limitations (be honest about these)

- **No TLS in the application.** Terminate TLS at a reverse proxy; set `Secure` cookies behind it by serving over HTTPS.
- **Rate limiters are per process.** Behind a proxy all clients share one bucket unless the proxy's `X-Forwarded-For` is trusted: `cse serve --trust-proxy IP[,IP]`. Five bad sign-ins lock a bucket for a minute, which an attacker can use to lock out users who share that address.
- **DNS rebinding of outbound fetches.** The SSRF guard resolves a host before requesting it (once per client, failing closed), but the HTTP library resolves again when it connects; a hostile name that changes its answer in between can still reach a private address. Pinning the connection to the vetted IP is not implemented. The guard still stops redirects into private space, literal and numeric addresses, internal names and non-http schemes.
- **Keys travel in headers/forms.** Treat them like passwords; rotate with `cse apikey create` / `revoke`. `last_used_at` is updated at most once a minute per key.
- **Reviewer notes cannot be guaranteed free of personal names** (only emails, obfuscated emails and phone numbers are redacted). The UI asks for company-level reasons only.
- **Model output is untrusted.** LLM text is fact-checked and citation-verified before it is shown, but free-text claims can carry an unverified clause next to a verified fact (documented in the README).
- **Single-tenant.** All keys see all accounts; there is no per-user row-level access.
- Findings that need a hostile operator, a compromised host or physical access are out of scope.

## Deploying safely

1. `cse init-env` (random secrets; refuses to overwrite), then `docker compose up -d --build`.
2. `cse apikey create dashboard --scope read --scope feedback` for people; separate keys per reviewer or client.
3. Keep the published ports on loopback (compose does) and put a TLS-terminating proxy in front for anything else.
4. `cse serve` refuses a non-loopback bind with a default webhook secret or with authentication disabled.
5. Never commit `.env` or `ops/prometheus/metrics.token` (both are git-ignored). `init-env` creates `.env` owner-only (0600) and the metrics token 0644 so the Prometheus container (user `nobody`) can read it; that token only unlocks aggregate `/metrics`.
6. A default `CSE_WEBHOOK_SECRET` is never used for sessions or CSRF (a random per-process secret is substituted), but the webhook HMAC itself would be guessable: always run `cse init-env`.
