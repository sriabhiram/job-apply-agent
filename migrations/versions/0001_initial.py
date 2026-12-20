"""initial: job_leads and runs

Revision ID: 0001
Revises:
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_leads",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("email_id", sa.String(64)),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("external_job_id", sa.String(100)),
        sa.Column("company", sa.String(300)),
        sa.Column("title", sa.String(300)),
        sa.Column("location", sa.String(300)),
        sa.Column("dedupe_key", sa.String(600), nullable=False),
        sa.Column("cross_key", sa.String(700)),
        sa.Column("possible_duplicate_of", sa.Integer(), sa.ForeignKey("job_leads.id")),
        sa.Column("jd_status", sa.String(20), nullable=False),
        sa.Column("jd_text", sa.Text()),
        sa.Column("jd_fetched_at", sa.DateTime(timezone=True)),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dedupe_key", name="uq_job_leads_dedupe_key"),
    )
    op.create_index("ix_job_leads_cross_key", "job_leads", ["cross_key"])
    op.create_table(
        "runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("emails_scanned", sa.Integer(), nullable=False),
        sa.Column("leads_found", sa.Integer(), nullable=False),
        sa.Column("leads_new", sa.Integer(), nullable=False),
        sa.Column("leads_duplicate", sa.Integer(), nullable=False),
        sa.Column("jds_fetched", sa.Integer(), nullable=False),
        sa.Column("errors", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("runs")
    op.drop_index("ix_job_leads_cross_key", table_name="job_leads")
    op.drop_table("job_leads")
