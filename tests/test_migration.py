import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from cse.db import alembic_config, upgrade_schema

TABLES = {"accounts", "contacts", "signals", "scores", "crm_sync", "runs", "inbound_leads"}


def test_migration_creates_schema_with_constraints(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    upgrade_schema(url)
    engine = create_engine(url)
    insp = inspect(engine)
    assert TABLES <= set(insp.get_table_names())
    assert any(
        u["column_names"] == ["account_id", "role"] for u in insp.get_unique_constraints("contacts")
    )
    assert any(
        u["column_names"] == ["content_hash"] for u in insp.get_unique_constraints("signals")
    ) or any(
        i["unique"] and i["column_names"] == ["content_hash"] for i in insp.get_indexes("signals")
    )
    assert any(
        i["unique"] and i["column_names"] == ["domain"] for i in insp.get_indexes("accounts")
    )
    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO accounts (domain, name, job_count, created_at, updated_at) VALUES ('a.io','A',0,'2026-01-01','2026-01-01')"
            )
        )
    with pytest.raises(IntegrityError), engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO accounts (domain, name, job_count, created_at, updated_at) VALUES ('a.io','B',0,'2026-01-01','2026-01-01')"
            )
        )
    with pytest.raises(IntegrityError), engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO scores (account_id, score, tier, frameworks, reasons, next_action, scorer, input_hash, created_at) VALUES (1, 101, 'hot', '[]', '[]', '', 'r', 'h', '2026-01-01')"
            )
        )


def test_migration_is_idempotent_and_reversible(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    upgrade_schema(url)
    upgrade_schema(url)  # no-op
    command.downgrade(alembic_config(url), "base")
    assert TABLES.isdisjoint(set(inspect(create_engine(url)).get_table_names()))
