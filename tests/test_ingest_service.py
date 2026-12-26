from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from jobagent.db.repo import LeadRepo, RunRepo
from jobagent.db.tables import Base, JobLeadRow, RunRow
from jobagent.ingest.gmail import EmailMessage
from jobagent.ingest.service import build_query, run_ingest
from jobagent.jd.linkedin_guest import FetchError, GuestJob
from jobagent.models import JobLead

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class FakeEmails:
    def __init__(self, emails):
        self.emails = emails
        self.queries = []

    def fetch(self, query):
        self.queries.append(query)
        return self.emails


class FakeJD:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def fetch(self, job_id):
        self.calls.append(job_id)
        result = self.behaviour(job_id)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _emails():
    return [
        EmailMessage(
            "m1", "alerts@linkedin.com", "s", (FIXTURES / "linkedin_alert.html").read_text()
        ),
        EmailMessage("m2", "alert@indeed.com", "s", (FIXTURES / "indeed_alert.html").read_text()),
        EmailMessage(
            "m3", "alerts@linkedin.com", "s", (FIXTURES / "linkedin_alert.html").read_text()
        ),
    ]


def _ingest(session, emails, jd, **kw):
    return run_ingest(
        session, emails, jd, label="job-alerts", first_run_lookback_days=3, now=NOW, **kw
    )


def test_build_query():
    assert build_query("job-alerts", NOW) == f"label:job-alerts after:{int(NOW.timestamp())}"


def test_first_run_counts_dedupes_and_fetches_jds(session):
    emails = FakeEmails(_emails())
    jd = FakeJD(lambda _id: GuestJob(description="JD text", title="T", company="C"))
    run = _ingest(session, emails, jd)

    assert run.status == "succeeded"
    assert run.emails_scanned == 3
    assert run.leads_found == 6  # 2 + 2 + 2 (the same LinkedIn email arrived twice)
    assert run.leads_new == 4
    assert run.leads_duplicate == 2
    assert run.jds_fetched == 2
    assert emails.queries == [build_query("job-alerts", NOW - timedelta(days=3))]
    linkedin = session.scalars(select(JobLeadRow).where(JobLeadRow.source == "linkedin")).all()
    assert {r.jd_status for r in linkedin} == {"fetched"}
    assert {r.jd_text for r in linkedin} == {"JD text"}
    indeed = session.scalars(select(JobLeadRow).where(JobLeadRow.source == "indeed")).all()
    assert {r.jd_status for r in indeed} == {"pending"}  # JD fetch is LinkedIn-only in Stage 1


def test_second_run_scans_from_last_success_minus_overlap_and_adds_nothing(session):
    jd = FakeJD(lambda _id: GuestJob(description="JD"))
    _ingest(session, FakeEmails(_emails()), jd)
    last_start = RunRepo(session).last_success_start()
    assert last_start is not None

    second_emails = FakeEmails(_emails())
    run = run_ingest(
        session,
        second_emails,
        jd,
        label="job-alerts",
        first_run_lookback_days=3,
        now=NOW + timedelta(days=1),
    )
    assert run.leads_new == 0 and run.leads_duplicate == 6
    assert second_emails.queries == [build_query("job-alerts", last_start - timedelta(days=1))]


def test_gone_posting_marked_unavailable(session):
    run = _ingest(session, FakeEmails(_emails()), FakeJD(lambda _id: None))
    assert run.status == "succeeded" and run.jds_fetched == 0
    statuses = {
        r.jd_status
        for r in session.scalars(select(JobLeadRow).where(JobLeadRow.source == "linkedin"))
    }
    assert statuses == {"unavailable"}


def test_fetch_errors_leave_jd_pending_and_stop_after_three(session):
    emails = [
        EmailMessage(
            "m1",
            "alerts@linkedin.com",
            "s",
            "".join(
                f'<a href="https://www.linkedin.com/jobs/view/{i}">Job {i}</a>'
                for i in range(1000001, 1000006)
            ),
        )
    ]
    jd = FakeJD(lambda _id: FetchError("429"))
    run = _ingest(session, FakeEmails(emails), jd)
    assert run.status == "succeeded"
    assert len(jd.calls) == 3
    assert any("stopping JD stage" in e for e in run.errors)
    pending = session.scalars(select(JobLeadRow).where(JobLeadRow.jd_status == "pending")).all()
    assert len(pending) == 5  # all still retryable on the next run


def test_bad_email_does_not_stop_the_run(session, monkeypatch):
    import jobagent.ingest.service as service

    real = service.parse_email

    def flaky(sender, html, email_id=None):
        if email_id == "m1":
            raise ValueError("boom")
        return real(sender, html, email_id)

    monkeypatch.setattr(service, "parse_email", flaky)
    run = _ingest(session, FakeEmails(_emails()), FakeJD(lambda _id: None))
    assert run.status == "succeeded"
    assert any("parse failed for email m1" in e for e in run.errors)
    assert run.leads_new == 4


def test_email_source_failure_marks_run_failed(session):
    class Broken:
        def fetch(self, query):
            raise RuntimeError("gmail down")

    run = _ingest(session, Broken(), FakeJD(lambda _id: None))
    assert run.status == "failed"
    assert "gmail down" in run.errors[0]


def test_ctrl_c_marks_run_interrupted_and_keeps_leads(session):
    def interrupt(_job_id):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _ingest(session, FakeEmails(_emails()), FakeJD(interrupt))
    run = session.scalars(select(RunRow)).one()
    assert run.status == "interrupted" and run.finished_at is not None
    assert "interrupted by user" in run.errors
    assert session.scalars(select(JobLeadRow)).all()  # leads saved before the JD stage survive


@pytest.fixture
def app_session():
    """A session configured like `session_scope`: objects stay loaded after commit."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        yield s


def test_no_transaction_is_open_during_the_jd_fetch(app_session):
    LeadRepo(app_session).add_lead(
        JobLead(source="linkedin", url="https://www.linkedin.com/jobs/view/1000001")
    )
    app_session.commit()
    seen = []

    def fetch(_job_id):
        seen.append(app_session.in_transaction())
        return GuestJob(description="JD")

    run = _ingest(app_session, FakeEmails([]), FakeJD(fetch))
    assert run.status == "succeeded" and run.jds_fetched == 1
    assert seen == [False]


def test_no_transaction_is_open_during_the_email_fetch(app_session):
    seen = []

    class Spy:
        def fetch(self, query):
            seen.append(app_session.in_transaction())
            return []

    _ingest(app_session, Spy(), FakeJD(lambda _id: None))
    assert seen == [False]


def test_failed_run_is_still_recorded_in_the_database(app_session):
    class Broken:
        def fetch(self, query):
            raise RuntimeError("gmail down")

    _ingest(app_session, Broken(), FakeJD(lambda _id: None))
    app_session.rollback()  # only committed rows remain
    assert app_session.scalars(select(RunRow.status)).all() == ["failed"]


def test_ingest_is_labelled_as_step_one_of_three(session, capsys):
    _ingest(session, FakeEmails([]), FakeJD(lambda _id: None))
    assert "Step 1/3 ingest" in capsys.readouterr().out
