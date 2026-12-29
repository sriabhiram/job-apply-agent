from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from google.genai import errors
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent import tailor
from jobagent.db.tables import Base, JobLeadRow
from jobagent.llm import LLMInvalidOutput, LLMModelNotFound, LLMUnavailable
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


# ------------------------------------------------------------ faithful prose is accepted

BASE_BACKEND = """Priya Nair
priya@example.com | +91 98450 12345 | Bengaluru
Software Engineer II, Flipkart, Jul 2018 - Feb 2021
- Built order services in Java and Spring Boot with MySQL and Redis.
- Reduced checkout latency by 35% and supported the on-call rotation.
- Packaged services with Docker and deployed them on AWS.
- Mentored 3 interns and used Git on Linux.
B.E. in Information Science, 2018
"""

RESUME_BACKEND = """# Priya Nair
Phone: +91 98450 12345
Email: priya@example.com
Location: Bengaluru
## SUMMARY
Dedicated Software Engineer with hands-on Production experience in Java services.
## Technical Proficiencies
### Frameworks
- Spring Boot
### Databases
- MySQL, Redis
### Cloud and Version Control
- AWS, Docker, Git
### Operating Systems
- Linux
## Experience
### Software Engineer II | Flipkart | Jul 2018 to Feb 2021
- Engineered order services in Java and Spring Boot.
- Boosted checkout speed, cutting latency by 35%.
- Containerized services with Docker.
- Enabled repeatable Deployment on AWS.
- Guided 3 interns.
- Ensured smooth Production Support.
## ADDITIONAL
- Open to Interview at short notice.
## Education
- B.E. in Information Science, 2018
"""

LETTER_BACKEND = """Dear Hiring Manager,

I am writing to apply for the Senior Backend Engineer position at Razorpay. My Development \
work at Flipkart centred on Java, Spring Boot and MySQL.

There I reduced checkout latency by 35%, mentored 3 interns and handled Production Support. \
Containerized services on AWS are familiar ground for me.

I would welcome an Interview. Thank you for your consideration.

Sincerely,
Priya Nair"""

BASE_DATA = """Rahul Verma
rahul@example.com
linkedin.com/in/rahulverma
Data Analyst, Meesho, Mar 2021 - Present
- Built sales dashboards in Tableau and SQL for 12 category managers.
- Automated weekly reports with Python and Airflow.
- Cleaned data in a Snowflake warehouse.
M.Sc in Statistics, University of Pune, 2020
"""

RESUME_DATA = """# Rahul Verma
Email: rahul@example.com
LinkedIn: linkedin.com/in/rahulverma
## Profile
Detail-oriented Data Analyst who enjoys turning Data into clear Reporting.
## Core Skills
- Languages: SQL, Python
- Visualization Tools: Tableau
- Data Platforms: Snowflake, Airflow
## Professional Experience
### Data Analyst, Meesho (Mar 2021 - Current)
- Designed sales Dashboards in Tableau for 12 category managers.
- Streamlined weekly Reporting with Python and Airflow.
- Maintained clean data in the Snowflake Warehouse.
- Partnered with Sales and Category teams on Analysis.
## Education
- M.Sc in Statistics, University of Pune, 2020
"""

LETTER_DATA = """Dear Hiring Team,

Your opening for a Product Analyst at Swiggy caught my attention. At Meesho I work as a Data \
Analyst, building Dashboards in Tableau and Reporting pipelines in Python.

My background in Statistics from the University of Pune helps me ask careful questions of data. \
I am keen to bring the same Analysis to Swiggy.

Looking forward to hearing from you.

Warm regards,
Rahul Verma"""

BASE_WEB = """Meera Iyer
meera@example.com | github.com/meera
Frontend Developer, Zoho, June 2019 - Present
- Built customer portals with React and TypeScript.
- Wrote component tests in Jest and reviewed pull requests.
- Improved page load time by 2 seconds.
- Worked with designers on accessibility.
Open source: maintainer of a date picker library.
B.Tech in Computer Science, Anna University, 2019
"""

