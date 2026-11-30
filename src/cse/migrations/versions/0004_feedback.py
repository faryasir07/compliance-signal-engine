"""reviewer feedback (human labels from the dashboard)

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-30 14:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "feedback",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(length=8), nullable=False),
        sa.Column("note", sa.String(length=240), nullable=False),
        sa.Column("score_id", sa.Integer(), nullable=True),
        sa.Column("tier_at_time", sa.String(length=8), nullable=True),
        sa.Column("scorer", sa.String(length=32), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("label IN ('hot','warm','cold')", name="ck_feedback_label"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_feedback_account_created", "feedback", ["account_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_feedback_account_created", table_name="feedback")
    op.drop_table("feedback")
