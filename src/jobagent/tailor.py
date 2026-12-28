"""Tailor the base resume and write a cover letter for one job, without inventing anything."""

import plistlib
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

from google.genai import errors
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from jobagent.claims import REJECTED_NOTE, abandoned, claim, release
from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import JD_CHARS
from jobagent.llm import LLMClient, LLMInvalidOutput, LLMModelNotFound, LLMUnavailable
from jobagent.profile import ResumeTemplate, docx_text, write_docx
from jobagent.settings import Settings
from jobagent.status import ERROR, KIT_READY, MATCHED, TAILOR_FAILED
from jobagent.textutil import drop_thousands, mentions, normalize
from jobagent.wordlists import (
    ACTION_WORDS,
    CREDENTIAL_WORDS,
    FUNCTION_WORDS,
    LEGAL_SUFFIXES,
    MONTHS,
    OPEN_ENDED,
    SALUTATION_WORDS,
    STRUCTURAL_WORDS,
)

# Digits that continue a name (S3, EC2, k8s, v2.1) are not numbers.
_NUMBER = re.compile(r"(?<![A-Za-z0-9])(?<![0-9]\.)\d+(?:\.\d+)*")
_MONTH = rf"(?:{'|'.join(sorted(MONTHS, key=len, reverse=True))})\b"
_YEAR = rf"(?:{_MONTH}\.?,?\s+)?(?:19|20)\d\d\b"
_OPEN_END = "|".join(end.replace(" ", r"\s+") for end in OPEN_ENDED)
_DATE_RANGE = re.compile(
    rf"\b(?P<start>{_YEAR})\s*(?:--?|[\u2013\u2014]|\bto\b|\buntil\b)\s*"
    rf"(?P<end>{_YEAR}|(?:{_OPEN_END})\b)",
    re.IGNORECASE,
)
_TOKEN = re.compile(r"(?:[^\W_]|[+#])+(?:[.'\u2019](?:[^\W_]|[+#])+)*")
_CONTRACTION = re.compile(r"['\u2019](?:s|m|ve|d|ll|re|t)$")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n\s*\n")
# The first word of a line, after any heading, bullet, number or bold markers.
_LINE_START = re.compile(r"(?m)^[ \t>*+#_\u2022\u2013-]*(?:\d+[.)][ \t]+)?[*_]*")
_COMMON_WORDS = FUNCTION_WORDS | SALUTATION_WORDS | STRUCTURAL_WORDS | ACTION_WORDS | MONTHS


class Tailored(BaseModel):
    resume_markdown: str = Field(description="Tailored resume. '# Name', '## Section', '- bullet'")
    cover_letter: str = Field(description="Plain-text cover letter, three short paragraphs")
    employers: list[str] = Field(description="Every employer named in the tailored resume")
    job_titles: list[str] = Field(description="Every job title named in the tailored resume")
    skills: list[str] = Field(description="Every skill or technology named in the tailored resume")


class ParagraphEdit(BaseModel):
    index: int = Field(description="Number of the paragraph, from the [number] in the resume")
    text: str = Field(description="New wording of that paragraph's text, plain text, no bullet")


class TailoredEdits(BaseModel):
    """What the model returns when the base resume is a .docx whose layout must be kept."""

    edits: list[ParagraphEdit] = Field(description="Paragraphs reworded for this job")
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


def _date_ranges(text: str) -> list[tuple[str, str]]:
    """Each date range in `text` as (as written, canonical form)."""

    def canonical(part: str) -> str:
        part = normalize(part)
        if part in OPEN_ENDED:
            return "present"
        return re.sub(rf"\b{_MONTH}", lambda month: month[0][:3], part)

    return [
        (match[0], f"{canonical(match['start'])} - {canonical(match['end'])}")
        for match in _DATE_RANGE.finditer(text)
    ]


def _variants(word: str) -> list[str]:
    """The word with its singular or plural."""
    stem = word[:-1] if word[-1:] in ("s", "S") else word
    return [word, stem, f"{word}s"] if len(stem) >= 3 else [word]


def _is_ed_verb(word: str) -> bool:
    return (
        len(word) >= 5
        and word.isalpha()
        and word.istitle()
        and word.endswith("ed")
        and word.lower() not in CREDENTIAL_WORDS
    )