RESUME_WEB = """# Meera Iyer
Email: meera@example.com
GitHub: github.com/meera
## Objective
Motivated Frontend Developer focused on Accessibility and Performance.
## Skills
- Libraries and Frameworks: React, Jest
- Programming Languages: TypeScript
## Work History
### Frontend Developer at Zoho, Jun 2019 to present
- Developed customer Portals with React and TypeScript.
- Strengthened Testing with Jest component tests.
- Accelerated page load by 2 seconds.
- Collaborated with Designers on Accessibility.
- Performed Code Reviews of pull requests.
## Open Source Projects
- Maintainer of a date picker Library.
## Education
- B.Tech in Computer Science, Anna University, 2019
"""

LETTER_WEB = """Hello Hiring Team,

The Frontend Engineer role at Freshworks interests me because it centres on React. I have spent \
my time at Zoho building customer portals in React and TypeScript.

Accessibility matters to me, and I enjoy Code Reviews. My Open Source work on a date picker \
taught me to write clear documentation.

Thanks and Best regards,
Meera Iyer"""

PAIRS = {
    "backend": (
        BASE_BACKEND,
        RESUME_BACKEND,
        LETTER_BACKEND,
        "Priya Nair",
        "Razorpay Senior Backend Engineer Bengaluru",
    ),
    "data": (
        BASE_DATA,
        RESUME_DATA,
        LETTER_DATA,
        "Rahul Verma",
        "Swiggy Product Analyst Bengaluru",
    ),
    "web": (BASE_WEB, RESUME_WEB, LETTER_WEB, "Meera Iyer", "Freshworks Frontend Engineer Chennai"),
}


def bare(resume="", cover="Dear team,") -> Tailored:
    return Tailored(
        resume_markdown=resume, cover_letter=cover, employers=[], job_titles=[], skills=[]
    )


@pytest.mark.parametrize("pair", PAIRS)
def test_realistic_faithful_pairs_pass(pair):
    base, resume, cover, name, allowed = PAIRS[pair]
    assert find_violations(bare(resume, cover), base, allowed, name) == []


@pytest.mark.parametrize("pair", PAIRS)
@pytest.mark.parametrize(
    "line,flagged",
    [
        ("- Engineered services at Google.", ["Google"]),
        ("- Containerized services with Kubernetes.", ["Kubernetes"]),
        ("- Certified Kubernetes Administrator", ["Certified", "Kubernetes", "Administrator"]),
        ("- Certified in Java", ["Certified"]),
        ("## Certifications\n- AWS Solutions Architect", ["Solutions", "Architect"]),
    ],
)
def test_fabrications_stay_flagged_among_faithful_prose(pair, line, flagged):
    base, resume, cover, name, allowed = PAIRS[pair]
    violations = find_violations(bare(f"{resume}\n{line}", cover), base, allowed, name)
    for term in flagged:
        if term.lower() not in base.lower():
            assert f"term not in base resume: {term}" in violations


@pytest.mark.parametrize(
    "written,base",
    [("REST APIs", "REST API"), ("REST API", "REST APIs"), ("Dashboard", "Dashboards")],
)
def test_singular_and_plural_match(written, base):
    assert find_violations(bare(f"- Built {written}"), f"Built {base}") == []


@pytest.mark.parametrize("word", ["Splunk", "Red", "Zed"])
def test_only_long_titlecase_ed_words_are_skipped_at_line_start(word):
    assert find_violations(bare(f"- {word} services"), BASE) == [f"term not in base resume: {word}"]


def test_ed_words_are_still_checked_inside_a_line():
    assert find_violations(bare("- Used Speed"), BASE) == ["term not in base resume: Speed"]


# ------------------------------------------------------------ date range forms


@pytest.mark.parametrize(
    "written",
    [
        "Jul 2018 to Present",
        "Jul 2018 - now",
        "Jul 2018 -- Present",
        "Jul 2018 until ongoing",
        "Jul 2018 \u2013 till date",
    ],
)
def test_open_ended_forms_of_a_finished_job_are_flagged(written):
    violations = find_violations(bare(f"Engineer, {written}"), BASE_BACKEND)
    assert f"date range not in base resume: {written}" in violations


