"""dashboard: matched skills per job, on-demand tailoring lock

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_leads", sa.Column("matched_skills", sa.JSON()))
    op.add_column("job_leads", sa.Column("tailor_started_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.execute("UPDATE job_leads SET status = 'matched' WHERE status = 'tailoring'")
    op.drop_column("job_leads", "tailor_started_at")
    op.drop_column("job_leads", "matched_skills")
