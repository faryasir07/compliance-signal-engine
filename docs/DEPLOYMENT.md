# Deployment guide

One small VM (2 vCPU / 4 GB) running Docker Compose is enough: Postgres, API, worker, scheduler, Prometheus, Grafana.

## 1. First deploy

```bash
git clone <repo> && cd compliance-signal-engine
python -m venv .venv && . .venv/bin/activate && pip install -e .
cse init-env                      # random secrets in .env (0600) + ops/prometheus/metrics.token; never printed
docker compose up -d --build      # refuses to start without those secrets
cse apikey create dashboard --scope read --scope feedback    # shown once
```

All published ports bind to `127.0.0.1`. Put a TLS-terminating reverse proxy (Caddy, nginx, a cloud load balancer) in front
and forward only the API port (8000). Do **not** expose Postgres, Prometheus (9090), Grafana (3000) or worker metrics (9102).

Minimal Caddy example:

```
signals.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Then set in `.env`: `CSE_ALLOWED_HOSTS=signals.example.com` and start the API with `--trust-proxy <proxy-ip>` so rate
limiting sees real client addresses. `cse serve` refuses a non-loopback bind with a default secret or with auth disabled.

## 2. HubSpot (live CRM sync)

1. HubSpot: Settings, Integrations, **Private Apps**, create an app. Scopes: `crm.objects.companies.read`,
   `crm.objects.companies.write`, `crm.schemas.companies.read`, `crm.schemas.companies.write` (the last two let the
   client create the four `cse_*` company properties; remove them afterwards if you create the properties by hand).
2. Put the token in `.env` as `HUBSPOT_TOKEN=...` only. Never in a committed file, never on a command line.
3. Preflight (read-only, prints no secrets): `cse integrations check`.
4. Preview, then a tiny live write, then everything:

```bash
cse sync --dry-run                # what would be pushed; writes nothing
cse sync --limit 3 --yes          # first live write: three companies
cse sync --yes                    # the rest (idempotent: re-runs update, never duplicate)
```

A live HubSpot write without `--dry-run` or `--yes` is refused. Companies are matched by `domain`, so existing records are
updated, not duplicated. Only company-level data is written (name, domain, country, `cse_score`, `cse_tier`,
`cse_frameworks`, `cse_next_action`); no personal data exists in the system.

## 3. Slack alerts

1. Slack: create an app, enable **Incoming Webhooks**, add one to a channel, copy the URL.
2. Put it in `.env` as `SLACK_WEBHOOK_URL=...`. The URL is a secret: the HTTP client redacts it from logs and error messages.
3. `cse integrations check --slack-test` sends a single test message. `cse alert` posts the hot-accounts report.

## 4. Operations

| Task | How |
|---|---|
| Upgrade | `git pull && docker compose up -d --build` (the API and worker run `alembic upgrade` on start; migrations are forward-only) |
| Backup | `docker compose exec postgres pg_dump -U cse cse | gzip > cse-$(date +%F).sql.gz` daily; test a restore monthly |
| Restore | `gunzip -c dump.sql.gz | docker compose exec -T postgres psql -U cse cse` |
| Rotate a dashboard key | `cse apikey create NAME ...`, hand it over, then `cse apikey revoke ID` (sessions end immediately) |
| Rotate webhook secret | change `CSE_WEBHOOK_SECRET`, restart, tell partners; sessions are unaffected (derived keys change, so users sign in again) |
| Rotate HubSpot / Slack | create the new token/URL, edit `.env`, `docker compose up -d`, revoke the old one in HubSpot/Slack |
| Dead jobs | `cse queue`, `cse dlq`, `cse dlq --requeue ID` |
| Monitoring | Prometheus alert rules in `ops/prometheus/`; Grafana dashboard provisioned; `/health` for uptime checks |
| Data retention | signals are replaced each collect; history lives in `account_snapshots` (small); warehouse is rebuilt by `cse warehouse refresh` |

## 5. Pre-flight checklist

- `.env` is mode 0600 and not in git (`git check-ignore .env`).
- `CSE_AUTH_REQUIRED=true` (default), `CSE_ALLOWED_HOSTS` set to the public host name.
- TLS in front; the session cookie is marked `Secure` only if the app sees an https request; behind a proxy verify this in the browser (known limitation, tracked for B11).
- A scheduled backup exists and a restore was tried once.
- `cse integrations check` is green and `cse sync --dry-run` shows the expected count.