@pytest.mark.parametrize(
    "written",
    ["Mar 2021 - Current", "Mar 2021 to present", "March 2021 -- now", "Mar 2021 - till date"],
)
def test_current_job_can_be_written_in_any_form(written):
    assert find_violations(bare(f"Data Analyst, {written}"), BASE_DATA) == []


# ------------------------------------------------------------ the target job is not experience

TARGET = dict(company="Razorpay", title="Senior Backend Engineer")


def test_target_title_in_the_resume_is_flagged_but_fine_in_the_cover_letter(tmp_path):
    good_kit = bare(RESUME_BACKEND, LETTER_BACKEND)
    claimed = bare(RESUME_BACKEND + "### Senior Backend Engineer | Flipkart\n", LETTER_BACKEND)
    answers = iter([claimed, good_kit])
    llm = FakeLLM(lambda p, s: next(answers))
    lead = _lead(1, **TARGET)
    lead.id = 1
    tailor_lead(lead, {"name": "Priya Nair"}, BASE_BACKEND, llm, str(tmp_path))
    retry = llm.calls[1][1]
    assert "- term not in base resume: Senior" in retry
    assert "- term not in base resume: Backend" in retry
    assert "ONLY in the cover letter, never as experience in the resume" in llm.calls[0][1]


def test_target_company_and_numbers_are_not_allowed_in_the_resume():
    out = bare("- Engineer at Razorpay, Level 7")
    assert find_violations(out, BASE_BACKEND, "Razorpay Engineer Level 7") == [
        "number or date not in base resume: 7",
        "term not in base resume: Razorpay",
        "term not in base resume: Level",
    ]


# ------------------------------------------------------------ company and role matching


@pytest.mark.parametrize(
    "company,title",
    [
        ("Acme Private Limited", "Senior Python Developer"),
        ("Acme Pvt. Ltd.", "Senior Python Developer"),
        ("Acme, Inc.", "Sr. Python Developer"),
        ("Acme LLC", "Sr Python Developer [Remote]"),
        ("Acme GmbH", "Senior Python Developer | Payments Team"),
        ("Acme Corporation", "Senior Python Developer - Platform (India) [R-12]"),
    ],
)
def test_legal_suffixes_and_title_noise_are_ignored(tmp_path, company, title):
    lead = _lead(1, company=company, title=title)
    lead.id = 1
    llm = FakeLLM(lambda p, s: good())
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert [step for step, _ in llm.calls] == ["tailor"]


def test_sr_in_the_letter_matches_senior_in_the_title(tmp_path):
    cover = "Dear team,\n\nI am applying for the Sr. Python Developer role at Acme."
    lead = _lead(1)
    lead.id = 1
    llm = FakeLLM(lambda p, s: good(cover_letter=cover))
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert lead.resume_path is not None


def test_non_legal_company_words_are_still_required(tmp_path):
    lead = _lead(1, company="Acme Technologies")
    lead.id = 1
    with pytest.raises(TailorRejected) as info:
        tailor_lead(lead, PROFILE, BASE, FakeLLM(lambda p, s: good()), str(tmp_path))
    assert info.value.violations == ["cover letter does not mention the company: Acme Technologies"]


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


def test_kit_folder_is_named_after_company_and_role_and_links_to_the_posting(tmp_path):
    import plistlib

    lead = _lead(
        1, company="Acme Technologies Pvt. Ltd.", title="Sr. Python Dev. (Payments) - Remote"
    )
    lead.id = 249
    tailor_lead(
        lead,
        PROFILE,
        BASE,
        FakeLLM(
            lambda p, s: good(cover_letter=letter("")).model_copy(
                update={
                    "cover_letter": "Dear team,\n\nI want the Sr. Python Dev. role at Acme Technologies."
                }
            )
        ),
        str(tmp_path),
    )
    folder = Path(lead.resume_path).parent
    assert folder.name == "Acme-Technologies-Pvt-Ltd_Sr-Python-Dev_249"
    assert (folder / "apply_link.url").read_text() == f"[InternetShortcut]\nURL={lead.url}\n"
    assert plistlib.loads((folder / "apply_link.webloc").read_bytes()) == {"URL": lead.url}


