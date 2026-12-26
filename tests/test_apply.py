import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent import apply
from jobagent.apply import build_task
from jobagent.db.tables import Base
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
