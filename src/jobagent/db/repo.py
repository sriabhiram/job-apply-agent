from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow, RunRow, utcnow
from jobagent.models import JobLead
from jobagent.urls import (
    cross_key,
    dedupe_key,
    indeed_job_key,
    linkedin_job_id,
    naukri_job_id,
)

AddOutcome = Literal["new", "duplicate"]


def _external_id(lead: JobLead) -> str | None:
    return linkedin_job_id(lead.url) or indeed_job_key(lead.url) or naukri_job_id(lead.url)


class LeadRepo:
    def __init__(self, session: Session):
        self.session = session

    def add_lead(self, lead: JobLead) -> tuple[JobLeadRow | None, AddOutcome]:
        """Insert a lead unless its dedupe_key already exists.

        A different posting with the same company/title/location is still inserted, but is
        flagged through possible_duplicate_of so later stages can skip it.
        """
        key = dedupe_key(lead.source, lead.url)
        if self.session.scalar(select(JobLeadRow.id).where(JobLeadRow.dedupe_key == key)):
            return None, "duplicate"

        cross = cross_key(lead.company, lead.title, lead.location)
        possible_dup = None
        if cross:
            possible_dup = self.session.scalar(
                select(JobLeadRow.id).where(JobLeadRow.cross_key == cross).order_by(JobLeadRow.id)
            )

        row = JobLeadRow(
            source=lead.source,
            email_id=lead.email_id,
            url=lead.url,
            external_job_id=_external_id(lead),
            company=lead.company,
            title=lead.title,
            location=lead.location,
            dedupe_key=key,
            cross_key=cross,
            possible_duplicate_of=possible_dup,
        )
        try:
            with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError:
            return None, "duplicate"
        return row, "new"

    def leads_missing_jd(
        self, source: str = "linkedin", *, max_age_days: int = 7
    ) -> list[JobLeadRow]:
        """Leads whose JD is still pending. Old leads stop being retried after max_age_days."""
        cutoff = utcnow() - timedelta(days=max_age_days)
        return list(
            self.session.scalars(
                select(JobLeadRow)
                .where(JobLeadRow.source == source, JobLeadRow.jd_status == "pending")
                .where(JobLeadRow.possible_duplicate_of.is_(None))
                .where(JobLeadRow.first_seen >= cutoff)
                .order_by(JobLeadRow.id)
            )
        )

    def set_jd(self, lead: JobLeadRow, status: str, text: str | None = None) -> None:
        lead.jd_status = status
        lead.jd_text = text
        lead.jd_fetched_at = utcnow()

    def fill_missing_details(
        self, lead: JobLeadRow, *, title: str | None = None, company: str | None = None
    ) -> None:
        """Use details from the JD page when the alert email did not include them."""
        lead.title = lead.title or title
        lead.company = lead.company or company
        lead.cross_key = lead.cross_key or cross_key(lead.company, lead.title, lead.location)


class RunRepo:
    def __init__(self, session: Session):
        self.session = session

    def start(self) -> RunRow:
        run = RunRow()
        self.session.add(run)
        self.session.flush()
        return run

    def last_success_start(self) -> datetime | None:
        value = self.session.scalar(
            select(RunRow.started_at)
            .where(RunRow.status == "succeeded")
            .order_by(RunRow.started_at.desc())
            .limit(1)
        )
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value

    def finish(self, run: RunRow, status: str) -> None:
        run.status = status
        run.finished_at = utcnow()
