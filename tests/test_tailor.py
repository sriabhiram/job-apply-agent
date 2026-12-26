import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent import tailor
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
        cover_letter="Dear team,\n\nI cut latency by 40%. I am applying for the "
        "Senior Python Developer role at Acme.",
        employers=["Analytical Engines Ltd"],
        job_titles=["Senior Engineer"],
        skills=["Python", "PostgreSQL"],
    )
    return Tailored(**{**base, **kw})


def check(out: Tailored, base: str = BASE) -> list[str]:
    """find_violations as tailor_lead calls it for the `_lead` job."""
    return find_violations(
        out,
        base,
        allowed_text="Acme Senior Python Developer Bengaluru, Karnataka, India",
        candidate_name="Ada Lovelace",
    )


def letter(body: str) -> str:
    return f"Dear team,\n\n{body} I am applying for the Senior Python Developer role at Acme."


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:  # same as session_scope in production
        yield s


# ------------------------------------------------------------ the fact check


def test_faithful_output_has_no_violations():
    assert check(good()) == []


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
    violations = check(good(**change))
    assert any(fragment in v for v in violations), violations


def test_skill_matching_is_whole_word_and_case_insensitive():
    assert check(good(skills=["sql"])) == []  # "SQL" is listed in BASE
    # "Java" must not be satisfied by "Javascript"
    assert check(good(skills=["Java"]), BASE + " Javascript") == ["skill not in base resume: Java"]


def _unlisted(**kw) -> Tailored:
    """A fabricated text whose self-reported lists admit nothing."""
    return good(employers=[], job_titles=[], skills=[], **kw)


@pytest.mark.parametrize("term", ["Google", "Kubernetes", "PhD", "GraphQL", "k8s", "C#"])
def test_unlisted_fabrications_in_the_resume_are_flagged(term):
    out = _unlisted(resume_markdown=f"# Ada Lovelace\n## Experience\n- Built services with {term}")
    assert check(out) == [f"term not in base resume: {term}"]


def test_unlisted_fabrications_in_the_cover_letter_are_flagged_once():
    out = _unlisted(cover_letter=letter("I hold a PhD and know Kubernetes, Kubernetes daily."))
    assert check(out) == [
        "term not in base resume: PhD",
        "term not in base resume: Kubernetes",
    ]


def test_heading_lines_cannot_smuggle_in_claims():
    out = _unlisted(resume_markdown="# Ada Lovelace\n## Kubernetes Certifications")
    assert check(out) == ["term not in base resume: Kubernetes"]


def test_job_description_words_are_not_allowed(tmp_path):
    llm = FakeLLM(lambda p, s: _unlisted(cover_letter=letter("I know Terraform.")))
    lead = _lead(1, jd_text="We need Terraform.")
    lead.id = 1
    with pytest.raises(TailorRejected) as info:
        tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert info.value.violations == ["term not in base resume: Terraform"]


DATED = BASE + "\nEngineer, Jan 2020 - Mar 2022"


@pytest.mark.parametrize(
    "written",
    ["Jan 2020 - Mar 2022", "JAN 2020 \u2013 mar 2022", "January 2020\u2014March 2022"],
)
def test_date_range_matches_across_dash_case_and_month_spelling(written):
    out = good(resume_markdown=f"# Ada Lovelace\n- Engineer, {written}")
    assert check(out, DATED) == []


@pytest.mark.parametrize("field", ["resume_markdown", "cover_letter"])
@pytest.mark.parametrize("written", ["Jan 2020 - Present", "Jan 2020 \u2013 current"])
def test_stretched_date_range_is_flagged(field, written):
    violations = check(good(**{field: f"Engineer, {written}"}), DATED)
    assert f"date range not in base resume: {written}" in violations


def test_range_built_from_real_years_is_flagged():
    base = BASE + "\nIntern, 2015 - 2016"
    out = good(resume_markdown="# Ada Lovelace\n- Senior Engineer, 2015 - 2024")
    assert check(out, base) == ["date range not in base resume: 2015 - 2024"]


def test_punctuation_variants_of_base_facts_pass():
    base = BASE + "\nOwned CI/CD for Research and Development, 1000 users."
    out = good(
        employers=["Analytical Engines, Ltd."],
        skills=["CI / CD", "Research & Development"],
        resume_markdown="# Ada Lovelace\n- Owned CI / CD for Research & Development, 1,000 users",
    )
    assert check(out, base) == []


def test_digits_inside_names_are_not_numbers():
    base = BASE + "\nDeployed to S3 and EC2."
    out = good(resume_markdown="# Ada Lovelace\n- Deployed to S3 and EC2")
    assert check(out, BASE + " S3 EC2") == []
    assert check(out, base) == []
    assert [v for v in check(out) if v.startswith("number")] == []


@pytest.mark.parametrize("claim", ["$7M", "7x", "7+", "7,500"])
def test_numbers_with_suffixes_are_still_checked(claim):
    violations = check(good(cover_letter=letter(f"I saved {claim} there.")))
    assert any(v.startswith("number or date not in base resume: 7") for v in violations)


def test_c_is_not_satisfied_by_cpp():
    base = BASE + " C++"
    assert check(good(skills=["C"]), base) == ["skill not in base resume: C"]
    out = _unlisted(resume_markdown="# Ada Lovelace\n- Built services in C")
    assert check(out, base) == ["term not in base resume: C"]