def _resume_tokens(resume: str) -> list[str]:
    """Every word of the resume, except "-ed" verbs that open a line or bullet."""
    starts = {match.end() for match in _LINE_START.finditer(resume)}
    return [
        match[0]
        for match in _TOKEN.finditer(resume)
        if not (match.start() in starts and _is_ed_verb(match[0]))
    ]


def _letter_tokens(cover_letter: str) -> list[str]:
    """Every word of the letter, except the first of each sentence (capitalised anyway)."""
    # "Hiring Manager" is a salutation; "Manager" alone would be a claim.
    letter = re.sub(r"(?i)\bhiring manager\b", "", cover_letter)
    return [token for part in _SENTENCE_END.split(letter) for token in _TOKEN.findall(part)[1:]]


def _unknown_terms(tokens: list[str], known: str) -> list[str]:
    """The capitalised or tech-like words among `tokens` that `known` does not contain."""
    unknown = []
    for token in tokens:
        token = _CONTRACTION.sub("", token)
        has_letter = any(c.isalpha() for c in token)
        tech_like = any(c.isupper() or c.isdigit() or c in "+#" for c in token)
        if has_letter and tech_like:
            forms = _variants(token)
            if not any(f.lower() in _COMMON_WORDS or mentions(known, f) for f in forms):
                unknown.append(token)
    return unknown


def find_violations(
    out: Tailored, base_resume: str, allowed_text: str = "", candidate_name: str = ""
) -> list[str]:
    """List every claim in `out` that the base resume lacks.

    Checks the self-reported lists, then the two documents themselves: numbers, date ranges and
    capitalised or tech-like words. `allowed_text` (the job's company, title and location) may
    be used in the cover letter only, so the target job cannot appear in the resume as
    experience. The candidate's name may be used in both.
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
    unknown = _numbers(out.resume_markdown) - _numbers(base_resume)
    unknown |= _numbers(out.cover_letter) - _numbers(f"{base_resume}\n{allowed_text}")
    violations += [f"number or date not in base resume: {n}" for n in sorted(unknown)]
    base_ranges = {canonical for _, canonical in _date_ranges(base_resume)}
    violations += [
        f"date range not in base resume: {written}"
        for written, canonical in _date_ranges(f"{out.resume_markdown}\n\n{out.cover_letter}")
        if canonical not in base_ranges
    ]
    known = f"{base_resume}\n{candidate_name}"
    terms = _unknown_terms(_resume_tokens(out.resume_markdown), known)
    terms += _unknown_terms(_letter_tokens(out.cover_letter), f"{known}\n{allowed_text}")
    violations += [f"term not in base resume: {t}" for t in terms]
    return list(dict.fromkeys(violations))


def _role(title: str) -> str:
    """The role in a long posting title, without "(...)", "[...]", "| team" or " - place"."""
    brackets = r"(?:\s*(?:\([^()]*\)|\[[^\[\]]*\]))+\s*$"
    head = re.split(r",|\||\s[-\u2013\u2014]\s", re.sub(brackets, "", title))[0]
    return re.sub(brackets, "", head).strip()


def _slug(text: str, limit: int) -> str:
    """Letters and digits of `text`, joined by hyphens, for use in a folder name."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    words = re.findall(r"[A-Za-z0-9]+", ascii_text)
    return "-".join(words)[:limit].strip("-")


def kit_folder_name(lead: JobLeadRow) -> str:
    """ "Acme_Senior-Python-Developer_249": company and role to browse by, then the job's id."""
    parts = [_slug(lead.company or "", 40), _slug(_role(lead.title or ""), 60), str(lead.id)]
    return "_".join(part for part in parts if part)


def _write_apply_links(url: str, folder: Path) -> None:
    """Shortcuts to the posting that open in a browser: .url (Windows, Linux) and .webloc (Mac)."""
    (folder / "apply_link.url").write_text(f"[InternetShortcut]\nURL={url}\n")
    (folder / "apply_link.webloc").write_bytes(plistlib.dumps({"URL": url}))


def _without_legal_suffix(company: str) -> str:
    words = normalize(company).split()
    while len(words) > 1 and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


def _spell_senior(text: str) -> str:
    return re.sub(r"\bsr\b", "senior", normalize(text))


