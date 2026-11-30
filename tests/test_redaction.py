from cse.http import FetchError, redact_url

HOOK = "https://hooks.slack.com/services/T01234567/B01234567/AbCdEfGhIjKlMnOpQrStUvWx?token=zzz"


def test_redact_url_masks_webhook_secret_and_query():
    out = redact_url(HOOK)
    assert "AbCdEf" not in out and "token" not in out
    assert out.startswith("https://hooks.slack.com/services/")


def test_redact_url_keeps_normal_urls_readable():
    assert redact_url("https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=true") == (
        "https://boards-api.greenhouse.io/v1/boards/stripe/jobs"
    )


def test_fetch_error_message_hides_secret_but_keeps_url_attribute():
    e = FetchError(HOOK, "http_status", 500)
    assert "AbCdEf" not in str(e)
    assert e.url == HOOK


def test_sync_dry_run_and_limit_write_nothing(seeded):
    from cse.crm import LocalCRM
    from cse.db import session_scope
    from cse.models import CrmSync
    from cse.services.sync import sync_crm

    with session_scope(seeded) as s:
        out = sync_crm(s, LocalCRM(), dry_run=True)
        assert out["dry_run"] == 1
        assert s.query(CrmSync).count() == 0