REAL_BASE = """Ada Lovelace
ada@example.com | Bengaluru
Senior Engineer, Analytical Engines Ltd, Jan 2020 - Mar 2024
- Built REST APIs in Python and FastAPI serving 1,000 requests per second.
- Cut p95 latency by 40% by tuning PostgreSQL queries.
- Led a team of 4 engineers and ran code reviews.
- Set up CI/CD with GitHub Actions and deployed to AWS (S3, EC2).
Engineer, Difference Labs, 2017 - 2019
- Wrote data pipelines and unit tests.
B.Tech in Computer Science, 2017
"""

REAL_RESUME = """# Ada Lovelace
ada@example.com | Bengaluru
## Professional Summary
Experienced Senior Engineer with a strong record of building reliable services in Python.
## Technical Skills
- Python, FastAPI, PostgreSQL, REST APIs, CI / CD, GitHub Actions, AWS
## Work Experience
### Senior Engineer, Analytical Engines, Ltd. (January 2020 \u2013 March 2024)
- Built and maintained REST APIs serving 1000 requests per second.
- Improved p95 latency by 40% through PostgreSQL query tuning.
- Led and mentored a team of 4 engineers. Owned code reviews.
- Automated releases with GitHub Actions; deployed to S3 & EC2.
### Engineer, Difference Labs (2017 - 2019)
- Designed, developed and tested data pipelines.
## Education
- B.Tech in Computer Science, 2017
"""

REAL_LETTER = """Dear Hiring Manager,

I am excited to apply for the Senior Python Developer position at Acme. Over the past several \
years at Analytical Engines, I have built APIs in Python and led a team of 4 engineers.

Most recently, I cut p95 latency by 40% by tuning PostgreSQL. Your team's focus on reliability \
matches my experience, and I would welcome the chance to contribute from Bengaluru.

Thank you for your time and consideration. I look forward to hearing from you.

Best regards,
Ada Lovelace"""


def test_ordinary_faithful_prose_is_not_rejected(tmp_path):
    out = Tailored(
        resume_markdown=REAL_RESUME,
        cover_letter=REAL_LETTER,
        employers=["Analytical Engines, Ltd.", "Difference Labs"],
        job_titles=["Senior Engineer", "Engineer"],
        skills=["Python", "FastAPI", "PostgreSQL", "REST APIs", "CI / CD", "AWS"],
    )
    llm = FakeLLM(lambda p, s: out)
    lead = _lead(1)
    lead.id = 1
    tailor_lead(lead, PROFILE, REAL_BASE, llm, str(tmp_path))
    assert [step for step, _ in llm.calls] == ["tailor"]


@pytest.mark.parametrize(
    "verb",
    "Spearheaded Championed Authored Conducted Defined Documented Reviewed Helped Trained "
    "Modernized Accelerated Leveraged Facilitated Oversaw Strengthened Applied".split(),
)
def test_common_bullet_verbs_are_not_claims(verb):
    assert check(good(resume_markdown=f"# Ada Lovelace\n- {verb} services")) == []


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
    assert "everything you used in both documents" in prompt
    assert "certification, degree or number that is not in the base resume" in prompt
    assert "name the company (Acme) and the role (Senior Python Developer)" in prompt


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


@pytest.mark.parametrize(
    "cover_letter,expected",
    [
        (
            "Dear team,\n\nI want the Senior Python Developer role at your firm.",
            ["cover letter does not mention the company: Acme"],
        ),
        (
            "Dear team,\n\nI want to work at Acme.",
            ["cover letter does not mention the role: Senior Python Developer"],
        ),
    ],
)
def test_cover_letter_for_another_job_is_rejected(tmp_path, cover_letter, expected):
    llm = FakeLLM(lambda p, s: good(cover_letter=cover_letter))
    lead = _lead(1)
    lead.id = 1
    with pytest.raises(TailorRejected) as info:
        tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert info.value.violations == expected


@pytest.mark.parametrize(
    "title",
    [
        "Senior Python Developer (Payments)",
        "Senior Python Developer, Platform Team",
        "Senior Python Developer - Remote (India)",
    ],
)
def test_long_posting_titles_only_need_the_role(tmp_path, title):
    lead = _lead(1, title=title)
    lead.id = 1
    tailor_lead(lead, PROFILE, BASE, FakeLLM(lambda p, s: good()), str(tmp_path))
    assert lead.resume_path is not None


@pytest.mark.parametrize(
    "bad,violation",
    [
        (
            {"resume_markdown": "# Ada Lovelace\n- Used Kubernetes", "skills": []},
            "term not in base resume: Kubernetes",
        ),
        (
            {"cover_letter": "Dear team,\n\nHello."},
            "cover letter does not mention the company: Acme",
        ),
    ],
)
def test_new_violations_trigger_the_retry(tmp_path, bad, violation):
    answers = iter([good(**bad), good()])
    llm = FakeLLM(lambda p, s: next(answers))
    lead = _lead(1)
    lead.id = 1
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert [step for step, _ in llm.calls] == ["tailor", "tailor_retry"]
    assert violation in llm.calls[1][1]


def test_failed_second_write_leaves_no_partial_kit(tmp_path, monkeypatch):
    real = tailor.write_docx

    def flaky(text, path):
        if path.name == "cover_letter.docx":
            raise OSError("disk full")
        real(text, path)

    monkeypatch.setattr(tailor, "write_docx", flaky)
    lead = _lead(1)
    lead.id = 1
    with pytest.raises(OSError):
        tailor_lead(lead, PROFILE, BASE, FakeLLM(lambda p, s: good()), str(tmp_path))
    assert list((tmp_path / "1").iterdir()) == []
    assert lead.resume_path is None and lead.cover_letter_path is None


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
    assert by_n["1"].status == "error"
    assert by_n["1"].reason == "fits | tailoring failed: RuntimeError('disk full')"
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
