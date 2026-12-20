from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from jobagent.db.repo import LeadRepo, RunRepo
from jobagent.db.tables import Base
from jobagent.models import JobLead


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _lead(**kw):
    base = dict(
        source="linkedin",
        url="https://www.linkedin.com/jobs/view/3812345678/?trackingId=a",
        title="Python Developer",
        company="Acme",
        location="Bengaluru",
    )
    return JobLead(**{**base, **kw})


def test_add_lead_new_then_duplicate_same_job_different_tracking(session):
    repo = LeadRepo(session)
    row, outcome = repo.add_lead(_lead())
    assert outcome == "new" and row.external_job_id == "3812345678"
    row2, outcome2 = repo.add_lead(
        _lead(url="https://www.linkedin.com/comm/jobs/view/3812345678?trk=x")
    )
    assert outcome2 == "duplicate" and row2 is None


def test_same_company_title_location_other_source_is_flagged_not_dropped(session):
    repo = LeadRepo(session)
    first, _ = repo.add_lead(_lead())
    second, outcome = repo.add_lead(
        _lead(source="indeed", url="https://in.indeed.com/viewjob?jk=abc123")
    )
    session.flush()
    assert outcome == "new"
    assert second.possible_duplicate_of == first.id


def test_leads_missing_jd_skips_flagged_duplicates(session):
    repo = LeadRepo(session)
    first, _ = repo.add_lead(_lead())
    repo.add_lead(_lead(url="https://www.linkedin.com/jobs/view/3999999999/"))  # same cross key
    session.flush()
    pending = repo.leads_missing_jd("linkedin")
    assert [r.id for r in pending] == [first.id]


def test_set_jd_marks_fetched(session):
    repo = LeadRepo(session)
    row, _ = repo.add_lead(_lead())
    repo.set_jd(row, "fetched", "Great job")
    assert row.jd_status == "fetched" and row.jd_text == "Great job" and row.jd_fetched_at


def test_run_repo_last_success_start(session):
    runs = RunRepo(session)
    assert runs.last_success_start() is None
    failed = runs.start()
    runs.finish(failed, "failed")
    ok = runs.start()
    runs.finish(ok, "succeeded")
    session.flush()
    assert runs.last_success_start() is not None


def test_leads_missing_jd_ignores_leads_older_than_cap(session):
    repo = LeadRepo(session)
    old, _ = repo.add_lead(_lead())
    old.first_seen = old.first_seen - timedelta(days=8)
    fresh, _ = repo.add_lead(
        _lead(url="https://www.linkedin.com/jobs/view/3999999999/", title="Other")
    )
    session.flush()
    assert [r.id for r in repo.leads_missing_jd("linkedin", max_age_days=7)] == [fresh.id]


def test_fill_missing_details_sets_fields_and_cross_key(session):
    repo = LeadRepo(session)
    row, _ = repo.add_lead(_lead(title=None, company=None, location="Pune"))
    assert row.cross_key is None
    repo.fill_missing_details(row, title="Data Engineer", company="Initech")
    assert (row.title, row.company) == ("Data Engineer", "Initech")
    assert row.cross_key == "initech|data engineer|pune"
    repo.fill_missing_details(row, title="Ignored", company="Ignored")
    assert (row.title, row.company) == ("Data Engineer", "Initech")