def _missing_mentions(cover_letter: str, lead: JobLeadRow) -> list[str]:
    violations = []
    company = _without_legal_suffix(lead.company or "")
    if company and not mentions(cover_letter, company):
        violations.append(f"cover letter does not mention the company: {lead.company}")
    role = _role(lead.title or "")
    if normalize(role) and not mentions(_spell_senior(cover_letter), _spell_senior(role)):
        violations.append(f"cover letter does not mention the role: {role}")
    return violations


def _letter_extras(lead: JobLeadRow) -> str:
    """Words the cover letter may use because they describe the job applied for."""
    title = lead.title or ""
    extras = [lead.company or "", title, lead.location or "", _spell_senior(title).title()]
    if "senior" in _spell_senior(title).split():
        extras.append("Sr")
    return "\n".join(extras)


_FACT_RULES = (
    "Do not mention any skill, technology, employer, certification, degree or number that is "
    "not in the base resume (the company and role you are applying to are the exception).\n"
    "The lists employers, job_titles and skills must include everything you used in both "
    "documents, not counting the company and role you are applying to.\n\n"
)


def _cover_letter_rules(lead: JobLeadRow, profile: dict) -> str:
    return (
        "Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}). The cover letter must name the company "
        f"({lead.company}) and the role ({_role(lead.title or '')}). Mention this company and "
        "role ONLY in the cover letter, never as experience in the resume.\n"
    )


def _job_block(lead: JobLeadRow) -> str:
    return (
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}"
    )


def build_prompt(lead: JobLeadRow, profile: dict, resume: str) -> str:
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        f"pages. {_cover_letter_rules(lead, profile)}{_FACT_RULES}"
        f"BASE RESUME:\n{resume}\n\n{_job_block(lead)}"
    )


def build_edit_prompt(lead: JobLeadRow, profile: dict, template: ResumeTemplate) -> str:
    """Like `build_prompt`, for a base resume whose layout is kept and whose text is reworded."""
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may emphasise and rephrase "
        "real content to match the job's keywords.\n"
        "The base resume is shown as numbered paragraphs. Every paragraph is kept in the final "
        "resume, in the same order and layout: nothing is removed, merged or shortened. Return "
        "`edits` ONLY for paragraphs you want to reword so the job's keywords show (usually the "
        "summary, the skills lines and some bullets). An edit is the complete new text of that "
        "paragraph as plain text, without a bullet number or the bold label before the ‖ sign, "
        "and it keeps the facts, numbers and level of detail of the original. Paragraphs marked "
        "(fixed) cannot be edited. A paragraph left out of `edits` stays as it is.\n"
        f"{_cover_letter_rules(lead, profile)}{_FACT_RULES}"
        f"BASE RESUME:\n{template.outline()}\n\n{_job_block(lead)}"
    )


def _template(profile: dict) -> ResumeTemplate | None:
    """The base resume as a template, when it is a .docx whose layout can be kept."""
    path = Path(profile.get("resume_file") or "")
    if path.suffix.lower() == ".docx" and path.is_file():
        return ResumeTemplate(path)
    return None


def tailor_lead(lead: JobLeadRow, profile: dict, resume: str, llm: LLMClient, out_dir: str) -> None:
    """Write a verified resume and cover letter for one lead and record their paths.

    A .docx base resume (`profile["resume_file"]`) is reworded in place, so the kit's resume
    keeps its layout, styling and every section. Any other base resume is rewritten as
    markdown. Raises TailorRejected if a second attempt still contains claims missing from
    the resume.
    """
    template = _template(profile)
    prompt = (
        build_edit_prompt(lead, profile, template)
        if template
        else build_prompt(lead, profile, resume)
    )
    schema = TailoredEdits if template else Tailored
    allowed = _letter_extras(lead)

    def check(answer: Tailored | TailoredEdits) -> tuple[Tailored, list[str]]:
        problems = []
        if template:
            edits = {edit.index: edit.text for edit in answer.edits}
            doc, problems = template.render(edits)
            out = Tailored(resume_markdown=docx_text(doc), **answer.model_dump(exclude={"edits"}))
        else:
            out = answer
        found = find_violations(out, resume, allowed, profile.get("name") or "")
        return out, problems + found + _missing_mentions(out.cover_letter, lead)

    answer = llm.ask(prompt, schema, step="tailor")
    out, violations = check(answer)
    if violations:
        retry = (
            f"{prompt}\n\nYOUR PREVIOUS ANSWER WAS REJECTED for these problems:\n- "
            + "\n- ".join(violations)
            + "\nRewrite it, fixing every problem and using only facts from the base resume."
        )
        answer = llm.ask(retry, schema, step="tailor_retry")
        out, violations = check(answer)
        if violations:
            raise TailorRejected(violations)
    folder = Path(out_dir) / kit_folder_name(lead)
    resume_path, letter_path = folder / "resume.docx", folder / "cover_letter.docx"
    link_paths = [folder / "apply_link.url", folder / "apply_link.webloc"]
    try:
        if template:
            template.save({edit.index: edit.text for edit in answer.edits}, resume_path)
        else:
            write_docx(out.resume_markdown, resume_path)
        write_docx(out.cover_letter, letter_path)
        _write_apply_links(lead.url, folder)
    except BaseException:  # never leave half a kit on disk
        for path in (resume_path, letter_path, *link_paths):
            path.unlink(missing_ok=True)
        raise
    lead.resume_path = str(resume_path)
    lead.cover_letter_path = str(letter_path)


