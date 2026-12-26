"""application kit lifecycle: new status values, notification columns, llm_calls

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-26
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_leads", sa.Column("notified_at", sa.DateTime(timezone=True)))
    op.add_column("job_leads", sa.Column("acted_at", sa.DateTime(timezone=True)))
    op.add_column("job_leads", sa.Column("user_note", sa.Text()))
    op.add_column("job_leads", sa.Column("kit_prefix", sa.String(500)))
    op.add_column("job_leads", sa.Column("jd_source", sa.String(20)))
    op.create_table(
        "llm_calls",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("step", sa.String(30), nullable=False),
        sa.Column("model", sa.String(80), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(
        "UPDATE job_leads SET status = 'kit_ready' "
        "WHERE status = 'ready' AND resume_path IS NOT NULL"
    )
    op.execute("UPDATE job_leads SET status = 'matched' WHERE status = 'ready'")
    op.execute("UPDATE job_leads SET status = 'error' WHERE status = 'failed'")


def downgrade() -> None:
    op.execute(
        "UPDATE job_leads SET status = 'ready' "
        "WHERE status IN ('matched', 'kit_ready', 'notified', 'later')"
    )
    op.execute(
        "UPDATE job_leads SET status = 'skipped' "
        "WHERE status IN ('tailor_failed', 'dismissed', 'expired')"
    )
    op.execute("UPDATE job_leads SET status = 'failed' WHERE status = 'error'")
    op.drop_table("llm_calls")
    for column in ("jd_source", "kit_prefix", "user_note", "acted_at", "notified_at"):
        op.drop_column("job_leads", column)
