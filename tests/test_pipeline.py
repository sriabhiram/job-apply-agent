import re

import pytest
from google.genai import errors
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from jobagent import pipeline
from jobagent.apply import build_task
from jobagent.db.tables import Base, JobLeadRow
from jobagent.pipeline import (
    BATCH_SIZE,
    BatchEvaluation,
    Tailored,
    Verdict,
    prefilter,
    read_resume,
    tailor_lead,
    write_docx,
)
from jobagent.settings import Settings

PROFILE = {
    "name": "Ada Lovelace",
    "email": "ada@example.com",
    "preferences": {
        "titles": ["Senior Python Developer", "Backend Engineer"],
        "locations": ["Bengaluru", "Remote"],
        "avoid": ["staffing"],
        "skills": ["python", "postgresql", "fastapi"],
        "min_score": 60,
    },
}
GOOD_JD = "We use Python and PostgreSQL daily."


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    return Settings(_env_file=None, output_dir=str(tmp_path / "out"))


def _lead(n, **kw):
    base = dict(
        source="linkedin",
        url=f"https://www.linkedin.com/jobs/view/{n}/",
        external_job_id=str(n),
        dedupe_key=f"linkedin:{n}",
        title="Senior Python Developer",
        company="Acme",
        location="Bengaluru, Karnataka, India",
        jd_status="fetched",
        jd_text=GOOD_JD,
    )
    return JobLeadRow(**{**base, **kw})


def _score_all(prompt, schema, _settings, score=80, apply=True):
    """Fake Gemini: return one verdict for every `id=N` in the prompt."""
    ids = [int(i) for i in re.findall(r"### JOB id=(\d+)", prompt)]
    return BatchEvaluation(
        verdicts=[Verdict(id=i, score=score, apply=apply, reason="fits") for i in ids]
    )


# ---------------------------------------------------------------- prefilter (free, no LLM)


@pytest.mark.parametrize(
    "kw,expected",
    [
        ({}, None),
        ({"title": "Sales Manager"}, "does not resemble"),
        ({"title": "Technical Leader (Backend, Python, Docker)"}, None),  # title names a skill
        ({"location": "Mumbai, India"}, "preferred locations"),
        ({"location": "India", "title": "Backend Engineer (Remote)"}, None),  # remote is wanted
        ({"location": None}, None),  # unknown location is not a reason to drop
        ({"company": "Acme Staffing Ltd"}, "avoid list"),
        ({"jd_text": "We use Java."}, "only 0 of your skills"),
        ({"jd_text": "Python only."}, "only 1 of your skills"),
        ({"jd_text": "FastAPI and Python"}, None),
    ],
)
def test_prefilter(kw, expected):
    reason = prefilter(_lead(1, **kw), PROFILE["preferences"])
    if expected is None:
        assert reason is None
    else:
        assert expected in reason


def test_prefilter_without_skills_only_uses_other_rules():
    prefs = {k: v for k, v in PROFILE["preferences"].items() if k != "skills"}
    assert prefilter(_lead(1, jd_text="Java"), prefs) is None


def test_prefilter_skill_match_is_whole_word_and_handles_symbols():
    prefs = {"skills": ["c++", "go"], "min_skill_hits": 2}
    assert prefilter(_lead(1, jd_text="we write c++ and go services"), prefs) is None
    assert prefilter(_lead(1, jd_text="django and mongo"), prefs) is not None  # 'go' inside words


# ---------------------------------------------------------------- batched evaluation


def test_evaluate_prefilters_free_and_batches_the_rest(session, settings, monkeypatch):
    calls = []

    def fake_ask(prompt, schema, s):
        calls.append(prompt)
        return _score_all(prompt, schema, s)

    monkeypatch.setattr(pipeline, "ask", fake_ask)
    good = [_lead(n) for n in range(1, 13)]  # 12 jobs -> 2 batches of 10 + 2
    bad = [_lead(20, title="Sales Manager"), _lead(21, jd_text="Java only")]
    ineligible = [
        _lead(30, jd_status="pending", jd_text=None),  # no JD yet
        _lead(31, possible_duplicate_of=1),  # same job as another
    ]
    session.add_all(good + bad + ineligible)
    session.commit()

    assert pipeline.evaluate_new(session, PROFILE, "resume", settings) == 12
    assert len(calls) == 2 and BATCH_SIZE == 10
    assert calls[0].count("### JOB id=") == 10 and calls[1].count("### JOB id=") == 2
    assert calls[0].count("CANDIDATE RESUME") == 1  # resume sent once per batch, not per job
    by_n = {row.external_job_id: row for row in session.query(JobLeadRow)}
    assert by_n["1"].status == "ready" and by_n["1"].score == 80
    assert by_n["20"].status == "skipped" and by_n["20"].reason.startswith("prefilter:")
    assert by_n["21"].status == "skipped"
    assert by_n["30"].status == "new" and by_n["31"].status == "new"