def test_kit_folder_name_survives_missing_company_and_odd_characters():
    from jobagent.tailor import kit_folder_name

    lead = _lead(1, company=None, title="Ingénieur Logiciel / C++")
    lead.id = 7
    assert kit_folder_name(lead) == "Ingenieur-Logiciel-C_7"
    lead = _lead(1, company="***", title=None)
    lead.id = 8
    assert kit_folder_name(lead) == "8"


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
    assert list(tmp_path.iterdir()) == []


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
    assert [list(folder.iterdir()) for folder in tmp_path.iterdir()] == [[]]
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


def test_gemini_api_error_stops_tailoring_and_leaves_jobs_matched(session, make_settings):
    _matched(session, 1, 90)
    _matched(session, 2, 80)

    def bad_key(prompt, schema):
        raise errors.ClientError(401, {"error": {}})

    with pytest.raises(errors.ClientError):
        tailor_matched(session, PROFILE, BASE, FakeLLM(bad_key), make_settings())
    assert {r.status for r in session.query(JobLeadRow)} == {"matched"}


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


def test_invalid_output_marks_only_that_job(session, make_settings):
    _matched(session, 1, 90)
    _matched(session, 2, 80)
    outputs = iter([LLMInvalidOutput("no valid output"), good()])

    def handler(prompt, schema):
        item = next(outputs)
        if isinstance(item, Exception):
            raise item
        return item

    assert tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings()) == 1
    by_n = {r.external_job_id: r for r in session.query(JobLeadRow)}
    assert by_n["1"].status == "error"
    assert by_n["1"].reason == "fits | tailoring failed: no valid output"
    assert by_n["2"].status == "kit_ready"


def test_missing_model_stops_tailoring_and_leaves_jobs_matched(session, make_settings):
    _matched(session, 1, 90)
    _matched(session, 2, 80)

    def missing(prompt, schema):
        raise LLMModelNotFound("no such model")

    with pytest.raises(LLMModelNotFound):
        tailor_matched(session, PROFILE, BASE, FakeLLM(missing), make_settings())
    assert {r.status for r in session.query(JobLeadRow)} == {"matched"}


def test_no_transaction_is_open_during_the_llm_call(session, make_settings):
    for n in (1, 2):
        _matched(session, n, 90 - n)
    seen = []

    def handler(prompt, schema):
        seen.append(session.in_transaction())
        return good()

    tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings())
    assert seen == [False, False]


# ------------------------------------------------------- .docx base resume kept as is


@pytest.fixture
def docx_base(tmp_path):
    """A styled base resume: bold name, headings, a bold skills label and bullets."""
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    doc.add_paragraph().add_run("Ada Lovelace").bold = True
    doc.add_heading("SKILLS", level=1)
    skills = doc.add_paragraph()
    skills.add_run("Languages: ").bold = True
    skills.add_run("Python, SQL").font.size = Pt(9)
    doc.add_heading("EXPERIENCE", level=1)
    doc.add_heading("Analytical Engines Ltd", level=2)
    doc.add_paragraph(
        "Built Python and PostgreSQL services. Cut latency by 40%.", style="List Bullet"
    )
    doc.add_paragraph("Led the 2019 - 2024 platform rewrite.", style="List Bullet")
    doc.add_heading("KEY PROJECTS", level=1)
    doc.add_paragraph("Query planner for PostgreSQL.", style="List Bullet")
    doc.add_heading("EDUCATION", level=1)
    doc.add_paragraph("B.Tech, Cambridge")
    path = tmp_path / "base.docx"
    doc.save(str(path))
    return path


