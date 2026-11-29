"""account snapshots for run-over-run change detection

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-29 22:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("job_count", sa.Integer(), nullable=False),
        sa.Column("security_titles", sa.JSON(), nullable=False),
        sa.Column("framework_counts", sa.JSON(), nullable=False),
        sa.Column("enterprise_mentions", sa.Integer(), nullable=False),
        sa.Column("has_security_txt", sa.Boolean(), nullable=True),
        sa.Column("has_trust_page", sa.Boolean(), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_snapshots_account_taken", "account_snapshots", ["account_id", "taken_at"])
    # The old bucketed "hiring_velocity" signal was a single-snapshot open-role count, not a
    # velocity. It is regenerated as `hiring_volume` on the next collect.
    op.execute("DELETE FROM signals WHERE type = 'hiring_velocity'")


def downgrade() -> None:
    op.drop_index("ix_snapshots_account_taken", table_name="account_snapshots")
    op.drop_table("account_snapshots")