def test_evaluate_applies_model_decision_and_min_score(session, settings, monkeypatch):
    monkeypatch.setattr(
        pipeline, "ask", lambda p, s, st: _score_all(p, s, st, score=40, apply=True)
    )
    session.add(_lead(1))
    session.commit()
    assert pipeline.evaluate_new(session, PROFILE, "resume", settings) == 0
    assert session.query(JobLeadRow).one().status == "skipped"  # score below min_score


def test_evaluate_leaves_jobs_without_a_verdict_for_next_run(session, settings, monkeypatch):
    def partial(prompt, schema, _settings):
        return BatchEvaluation(verdicts=[Verdict(id=1, score=90, apply=True, reason="ok")])

    monkeypatch.setattr(pipeline, "ask", partial)
    session.add_all([_lead(1), _lead(2)])
    session.commit()
    assert pipeline.evaluate_new(session, PROFILE, "resume", settings) == 1
    by_n = {row.external_job_id: row.status for row in session.query(JobLeadRow)}
    assert by_n == {"1": "ready", "2": "new"}


def test_evaluate_stops_cleanly_on_quota_error_and_keeps_earlier_batches(
    session, settings, monkeypatch, capsys
):
    state = {"n": 0}

    def flaky(prompt, schema, s):
        state["n"] += 1
        if state["n"] == 2:
            raise errors.ClientError(429, {"error": {"message": "quota"}})
        return _score_all(prompt, schema, s)

    monkeypatch.setattr(pipeline, "ask", flaky)
    session.add_all([_lead(n) for n in range(1, 16)])  # 2 batches
    session.commit()
    assert pipeline.evaluate_new(session, PROFILE, "resume", settings) == 10
    statuses = [r.status for r in session.query(JobLeadRow).order_by(JobLeadRow.id)]
    assert statuses == ["ready"] * 10 + ["new"] * 5
    assert "Gemini error (429)" in capsys.readouterr().out


def test_retry_only_on_transient_errors():
    assert pipeline._is_retryable(errors.ClientError(429, {"error": {}}))
    assert pipeline._is_retryable(errors.ServerError(503, {"error": {}}))
    assert not pipeline._is_retryable(errors.ClientError(400, {"error": {}}))
    assert not pipeline._is_retryable(ValueError("x"))


# ---------------------------------------------------------------- tailoring (lazy, per lead)


def test_tailor_lead_writes_docx_and_trims_jd(session, settings, monkeypatch):
    prompts = []

    def fake_ask(prompt, schema, _settings):
        prompts.append(prompt)
        return Tailored(
            resume_markdown="# Ada Lovelace\n## Skills\n- Python\n- **SQL**",
            cover_letter="Dear team,\n\nI would love to join.",
        )

    monkeypatch.setattr(pipeline, "ask", fake_ask)
    lead = _lead(1, jd_text="x" * 10000)
    session.add(lead)
    session.commit()

    tailor_lead(lead, PROFILE, "base resume text", settings)
    assert lead.resume_path.endswith("resume.docx")
    text = read_resume(lead.resume_path)
    assert "Ada Lovelace" in text and "Python" in text and "SQL" in text and "**" not in text
    assert "I would love to join." in read_resume(lead.cover_letter_path)
    assert "ONLY facts present in the base resume" in prompts[0]
    assert "base resume text" in prompts[0]
    assert "x" * 3000 in prompts[0] and "x" * 3001 not in prompts[0]


# ---------------------------------------------------------------- files and apply task


def test_read_resume_includes_table_cells_and_plain_text(tmp_path):
    from docx import Document

    doc = Document()
    doc.add_paragraph("Ada Lovelace")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Python, SQL"
    path = tmp_path / "r.docx"
    doc.save(str(path))
    assert read_resume(str(path)) == "Ada Lovelace\nPython, SQL"

    txt = tmp_path / "r.md"
    txt.write_text("# plain")
    assert read_resume(str(txt)) == "# plain"


def test_write_docx_creates_parent_dirs(tmp_path):
    target = tmp_path / "a" / "b" / "x.docx"
    write_docx("# Title\ntext", target)
    assert target.exists()


def test_apply_task_has_guardrails_and_candidate_details_but_not_preferences():
    lead = _lead(7)
    task = build_task(lead, PROFILE)
    assert 'Apply for the job "Senior Python Developer" at "Acme"' in task
    assert "https://www.linkedin.com/jobs/view/7/" in task
    assert "Do NOT apply on LinkedIn" in task
    assert "STOP before the final Submit" in task and "NEVER click it" in task
    assert "ada@example.com" in task
    assert "min_score" not in task and "preferences" not in task
