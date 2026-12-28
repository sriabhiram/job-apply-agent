import logging
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent import ondemand
from jobagent.db.tables import Base, JobLeadRow, LlmCallRow
from jobagent.llm import CallRecord, LLMUnavailable
from jobagent.ondemand import WEB_STEP_PREFIX, tailor_one, web_llm_factory
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead
from tests.test_tailor import BASE, good

NOW = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return engine


def _add(engine, n=1, **kw):
    with Session(engine) as s:
        s.add(_lead(n, **{"id": n, "status": "matched", "score": 90, **kw}))
        s.commit()


def _get(engine, n=1):
    with Session(engine) as s:
        return s.get(JobLeadRow, n)


def _calls(engine, n, step="web_tailor", at=NOW):
    with Session(engine) as s:
        s.add_all(LlmCallRow(step=step, model="m", status="ok", created_at=at) for _ in range(n))
        s.commit()


def _tailor(engine, settings, llm=None, now=NOW, lead_id=1):
    budgets = []

    def make(budget):
        budgets.append(budget)
        return llm or FakeLLM(lambda p, s: good())

    return tailor_one(engine, lead_id, PROFILE, BASE, settings, make, now=now), budgets


def test_tailor_builds_the_kit_and_releases_the_lock(engine, make_settings):
    _add(engine)
    outcome, budgets = _tailor(engine, make_settings())
    lead = _get(engine)
    assert outcome.ok and outcome.message == "kit ready"
    assert lead.status == "kit_ready" and lead.resume_path and lead.cover_letter_path
    assert lead.tailor_started_at is None
    assert budgets == [20]


def test_a_job_being_tailored_is_not_tailored_twice(engine, make_settings):
    _add(engine, status="tailoring", tailor_started_at=NOW - timedelta(minutes=2))
    outcome, budgets = _tailor(engine, make_settings())
    assert not outcome.ok and "already being tailored" in outcome.message
    assert budgets == [] and _get(engine).status == "tailoring"


def test_an_abandoned_tailoring_claim_is_taken_over(engine, make_settings):
    _add(engine, status="tailoring", tailor_started_at=NOW - timedelta(minutes=11))
    outcome, _ = _tailor(engine, make_settings())
    assert outcome.ok and _get(engine).status == "kit_ready"


@pytest.mark.parametrize("status", ["applied", "kit_ready", "dismissed", "new", "later"])
def test_only_matched_or_failed_jobs_are_tailored(engine, make_settings, status):
    _add(engine, status=status)
    outcome, budgets = _tailor(engine, make_settings())
    assert not outcome.ok and status in outcome.message and budgets == []
    assert _get(engine).status == status


def test_a_failed_kit_can_be_tried_again(engine, make_settings):
    _add(engine, status="tailor_failed")
    assert _tailor(engine, make_settings())[0].ok


def test_unknown_job(engine, make_settings):
    outcome, budgets = _tailor(engine, make_settings())
    assert not outcome.ok and "no such job" in outcome.message and budgets == []


def test_the_budget_counts_only_todays_dashboard_calls(engine, make_settings):
    _add(engine)
    _calls(engine, 5, at=NOW - timedelta(hours=1))
    _calls(engine, 1, at=NOW - timedelta(days=1))
    _calls(engine, 1, step="tailor")
    _, budgets = _tailor(engine, make_settings(web_tailor_daily_budget=8))
    assert budgets == [3]


def test_a_spent_budget_refuses_without_calling_gemini(engine, make_settings):
    _add(engine)
    _calls(engine, 2)
    outcome, budgets = _tailor(engine, make_settings(web_tailor_daily_budget=2))
    assert not outcome.ok and "budget" in outcome.message and budgets == []
    assert _get(engine).status == "matched"


def test_a_rejected_kit_marks_the_job_tailor_failed(engine, make_settings):
    _add(engine)
    bad = FakeLLM(lambda p, s: good(employers=["Google"]))
    outcome, _ = _tailor(engine, make_settings(), llm=bad)
    lead = _get(engine)
    assert not outcome.ok and "fact check" in outcome.message
    assert lead.status == "tailor_failed" and "Google" in lead.reason
    assert lead.tailor_started_at is None and lead.resume_path is None


def test_gemini_unavailable_puts_the_job_back(engine, make_settings):
    def down(prompt, schema):
        raise LLMUnavailable("busy")

    _add(engine)
    outcome, _ = _tailor(engine, make_settings(), llm=FakeLLM(down))
    assert not outcome.ok and "try again later" in outcome.message
    assert _get(engine).status == "matched"


def test_an_unexpected_error_puts_the_job_back(engine, make_settings):
    def boom(prompt, schema):
        raise RuntimeError("bug")

    _add(engine)
    outcome, _ = _tailor(engine, make_settings(), llm=FakeLLM(boom))
    assert not outcome.ok and "bug" in outcome.message
    assert _get(engine).status == "matched" and _get(engine).tailor_started_at is None


