from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from cse.config import Settings
from cse.db import make_engine, make_session_factory, session_scope, upgrade_schema
from cse.dedup import Company
from cse.http import PoliteClient
from cse.repositories import AccountRepo


async def no_sleep(_: float) -> None:
    return None


def fast_client_factory(**kw: object) -> Callable[[], PoliteClient]:
    return lambda: PoliteClient(
        "test-agent",
        min_interval=0,
        sleep=no_sleep,
        max_retries=2,
        **kw,  # type: ignore[arg-type]
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        webhook_secret="testsecret",
        reports_dir=str(tmp_path / "reports"),
        anthropic_api_key="",
        hubspot_token="",
        slack_webhook_url="",
        webhook_rate_limit=1000,
        allowed_hosts="localhost,127.0.0.1,[::1],api,testserver",
        auth_required=False,  # most tests exercise endpoints; tests/test_auth.py turns it on
    )


@pytest.fixture
def factory(settings: Settings) -> Iterator[sessionmaker[Session]]:
    upgrade_schema(settings.database_url)
    engine = make_engine(settings.database_url)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def seeded(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as s:
        repo = AccountRepo(s)
        repo.upsert_company(
            Company("Acme Fintech", "acme.example", "DE", "Fintech", "greenhouse", "acme")
        )
        repo.upsert_company(
            Company("Beta Auto", "beta.example", "AT", "Automotive", "lever", "beta")
        )
    return factory


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's real .env (live HubSpot/Slack/Anthropic credentials) must never reach a test."""
    for name in ("HUBSPOT_TOKEN", "SLACK_WEBHOOK_URL", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "")
