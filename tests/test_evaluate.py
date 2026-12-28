import re

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow
from jobagent.evaluate import BATCH_SIZE, BatchEvaluation, Verdict, evaluate_new, prefilter
from jobagent.llm import LLMInvalidOutput, LLMModelNotFound, LLMUnavailable
from tests.fakes import FakeLLM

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
def session(request):
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    # Default is the same as session_scope in production; tests may override it indirectly.
    with Session(engine, expire_on_commit=getattr(request, "param", False)) as s:
        yield s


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


def _score_all(prompt, schema, score=80, apply=True):
    """Fake Gemini: return one verdict for every `id=N` in the prompt."""
    ids = [int(i) for i in re.findall(r"### JOB id=(\d+)", prompt)]
    return BatchEvaluation(
        verdicts=[
            Verdict(id=i, score=score, apply=apply, reason="fits", matched_skills=[]) for i in ids
        ]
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


def test_evaluate_prefilters_free_and_batches_the_rest(session):
    llm = FakeLLM(_score_all)
    good = [_lead(n) for n in range(1, 13)]  # 12 jobs -> batches of 10 and 2
    bad = [_lead(20, title="Sales Manager"), _lead(21, jd_text="Java only")]
    ineligible = [
        _lead(30, jd_status="pending", jd_text=None),  # no JD yet
        _lead(31, possible_duplicate_of=1),  # same job as another
    ]
    session.add_all(good + bad + ineligible)
    session.commit()

    assert evaluate_new(session, PROFILE, "resume", llm) == 12
    prompts = [p for _, p in llm.calls]
    assert len(prompts) == 2 and BATCH_SIZE == 10
    assert prompts[0].count("### JOB id=") == 10 and prompts[1].count("### JOB id=") == 2
    assert prompts[0].count("CANDIDATE RESUME") == 1
    assert {step for step, _ in llm.calls} == {"score"}
    by_n = {row.external_job_id: row for row in session.query(JobLeadRow)}
    assert by_n["1"].status == "matched" and by_n["1"].score == 80
    assert by_n["20"].status == "skipped" and by_n["20"].reason.startswith("prefilter:")
    assert by_n["21"].status == "skipped"
    assert by_n["30"].status == "new" and by_n["31"].status == "new"


def test_evaluate_applies_model_decision_and_min_score(session):
    session.add(_lead(1))
    session.commit()
    llm = FakeLLM(lambda p, s: _score_all(p, s, score=40, apply=True))
    assert evaluate_new(session, PROFILE, "resume", llm) == 0
    assert session.query(JobLeadRow).one().status == "skipped"  # below min_score


def test_evaluate_leaves_jobs_without_a_verdict_for_next_run(session):
    def partial(prompt, schema):
        return BatchEvaluation(
            verdicts=[Verdict(id=1, score=90, apply=True, reason="ok", matched_skills=[])]
        )

    session.add_all([_lead(1), _lead(2)])
    session.commit()
    assert evaluate_new(session, PROFILE, "resume", FakeLLM(partial)) == 1
    by_n = {row.external_job_id: row.status for row in session.query(JobLeadRow)}
    assert by_n == {"1": "matched", "2": "new"}


def test_evaluate_stops_cleanly_when_llm_is_unavailable(session, capsys):
    state = {"n": 0}

    def flaky(prompt, schema):
        state["n"] += 1
        if state["n"] == 2:
            raise LLMUnavailable("every model failed")
        return _score_all(prompt, schema)

    session.add_all([_lead(n) for n in range(1, 16)])  # 2 batches
    session.commit()
    assert evaluate_new(session, PROFILE, "resume", FakeLLM(flaky)) == 10
    statuses = [r.status for r in session.query(JobLeadRow).order_by(JobLeadRow.id)]
    assert statuses == ["matched"] * 10 + ["new"] * 5
    assert "Gemini unavailable" in capsys.readouterr().out


def test_evaluate_skips_a_batch_with_invalid_output(session, capsys):
    state = {"n": 0}

    def first_batch_bad(prompt, schema):
        state["n"] += 1
        if state["n"] == 1:
            raise LLMInvalidOutput("no valid output")
        return _score_all(prompt, schema)

    session.add_all([_lead(n) for n in range(1, 16)])  # 2 batches
    session.commit()
    assert evaluate_new(session, PROFILE, "resume", FakeLLM(first_batch_bad)) == 5
    statuses = [r.status for r in session.query(JobLeadRow).order_by(JobLeadRow.id)]
    assert statuses == ["new"] * 10 + ["matched"] * 5
    assert "batch returned invalid output" in capsys.readouterr().out


def test_evaluate_lets_a_missing_model_error_propagate(session):
    def missing(prompt, schema):
        raise LLMModelNotFound("no such model")

    session.add(_lead(1))
    session.commit()
    with pytest.raises(LLMModelNotFound):
        evaluate_new(session, PROFILE, "resume", FakeLLM(missing))


@pytest.mark.parametrize("session", [False, True], indirect=True, ids=["keep", "expire"])
def test_no_transaction_is_open_during_the_llm_call(session):
    # With expire_on_commit=True, building the prompt reloads rows and begins a transaction,
    # so only that variant notices a missing commit before the LLM call.
    seen = []

    def handler(prompt, schema):
        seen.append(session.in_transaction())
        return _score_all(prompt, schema)

    session.add_all([_lead(n) for n in range(1, 13)])
    session.commit()
    evaluate_new(session, PROFILE, "resume", FakeLLM(handler))
    assert seen == [False, False]


def test_matched_skills_are_kept_only_when_the_resume_names_them(session):
    def scored(prompt, schema):
        skills = ["Python", "Kubernetes", "PostgreSQL", "python"]
        return BatchEvaluation(
            verdicts=[Verdict(id=1, score=90, apply=True, reason="ok", matched_skills=skills)]
        )

    session.add(_lead(1))
    session.commit()
    evaluate_new(session, PROFILE, "Built Python and PostgreSQL services.", FakeLLM(scored))
    assert session.query(JobLeadRow).one().matched_skills == ["Python", "PostgreSQL"]


def test_matched_skills_are_capped(session):
    def scored(prompt, schema):
        skills = [f"skill{n}" for n in range(12)]
        return BatchEvaluation(
            verdicts=[Verdict(id=1, score=90, apply=True, reason="ok", matched_skills=skills)]
        )

    session.add(_lead(1))
    session.commit()
    resume = " ".join(f"skill{n}" for n in range(12))
    evaluate_new(session, PROFILE, resume, FakeLLM(scored))
    assert session.query(JobLeadRow).one().matched_skills == [f"skill{n}" for n in range(8)]
