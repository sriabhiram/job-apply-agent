from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.actions import ActionRefused, back_to_ready, dismiss, mark_later
from jobagent.db.tables import Base, JobLeadRow
from jobagent.housekeeping import archive_applied
from tests.test_housekeeping import _kit


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        yield s


@pytest.fixture
def settings(make_settings):
    return make_settings()


def _plain(session, n, status="matched"):
    lead = JobLeadRow(
        id=n, source="linkedin", url=f"https://x/{n}", dedupe_key=str(n), status=status
    )
    session.add(lead)
    session.commit()
    return lead


@pytest.mark.parametrize("status", ["matched", "kit_ready", "notified", "tailor_failed"])
def test_later_keeps_the_kit(session, settings, status):
    lead, folder = _kit(settings, session, 1, status=status)
    assert mark_later(session, 1).status == "later"
    assert lead.acted_at is not None and folder.exists() and lead.resume_path


def test_back_to_ready_restores_kit_ready_or_matched(session, settings):
    with_kit, _ = _kit(settings, session, 1, status="later")
    without = _plain(session, 2, status="later")
    assert back_to_ready(session, 1).status == "kit_ready"
    assert back_to_ready(session, 2).status == "matched"
    assert with_kit.acted_at is not None and without.acted_at is not None


def test_dismiss_deletes_the_kit(session, settings):
    lead, folder = _kit(settings, session, 1)
    assert dismiss(session, 1, settings).status == "dismissed"
    assert not folder.exists() and lead.resume_path is None and lead.cover_letter_path is None


def test_dismiss_never_deletes_outside_the_output_dir(session, settings, tmp_path):
    lead, _ = _kit(settings, session, 1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "resume.docx").write_text("precious")
    lead.resume_path = str(elsewhere / "resume.docx")
    session.commit()
    dismiss(session, 1, settings)
    assert (elsewhere / "resume.docx").exists()


@pytest.mark.parametrize(
    "action,status",
    [
        (lambda s, st: mark_later(s, 1), "applied"),
        (lambda s, st: mark_later(s, 1), "tailoring"),
        (lambda s, st: back_to_ready(s, 1), "matched"),
        (lambda s, st: dismiss(s, 1, st), "applied"),
    ],
)
def test_actions_refuse_other_statuses(session, settings, action, status):
    _plain(session, 1, status=status)
    with pytest.raises(ActionRefused, match=f"while the job is {status}"):
        action(session, settings)
    assert session.get(JobLeadRow, 1).status == status


def test_actions_refuse_unknown_jobs(session, settings):
    with pytest.raises(ActionRefused, match="no such job"):
        mark_later(session, 99)


def test_applied_records_the_note(session, settings):
    lead, _ = _kit(settings, session, 1)
    archive_applied(session, [1], settings, note="  referral from Priya ")
    assert lead.status == "applied" and lead.user_note == "referral from Priya"


def test_applied_without_a_note_keeps_none(session, settings):
    lead, _ = _kit(settings, session, 1)
    archive_applied(session, [1], settings, note="  ")
    assert lead.user_note is None
    assert not Path(settings.output_dir, "Acme_Engineer_1").exists()
