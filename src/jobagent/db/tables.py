from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class JobLeadRow(Base):
    __tablename__ = "job_leads"
    __table_args__ = (UniqueConstraint("dedupe_key", name="uq_job_leads_dedupe_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    email_id: Mapped[str | None] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    external_job_id: Mapped[str | None] = mapped_column(String(100))
    company: Mapped[str | None] = mapped_column(String(300))
    title: Mapped[str | None] = mapped_column(String(300))
    location: Mapped[str | None] = mapped_column(String(300))
    dedupe_key: Mapped[str] = mapped_column(String(600))
    cross_key: Mapped[str | None] = mapped_column(String(700), index=True)
    possible_duplicate_of: Mapped[int | None] = mapped_column(ForeignKey("job_leads.id"))
    # pending | fetched | failed | unavailable
    jd_status: Mapped[str] = mapped_column(String(20), default="pending")
    jd_text: Mapped[str | None] = mapped_column(Text)
    jd_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # See jobagent.status for the lifecycle.
    status: Mapped[str] = mapped_column(String(20), default="new")
    score: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    resume_path: Mapped[str | None] = mapped_column(String(500))
    cover_letter_path: Mapped[str | None] = mapped_column(String(500))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_note: Mapped[str | None] = mapped_column(Text)
    kit_prefix: Mapped[str | None] = mapped_column(String(500))
    jd_source: Mapped[str | None] = mapped_column(String(20))
    # Skills from the resume that the job asks for, as reported by the scorer.
    matched_skills: Mapped[list | None] = mapped_column(JSON)
    # Set while the dashboard or the daily run builds this job's kit (status `tailoring`).
    tailor_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunRow(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # running | succeeded | failed
    status: Mapped[str] = mapped_column(String(20), default="running")
    emails_scanned: Mapped[int] = mapped_column(Integer, default=0)
    leads_found: Mapped[int] = mapped_column(Integer, default=0)
    leads_new: Mapped[int] = mapped_column(Integer, default=0)
    leads_duplicate: Mapped[int] = mapped_column(Integer, default=0)
    jds_fetched: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list] = mapped_column(JSON, default=list)


class LlmCallRow(Base):
    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    step: Mapped[str] = mapped_column(String(30))
    model: Mapped[str] = mapped_column(String(80))
    # ok | retry | unavailable | invalid | error
    status: Mapped[str] = mapped_column(String(20))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