def _edits(*pairs, **kw):
    from jobagent.tailor import ParagraphEdit, TailoredEdits

    base = dict(
        edits=[ParagraphEdit(index=i, text=t) for i, t in pairs],
        cover_letter="Dear team,\n\nI cut latency by 40%. I am applying for the "
        "Senior Python Developer role at Acme.",
        employers=["Analytical Engines Ltd"],
        job_titles=[],
        skills=["Python", "PostgreSQL"],
    )
    return TailoredEdits(**{**base, **kw})


def test_docx_resume_keeps_layout_and_every_section(tmp_path, docx_base):
    from docx import Document

    profile = {**PROFILE, "resume_file": str(docx_base)}
    llm = FakeLLM(
        lambda p, s: _edits((2, "Python, PostgreSQL, SQL"), (5, "Cut latency by 40% with Python."))
    )
    lead = _lead(1)
    lead.id = 1
    tailor_lead(lead, profile, read_resume(str(docx_base)), llm, str(tmp_path / "out"))

    assert llm.calls[0][0] == "tailor"
    assert "[2] Languages: ‖ Python, SQL" in llm.calls[0][1]
    assert (
        "(fixed) Ada Lovelace" in llm.calls[0][1] and "(fixed) B.Tech, Cambridge" in llm.calls[0][1]
    )
    before, after = Document(str(docx_base)), Document(lead.resume_path)
    assert [(p.style.name, [r.bold for r in p.runs]) for p in after.paragraphs] == [
        (p.style.name, [r.bold for r in p.runs]) for p in before.paragraphs
    ]
    texts = [p.text for p in after.paragraphs]
    assert texts[2] == "Languages: Python, PostgreSQL, SQL"
    assert texts[5] == "Cut latency by 40% with Python."
    assert [t for i, t in enumerate(texts) if i not in (2, 5)] == [
        t for i, p in enumerate(before.paragraphs) if i not in (2, 5) for t in [p.text]
    ]
    assert after.paragraphs[2].runs[1].font.size == before.paragraphs[2].runs[1].font.size


def test_docx_edits_with_new_claims_are_rejected(tmp_path, docx_base):
    profile = {**PROFILE, "resume_file": str(docx_base)}
    llm = FakeLLM(lambda p, s: _edits((2, "Python, Kubernetes")))
    lead = _lead(1)
    lead.id = 1
    with pytest.raises(TailorRejected) as info:
        tailor_lead(lead, profile, read_resume(str(docx_base)), llm, str(tmp_path / "out"))
    assert info.value.violations == ["term not in base resume: Kubernetes"]
    assert lead.resume_path is None


@pytest.mark.parametrize(
    "edit,problem",
    [
        ((1, "Hacked"), "paragraph 1 cannot be edited"),  # heading
        ((0, "Hacked"), "paragraph 0 cannot be edited"),  # contact block
        ((9, "Hacked"), "paragraph 9 cannot be edited"),  # education
        ((5, "  "), "paragraph 5 was emptied; keep every paragraph"),
    ],
)
def test_docx_edits_outside_the_body_are_sent_back(tmp_path, docx_base, edit, problem):
    profile = {**PROFILE, "resume_file": str(docx_base)}
    answers = iter([_edits(edit), _edits()])
    llm = FakeLLM(lambda p, s: next(answers))
    lead = _lead(1)
    lead.id = 1
    tailor_lead(lead, profile, read_resume(str(docx_base)), llm, str(tmp_path / "out"))
    assert problem in llm.calls[1][1]


def test_a_daily_kit_cap_of_zero_builds_no_kits(session, make_settings, capsys):
    _matched(session, 1, 90)
    llm = FakeLLM(lambda p, s: good())
    assert tailor_matched(session, PROFILE, BASE, llm, make_settings(daily_kit_cap=0)) == 0
    assert llm.calls == []
    assert session.query(JobLeadRow).one().status == "matched"
    assert "Tailor button" in capsys.readouterr().out


# ------------------------------------------------------- claims shared with the dashboard


def _elsewhere(session, external_id, **values):
    """A change made by another process (the dashboard) on its own connection."""
    with Session(session.get_bind()) as other:
        other.execute(
            update(JobLeadRow).where(JobLeadRow.external_job_id == external_id).values(**values)
        )
        other.commit()


