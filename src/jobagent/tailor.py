"""Tailor the base resume and write a cover letter for one job, without inventing anything."""

import re
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import JD_CHARS
from jobagent.llm import LLMClient, LLMUnavailable
from jobagent.profile import write_docx
from jobagent.settings import Settings
from jobagent.status import ERROR, KIT_READY, MATCHED, TAILOR_FAILED
from jobagent.textutil import drop_thousands, mentions, normalize

# Digits that continue a name (S3, EC2, k8s, v2.1) are not numbers.
_NUMBER = re.compile(r"(?<![A-Za-z0-9])(?<![0-9]\.)\d+(?:\.\d+)*")
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b"
)
_YEAR = rf"(?:{_MONTH}\.?,?\s+)?(?:19|20)\d\d\b"
_DATE_RANGE = re.compile(
    rf"\b{_YEAR}\s*[-\u2013\u2014]\s*(?:{_YEAR}|present\b|current\b)", re.IGNORECASE
)
_TOKEN = re.compile(r"(?:[^\W_]|[+#])+(?:[.'\u2019](?:[^\W_]|[+#])+)*")
_CONTRACTION = re.compile(r"['\u2019](?:s|m|ve|d|ll|re|t)$")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n\s*\n")

# Capitalised words that ordinary resume and cover letter prose may use without them being
# claims. Never add technologies, employers, degrees or seniority words here.
_COMMON_WORDS = frozenset(
    """
    a about across additionally after all also am an and any are as at be because been before
    being between both but by can could currently did do does during each finally for from
    furthermore had has have he her here his how however i if in into is it its may me more
    moreover most my no not of on or other our out over per previously recently she should
    since so some such than that the their then there these they this those through to under
    until up via was we were what when where which while who why will with within without
    would you your

    dear hello hi hiring recruiting team sincerely regards thank thanks best kind warm warmly
    yours faithfully cordially respectfully looking forward

    summary profile objective overview experience experienced work professional employment
    history skills technical core competencies education projects certifications achievements
    awards languages interests contact key highlights selected information career tools
    technologies present current

    analysed analyzed architected automated built collaborated contributed coordinated created
    cut debugged delivered deployed designed detail developed drove driven enhanced
    established focused hands implemented improved increased integrated introduced launched
    led maintained managed mentored migrated motivated optimised optimized owned partnered
    passionate proficient proven reduced refactored resolved responsible results scaled
    seeking shipped skilled streamlined strong supported tested used using worked wrote
    accelerated applied assisted authored championed conducted defined documented facilitated
    having helped initiated leveraged modernised modernized oversaw presented prioritised
    prioritized reviewed spearheaded strengthened trained

    january jan february feb march mar april apr june jun july jul august aug september sep
    sept october oct november nov december dec
    """.split()
)


class Tailored(BaseModel):
    resume_markdown: str = Field(description="Tailored resume. '# Name', '## Section', '- bullet'")
    cover_letter: str = Field(description="Plain-text cover letter, three short paragraphs")
    employers: list[str] = Field(description="Every employer named in the tailored resume")
    job_titles: list[str] = Field(description="Every job title named in the tailored resume")
    skills: list[str] = Field(description="Every skill or technology named in the tailored resume")


class TailorRejected(Exception):
    """The tailored text contains claims that are not in the base resume."""

    def __init__(self, violations: list[str]):
        super().__init__("; ".join(violations))
        self.violations = violations


def _numbers(text: str) -> set[str]:
    return set(_NUMBER.findall(drop_thousands(text)))


def _canonical(text: str) -> str:
    """Normalized text with month names cut to three letters."""
    return re.sub(rf"\b{_MONTH}", lambda month: month[0][:3], normalize(text))


def _unknown_terms(out: Tailored, known: str) -> list[str]:
    """Capitalised or tech-like words in either document that `known` does not contain."""
    resume = re.sub(r"(?m)^\s*#+(?=\s)", "", out.resume_markdown)
    tokens = _TOKEN.findall(resume)
    for sentence in _SENTENCE_END.split(out.cover_letter):
        tokens += _TOKEN.findall(sentence)[1:]  # the first word is capitalised anyway
    unknown = []
    for token in tokens:
        token = _CONTRACTION.sub("", token)
        has_letter = any(c.isalpha() for c in token)
        tech_like = any(c.isupper() or c.isdigit() or c in "+#" for c in token)
        if has_letter and tech_like and token.lower() not in _COMMON_WORDS:
            if not mentions(known, token):
                unknown.append(token)
    return unknown