def tailor_matched(
    session: Session, profile: dict, resume: str, llm: LLMClient, settings: Settings
) -> int:
    """Build kits for matched jobs, best score first, up to the daily cap. Returns kits built."""
    if settings.daily_kit_cap == 0:
        print(
            "Step 3/3 tailor: off (daily_kit_cap=0); use the dashboard's Tailor button", flush=True
        )
        return 0
    matched = session.execute(
        select(JobLeadRow.id, JobLeadRow.title, JobLeadRow.company)
        .where(or_(JobLeadRow.status == MATCHED, abandoned(datetime.now(UTC))))
        .order_by(JobLeadRow.score.desc(), JobLeadRow.id)
    ).all()
    cap = settings.daily_kit_cap
    print(f"Step 3/3 tailor: {min(len(matched), cap)} matched jobs (cap {cap})", flush=True)
    built = attempted = 0
    for lead_id, title, company in matched:
        if attempted == cap:
            break
        name = f"{title} at {company}"
        session.commit()
        claimed_at = datetime.now(UTC)
        if not claim(session, lead_id, claimed_at, (MATCHED,)):
            session.commit()
            print(f"  skipped {name}: changed or being tailored since the step began", flush=True)
            continue
        attempted += 1
        lead = session.get(JobLeadRow, lead_id, populate_existing=True)
        session.expunge(lead)  # so that only release() can write what the build sets on it
        session.commit()  # no open transaction during the LLM call
        status, reason, kit, note = MATCHED, None, None, None
        try:
            tailor_lead(lead, profile, resume, llm, settings.output_dir)
        except LLMUnavailable as exc:
            _finish(session, lead_id, claimed_at, MATCHED)
            print(f"  Gemini unavailable ({exc}): stopping. Rerun later to continue.", flush=True)
            break
        except (errors.APIError, LLMModelNotFound):  # bad key, request or config: stop the run
            _finish(session, lead_id, claimed_at, MATCHED)
            raise
        except LLMInvalidOutput as exc:
            status, reason = ERROR, f"tailoring failed: {exc}"
            note = f"error {name}: {exc}"
        except TailorRejected as exc:
            status, reason = TAILOR_FAILED, f"{REJECTED_NOTE}{exc}"
            note = f"tailor_failed {name}: {exc}"
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the run
            status, reason = ERROR, f"tailoring failed: {exc!r}"
            note = f"error {name}: {exc!r}"
        except BaseException:  # interrupted: the next run must still find the job
            _finish(session, lead_id, claimed_at, MATCHED)
            raise
        else:
            status, kit = KIT_READY, (lead.resume_path, lead.cover_letter_path)
            note = f"kit_ready {name}"
        if not _finish(session, lead_id, claimed_at, status, reason=reason, kit=kit):
            print(f"  skipped {name}: its claim was taken over, result discarded", flush=True)
            continue
        built += status == KIT_READY
        print(f"  {note}", flush=True)
    return built


def _finish(
    session: Session,
    lead_id: int,
    claimed_at: datetime,
    status: str,
    *,
    reason: str | None = None,
    kit: tuple[str | None, str | None] | None = None,
) -> bool:
    """Release `daily`'s claim in a transaction of its own."""
    released = release(session, lead_id, claimed_at, status, reason=reason, kit=kit)
    session.commit()
    return released