def _rows(session):
    session.expire_all()
    return {r.external_job_id: r for r in session.query(JobLeadRow)}


@pytest.mark.parametrize("status", ["dismissed", "tailoring"])
def test_tailor_matched_skips_a_job_changed_since_selection(session, make_settings, capsys, status):
    for n, score in [(1, 90), (2, 80), (3, 70)]:
        _matched(session, n, score)

    def handler(prompt, schema):
        if len(llm.calls) == 1:
            # Stamped now: a time taken at collection can be stale by the time the test runs.
            _elsewhere(session, "2", status=status, tailor_started_at=datetime.now(UTC))
        return good()

    llm = FakeLLM(handler)
    settings = make_settings(daily_kit_cap=2)
    assert tailor_matched(session, PROFILE, BASE, llm, settings) == 2
    rows = _rows(session)
    # The skipped job does not use up the cap, so the third one is built.
    assert [rows[n].status for n in "123"] == ["kit_ready", status, "kit_ready"]
    assert rows["2"].resume_path is None and rows["2"].reason == "fits"
    assert len(llm.calls) == 2
    assert "skipped" in capsys.readouterr().out


@pytest.mark.parametrize("outcome", ["built", "rejected", "unavailable"])
def test_tailor_matched_does_not_overwrite_a_claim_taken_over(
    session, make_settings, capsys, outcome
):
    _matched(session, 1, 90)
    newer = datetime.now(UTC) + timedelta(minutes=11)

    def handler(prompt, schema):
        _elsewhere(session, "1", tailor_started_at=newer, reason="newer claim")
        if outcome == "unavailable":
            raise LLMUnavailable("busy")
        return good(skills=["Kubernetes"]) if outcome == "rejected" else good()

    assert tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings()) == 0
    lead = _rows(session)["1"]
    assert lead.status == "tailoring" and lead.reason == "newer claim"
    assert lead.tailor_started_at == newer.replace(tzinfo=None)
    assert lead.resume_path is None and lead.cover_letter_path is None


def test_tailor_matched_holds_a_claim_while_building_and_clears_it(session, make_settings):
    _matched(session, 1, 90)
    during = []

    def handler(prompt, schema):
        with Session(session.get_bind()) as other:
            lead = other.query(JobLeadRow).one()
            during.append((lead.status, lead.tailor_started_at is not None))
        return good()

    tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings())
    lead = _rows(session)["1"]
    assert during == [("tailoring", True)]
    assert lead.status == "kit_ready" and lead.tailor_started_at is None


def test_an_interrupted_daily_build_releases_its_claim(session, make_settings):
    _matched(session, 1, 90)

    def interrupted(prompt, schema):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        tailor_matched(session, PROFILE, BASE, FakeLLM(interrupted), make_settings())
    lead = _rows(session)["1"]
    assert lead.status == "matched" and lead.tailor_started_at is None


@pytest.mark.parametrize("started", [timedelta(minutes=11), None])
def test_tailor_matched_rebuilds_an_abandoned_tailoring_job(session, make_settings, started):
    lead = _matched(session, 1, 90)
    lead.status = "tailoring"
    lead.tailor_started_at = None if started is None else datetime.now(UTC) - started
    session.commit()

    llm = FakeLLM(lambda p, s: good())
    assert tailor_matched(session, PROFILE, BASE, llm, make_settings()) == 1
    lead = _rows(session)["1"]
    assert lead.status == "kit_ready" and lead.tailor_started_at is None


def test_tailor_matched_leaves_a_fresh_claim_alone(session, make_settings):
    lead = _matched(session, 1, 90)
    lead.status = "tailoring"
    lead.tailor_started_at = datetime.now(UTC) - timedelta(minutes=2)
    session.commit()

    llm = FakeLLM(lambda p, s: good())
    assert tailor_matched(session, PROFILE, BASE, llm, make_settings()) == 0
    assert llm.calls == [] and _rows(session)["1"].status == "tailoring"