def test_web_llm_clients_are_budgeted_and_logged_as_web_steps(engine, make_settings):
    llm = web_llm_factory(make_settings(), engine)(3)
    assert llm.budget == 3
    llm._recorder(CallRecord("tailor", "m", "ok", 5))
    with Session(engine) as s:
        assert s.scalars(select(LlmCallRow.step)).all() == [f"{WEB_STEP_PREFIX}tailor"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_superseded_build_writes_nothing(engine, make_settings, fails):
    newer = NOW + timedelta(minutes=11)

    def overtaken(prompt, schema):
        with Session(engine) as s:
            s.execute(update(JobLeadRow).values(tailor_started_at=newer, reason="newer claim"))
            s.commit()
        if fails:
            raise LLMUnavailable("busy")
        return good()

    _add(engine)
    settings = make_settings()
    outcome, _ = _tailor(engine, settings, llm=FakeLLM(overtaken))
    lead = _get(engine)
    assert not outcome.ok
    assert outcome.message == ("#1: a newer Tailor request took over; this result was discarded")
    assert lead.status == "tailoring" and lead.reason == "newer claim"
    assert lead.tailor_started_at == newer.replace(tzinfo=None)
    assert lead.resume_path is None and lead.cover_letter_path is None
    if not fails:
        assert list(Path(settings.output_dir).glob("*/resume.docx"))


def test_a_claim_made_in_another_timezone_is_still_released(engine, make_settings):
    _add(engine)
    now = NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
    outcome, _ = _tailor(engine, make_settings(), now=now)
    assert outcome.ok and _get(engine).status == "kit_ready"


def test_only_one_job_is_tailored_at_a_time(engine, make_settings):
    _add(engine, 1, status="tailoring", tailor_started_at=NOW - timedelta(minutes=2))
    _add(engine, 2)
    outcome, budgets = _tailor(engine, make_settings(), lead_id=2)
    assert not outcome.ok and budgets == []
    assert (
        outcome.message
        == "another job is being tailored (dashboard or daily run); try again shortly"
    )
    assert _get(engine, 2).status == "matched" and _get(engine, 2).tailor_started_at is None


def test_an_abandoned_claim_on_another_job_does_not_block(engine, make_settings):
    _add(engine, 1, status="tailoring", tailor_started_at=NOW - timedelta(minutes=11))
    _add(engine, 2)
    outcome, _ = _tailor(engine, make_settings(), lead_id=2)
    assert outcome.ok and _get(engine, 2).status == "kit_ready"
    assert _get(engine, 1).status == "tailoring"


def test_the_claim_lock_is_not_held_during_the_llm_call(engine, make_settings):
    held = []

    def answer(prompt, schema):
        held.append(ondemand._claim_lock.locked())
        return good()

    _add(engine)
    assert _tailor(engine, make_settings(), llm=FakeLLM(answer))[0].ok
    assert held == [False]


@pytest.mark.parametrize("error", [LLMUnavailable("busy"), RuntimeError("bug")])
def test_a_failed_retry_stays_tailor_failed(engine, make_settings, error):
    def fail(prompt, schema):
        raise error

    _add(engine, status="tailor_failed")
    assert not _tailor(engine, make_settings(), llm=FakeLLM(fail))[0].ok
    assert _get(engine).status == "tailor_failed"
    assert _get(engine).tailor_started_at is None


def test_an_unexpected_error_is_logged_with_its_traceback(engine, make_settings, caplog):
    def boom(prompt, schema):
        raise RuntimeError("bug")

    _add(engine)
    with caplog.at_level(logging.ERROR, logger="jobagent.ondemand"):
        _tailor(engine, make_settings(), llm=FakeLLM(boom))
    assert caplog.records[-1].exc_info[0] is RuntimeError


def test_only_steps_with_the_literal_web_prefix_count(engine, make_settings):
    _add(engine)
    _calls(engine, 4, step="webhook")
    _, budgets = _tailor(engine, make_settings(web_tailor_daily_budget=8))
    assert budgets == [8]


def test_the_reason_keeps_only_the_latest_rejection_and_none_after_success(engine, make_settings):
    _add(engine, reason="fits")
    settings = make_settings()
    for skill in ("Kubernetes", "Terraform"):
        rejected = FakeLLM(lambda p, s, skill=skill: good(skills=[skill]))
        assert not _tailor(engine, settings, llm=rejected)[0].ok
    reason = _get(engine).reason
    assert reason == "fits | tailoring rejected: skill not in base resume: Terraform"

    def busy(prompt, schema):
        raise LLMUnavailable("busy")

    _tailor(engine, settings, llm=FakeLLM(busy))
    assert _get(engine).reason == reason  # nothing newer to replace it with

    assert _tailor(engine, settings)[0].ok
    assert _get(engine).reason == "fits"


@pytest.mark.parametrize(
    "before",
    [
        "tailoring rejected: a",
        "tailoring rejected: a | b | tailoring rejected: c",
    ],
)
def test_success_clears_every_earlier_rejection(engine, make_settings, before):
    _add(engine, status="tailor_failed", reason=before)
    assert _tailor(engine, make_settings())[0].ok
    assert not _get(engine).reason
