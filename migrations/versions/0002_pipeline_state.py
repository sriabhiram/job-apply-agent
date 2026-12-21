"""pipeline state on job_leads: status, score, reason, tailored files, applied_at

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "job_leads", sa.Column("status", sa.String(20), nullable=False, server_default="new")
    )
    op.add_column("job_leads", sa.Column("score", sa.Integer()))
    op.add_column("job_leads", sa.Column("reason", sa.Text()))
    op.add_column("job_leads", sa.Column("resume_path", sa.String(500)))
    op.add_column("job_leads", sa.Column("cover_letter_path", sa.String(500)))
    op.add_column("job_leads", sa.Column("applied_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    for column in ("applied_at", "cover_letter_path", "resume_path", "reason", "score", "status"):
        op.drop_column("job_leads", column)