def find_violations(
    out: Tailored, base_resume: str, allowed_text: str = "", candidate_name: str = ""
) -> list[str]:
    """List every claim in `out` that the base resume lacks.

    Checks the self-reported lists, then the two documents themselves: numbers, date ranges and
    capitalised or tech-like words. `allowed_text` (the job's company, title and location) and
    the candidate's name may be used in the documents without being in the resume.
    """
    violations = []
    for kind, items in (
        ("employer", out.employers),
        ("job title", out.job_titles),
        ("skill", out.skills),
    ):
        for item in items:
            if item.strip() and not mentions(base_resume, item):
                violations.append(f"{kind} not in base resume: {item}")
    text = out.resume_markdown + "\n\n" + out.cover_letter
    unknown = _numbers(text) - _numbers(f"{base_resume}\n{allowed_text}")
    violations += [f"number or date not in base resume: {n}" for n in sorted(unknown)]
    base_dates = _canonical(base_resume)
    violations += [
        f"date range not in base resume: {match[0]}"
        for match in _DATE_RANGE.finditer(text)
        if not mentions(base_dates, _canonical(match[0]))
    ]
    # "Hiring Manager" is a salutation; "Manager" alone would be a claim.
    documents = out.model_copy(
        update={"cover_letter": re.sub(r"(?i)\bhiring manager\b", "", out.cover_letter)}
    )
    known = f"{base_resume}\n{allowed_text}\n{candidate_name}"
    violations += [f"term not in base resume: {t}" for t in _unknown_terms(documents, known)]
    return list(dict.fromkeys(violations))


def _role(title: str) -> str:
    """The role in a long posting title: no trailing "(...)", ", team" or " - place"."""
    parenthetical = r"\s*\([^()]*\)\s*$"
    head = re.split(r",|\s[-\u2013\u2014]\s", re.sub(parenthetical, "", title))[0]
    return re.sub(parenthetical, "", head).strip()


def _missing_mentions(cover_letter: str, lead: JobLeadRow) -> list[str]:
    wanted = (("company", lead.company or ""), ("role", _role(lead.title or "")))
    return [
        f"cover letter does not mention the {kind}: {value}"
        for kind, value in wanted
        if normalize(value) and not mentions(cover_letter, value)
    ]


def build_prompt(lead: JobLeadRow, profile: dict, resume: str) -> str:
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        "pages. Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}). The cover letter must name the company "
        f"({lead.company}) and the role ({_role(lead.title or '')}).\n"
        "Do not mention any skill, technology, employer, certification, degree or number that is "
        "not in the base resume (the company and role you are applying to are the exception).\n"
        "The lists employers, job_titles and skills must include everything you used in both "
        "documents, not counting the company and role you are applying to.\n\n"
        f"BASE RESUME:\n{resume}\n\n"
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}"
    )


def tailor_lead(lead: JobLeadRow, profile: dict, resume: str, llm: LLMClient, out_dir: str) -> None:
    """Write a verified resume and cover letter for one lead and record their paths.

    Raises TailorRejected if a second attempt still contains claims missing from the resume.
    """
    prompt = build_prompt(lead, profile, resume)
    allowed = f"{lead.company or ''}\n{lead.title or ''}\n{lead.location or ''}"

    def check(out: Tailored) -> list[str]:
        found = find_violations(out, resume, allowed, profile.get("name") or "")
        return found + _missing_mentions(out.cover_letter, lead)

    out = llm.ask(prompt, Tailored, step="tailor")
    violations = check(out)
    if violations:
        retry = (
            f"{prompt}\n\nYOUR PREVIOUS ANSWER WAS REJECTED for these problems:\n- "
            + "\n- ".join(violations)
            + "\nRewrite it, fixing every problem and using only facts from the base resume."
        )
        out = llm.ask(retry, Tailored, step="tailor_retry")
        violations = check(out)
        if violations:
            raise TailorRejected(violations)
    folder = Path(out_dir) / str(lead.id)
    resume_path, letter_path = folder / "resume.docx", folder / "cover_letter.docx"
    try:
        write_docx(out.resume_markdown, resume_path)
        write_docx(out.cover_letter, letter_path)
    except BaseException:  # never leave half a kit on disk
        resume_path.unlink(missing_ok=True)
        letter_path.unlink(missing_ok=True)
        raise
    lead.resume_path = str(resume_path)
    lead.cover_letter_path = str(letter_path)


def tailor_matched(
    session: Session, profile: dict, resume: str, llm: LLMClient, settings: Settings
) -> int:
    """Build kits for matched jobs, best score first, up to the daily cap. Returns kits built."""
    leads = session.scalars(
        select(JobLeadRow)
        .where(JobLeadRow.status == MATCHED)
        .order_by(JobLeadRow.score.desc(), JobLeadRow.id)
        .limit(settings.daily_kit_cap)
    ).all()
    print(f"Step 3/3 tailor: {len(leads)} matched jobs (cap {settings.daily_kit_cap})", flush=True)
    built = 0
    for lead in leads:
        session.commit()  # no open transaction during the LLM call
        try:
            tailor_lead(lead, profile, resume, llm, settings.output_dir)
        except LLMUnavailable as exc:
            print(f"  Gemini unavailable ({exc}): stopping. Rerun later to continue.", flush=True)
            break
        except TailorRejected as exc:
            lead.status = TAILOR_FAILED
            lead.reason = f"{lead.reason or ''} | tailoring rejected: {exc}".strip(" |")
            session.commit()
            print(f"  tailor_failed {lead.title} at {lead.company}: {exc}", flush=True)
            continue
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the run
            session.rollback()
            lead.status = ERROR
            lead.reason = f"{lead.reason or ''} | tailoring failed: {exc!r}".strip(" |")
            session.commit()
            print(f"  error {lead.title} at {lead.company}: {exc!r}", flush=True)
            continue
        lead.status = KIT_READY
        session.commit()
        built += 1
        print(f"  kit_ready {lead.title} at {lead.company}", flush=True)
    return built
