import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent import apply
from jobagent.apply import build_task
from jobagent.db.tables import Base
from jobagent.llm import LLMInvalidOutput, LLMModelNotFound
from tests.test_evaluate import PROFILE, _lead


def test_apply_task_has_guardrails_and_candidate_details_but_not_preferences():
    lead = _lead(7)
    task = build_task(lead, PROFILE)
    assert 'Apply for the job "Senior Python Developer" at "Acme"' in task
    assert "https://www.linkedin.com/jobs/view/7/" in task
    assert "Do NOT apply on LinkedIn" in task
    assert "STOP before the final Submit" in task and "NEVER click it" in task
    assert "ada@example.com" in task
    assert "min_score" not in task and "preferences" not in task


def test_no_transaction_is_open_during_the_browser_run_or_the_prompt(
    monkeypatch, make_settings, tmp_path
):
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    seen = []

    with Session(engine, expire_on_commit=False) as session:  # same as session_scope

        class FakeAgent:
            def __init__(self, *args, **kwargs):
                pass

            async def run(self, **kwargs):
                seen.append(("agent", session.in_transaction()))
                return self

            def final_result(self):
                return "done"

        def fake_input(prompt):
            seen.append(("input", session.in_transaction()))
            return "s"

        monkeypatch.setattr(apply, "Agent", FakeAgent)
        monkeypatch.setattr(apply, "Browser", lambda *args, **kwargs: None)
        monkeypatch.setattr(apply, "ChatGoogle", lambda **kwargs: None)
        monkeypatch.setattr("builtins.input", fake_input)
        resume_path = str(tmp_path / "resume.docx")  # already tailored: no tailoring commit
        lead = _lead(1, status="kit_ready", score=90, resume_path=resume_path)
        session.add(lead)
        session.commit()

        asyncio.run(apply.apply_ready(session, PROFILE, "resume", make_settings(), 5))

        assert seen == [("agent", False), ("input", False)]
        assert lead.status == "skipped"


@pytest.fixture
def two_untailored_leads(monkeypatch):
    """A session with two matched leads and no real browser or Gemini."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(apply, "Browser", lambda *args, **kwargs: None)
    monkeypatch.setattr(apply, "ChatGoogle", lambda **kwargs: None)
    monkeypatch.setattr(apply, "LLMClient", lambda settings: None)
    with Session(engine, expire_on_commit=False) as session:
        session.add_all([_lead(n, status="matched", score=90 - n) for n in (1, 2)])
        session.commit()
        yield session


def test_apply_skips_a_job_with_invalid_model_output(
    two_untailored_leads, monkeypatch, make_settings, capsys
):
    tried = []

    def invalid(lead, *args):
        tried.append(lead.external_job_id)
        raise LLMInvalidOutput("no valid output")

    monkeypatch.setattr(apply, "tailor_lead", invalid)

    asyncio.run(apply.apply_ready(two_untailored_leads, PROFILE, "resume", make_settings(), 5))

    assert tried == ["1", "2"]
    assert "could not tailor (no valid output): skipping this job" in capsys.readouterr().out


def test_apply_lets_a_missing_model_error_propagate(
    two_untailored_leads, monkeypatch, make_settings
):
    def missing(*args):
        raise LLMModelNotFound("no model found")

    monkeypatch.setattr(apply, "tailor_lead", missing)

    with pytest.raises(LLMModelNotFound):
        asyncio.run(apply.apply_ready(two_untailored_leads, PROFILE, "resume", make_settings(), 5))
