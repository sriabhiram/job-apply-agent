import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow
from jobagent.llm import LLMUnavailable
from jobagent.profile import read_resume
from jobagent.tailor import (
    Tailored,
    TailorRejected,
    find_violations,
    tailor_lead,
    tailor_matched,
)
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead

BASE = (
    "Ada Lovelace\nSenior Engineer at Analytical Engines Ltd, 2019 - 2024\n"
    "Built Python and PostgreSQL services. Cut latency by 40%.\nSkills: Python, PostgreSQL, SQL"
)


def good(**kw) -> Tailored:
    base = dict(
        resume_markdown="# Ada Lovelace\n## Experience\n- Senior Engineer, Analytical Engines Ltd "
        "(2019 - 2024)\n- Cut latency by 40% with Python and PostgreSQL",
        cover_letter="Dear team,\n\nI cut latency by 40%.",
        employers=["Analytical Engines Ltd"],
        job_titles=["Senior Engineer"],
        skills=["Python", "PostgreSQL"],
    )
    return Tailored(**{**base, **kw})


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:  # same as session_scope in production
        yield s


# ------------------------------------------------------------ the fact check


def test_faithful_output_has_no_violations():
    assert find_violations(good(), BASE) == []


@pytest.mark.parametrize(
    "change,fragment",
    [
        ({"employers": ["Google"]}, "employer not in base resume: Google"),
        ({"job_titles": ["Staff Engineer"]}, "job title not in base resume: Staff Engineer"),
        ({"skills": ["Kubernetes"]}, "skill not in base resume: Kubernetes"),
        (
            {"resume_markdown": "# Ada\n- Cut latency by 90%"},
            "number or date not in base resume: 90",
        ),
        ({"cover_letter": "I have 12 years of experience."}, "not in base resume: 12"),
    ],
)
def test_fabricated_claims_are_reported(change, fragment):
    violations = find_violations(good(**change), BASE)
    assert any(fragment in v for v in violations), violations


def test_skill_matching_is_whole_word_and_case_insensitive():
    assert find_violations(good(skills=["sql"]), BASE) == []  # "SQL" is listed in BASE
    # "Java" must not be satisfied by "Javascript"
    assert find_violations(good(skills=["Java"]), BASE + " Javascript") == [
        "skill not in base resume: Java"
    ]


# ------------------------------------------------------------ tailor_lead


def test_tailor_lead_writes_docx_and_trims_jd(tmp_path):
    llm = FakeLLM(lambda prompt, schema: good())
    lead = _lead(1, jd_text="x" * 10000)
    lead.id = 1
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))

    text = read_resume(lead.resume_path)
    assert "Ada Lovelace" in text and "PostgreSQL" in text
    assert "I cut latency by 40%." in read_resume(lead.cover_letter_path)
    step, prompt = llm.calls[0]
    assert step == "tailor"
    assert "ONLY facts present in the base resume" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt


def test_tailor_lead_retries_once_with_the_violations_listed(tmp_path):
    answers = iter([good(skills=["Kubernetes"]), good()])
    llm = FakeLLM(lambda p, s: next(answers))
    lead = _lead(1)
    lead.id = 1
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert [step for step, _ in llm.calls] == ["tailor", "tailor_retry"]
    assert "skill not in base resume: Kubernetes" in llm.calls[1][1]
    assert lead.resume_path is not None


def test_tailor_lead_rejects_after_a_second_failure(tmp_path):
    llm = FakeLLM(lambda p, s: good(employers=["Google"]))
    lead = _lead(1)
    lead.id = 1
    with pytest.raises(TailorRejected) as info:
        tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert "Google" in str(info.value)
    assert lead.resume_path is None  # nothing is written for a rejected kit
    assert not (tmp_path / "1").exists()


# ------------------------------------------------------------ tailor_matched


def _matched(session, n, score, **kw):
    lead = _lead(n, status="matched", score=score, reason="fits", **kw)
    session.add(lead)
    session.commit()
    return lead


def test_tailor_matched_builds_best_scores_first_up_to_the_cap(session, make_settings):
    for n, score in [(1, 70), (2, 95), (3, 80)]:
        _matched(session, n, score)
    llm = FakeLLM(lambda p, s: good())
    settings = make_settings(daily_kit_cap=2)
    assert tailor_matched(session, PROFILE, BASE, llm, settings) == 2
    by_n = {r.external_job_id: r.status for r in session.query(JobLeadRow)}
    assert by_n == {"1": "matched", "2": "kit_ready", "3": "kit_ready"}


def test_tailor_matched_marks_rejected_kits_and_continues(session, make_settings):
    for n, score in [(1, 90), (2, 80)]:
        _matched(session, n, score)
    # first lead (score 90) is rejected twice, second succeeds
    outputs = iter([good(skills=["Kubernetes"]), good(skills=["Kubernetes"]), good()])
    llm = FakeLLM(lambda p, s: next(outputs))
    assert tailor_matched(session, PROFILE, BASE, llm, make_settings()) == 1
    by_n = {r.external_job_id: r for r in session.query(JobLeadRow)}
    assert by_n["1"].status == "tailor_failed" and "Kubernetes" in by_n["1"].reason
    assert by_n["2"].status == "kit_ready"


def test_tailor_matched_stops_when_llm_is_unavailable(session, make_settings, capsys):
    _matched(session, 1, 90)
    _matched(session, 2, 80)

    def down(prompt, schema):
        raise LLMUnavailable("every model failed")

    assert tailor_matched(session, PROFILE, BASE, FakeLLM(down), make_settings()) == 0
    assert {r.status for r in session.query(JobLeadRow)} == {"matched"}
    assert "Gemini unavailable" in capsys.readouterr().out


def test_unexpected_error_marks_only_that_job(session, make_settings):
    _matched(session, 1, 90)
    _matched(session, 2, 80)
    outputs = iter([RuntimeError("disk full"), good()])

    def handler(prompt, schema):
        item = next(outputs)
        if isinstance(item, Exception):
            raise item
        return item

    assert tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings()) == 1
    by_n = {r.external_job_id: r for r in session.query(JobLeadRow)}
    assert by_n["1"].status == "error" and "disk full" in by_n["1"].reason
    assert by_n["2"].status == "kit_ready"


def test_no_transaction_is_open_during_the_llm_call(session, make_settings):
    for n in (1, 2):
        _matched(session, n, 90 - n)
    seen = []

    def handler(prompt, schema):
        seen.append(session.in_transaction())
        return good()

    tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings())
    assert seen == [False, False]
