"""Score new leads (cheap code filter first, then batched Gemini calls) and tailor documents."""

import re
import time
from math import ceil
from pathlib import Path

import yaml
from docx import Document
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field
from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from jobagent.db.tables import JobLeadRow
from jobagent.settings import Settings

BATCH_SIZE = 10  # jobs scored per Gemini call
JD_CHARS = 3000  # job description characters sent to Gemini per job

calls = 0  # Gemini calls made by this process (printed at the end of `daily`)
_last_call = 0.0


class Verdict(BaseModel):
    id: int = Field(description="The job id given in the prompt")
    score: int = Field(description="0-100: how well the candidate fits this job")
    apply: bool = Field(description="true if the candidate should apply")
    reason: str = Field(description="One short sentence explaining the decision")


class BatchEvaluation(BaseModel):
    verdicts: list[Verdict]


class Tailored(BaseModel):
    resume_markdown: str = Field(description="Tailored resume. '# Name', '## Section', '- bullet'")
    cover_letter: str = Field(description="Plain-text cover letter, three short paragraphs")


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, errors.APIError) and exc.code in (429, 500, 503)


@retry(
    retry=retry_if_exception(_is_retryable),
    wait=wait_exponential(multiplier=5, max=60),
    stop=stop_after_attempt(3),
    reraise=True,
)
def _generate(client: genai.Client, model: str, prompt: str, schema: type[BaseModel]):
    return client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=schema
        ),
    )


def ask(prompt: str, schema: type[BaseModel], settings: Settings):
    """One Gemini call returning a validated Pydantic object. Paced to respect free-tier RPM."""
    global calls, _last_call
    wait = settings.gemini_min_interval_seconds - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    client = genai.Client(api_key=settings.google_api_key)
    try:
        return _generate(client, settings.gemini_model, prompt, schema).parsed
    finally:
        calls += 1
        _last_call = time.monotonic()


def load_profile(settings: Settings) -> dict:
    path = Path(settings.profile_file)
    if not path.exists():
        raise SystemExit(f"{path} not found. Copy profile.example.yaml to {path} and fill it in.")
    return yaml.safe_load(path.read_text())


def read_resume(path: str) -> str:
    file = Path(path)
    if file.suffix.lower() == ".docx":
        doc = Document(str(file))
        lines = [p.text for p in doc.paragraphs]
        for table in doc.tables:  # many resumes keep content in tables
            lines += [cell.text for row in table.rows for cell in row.cells]
        return "\n".join(line for line in lines if line.strip())
    return file.read_text()


def write_docx(text: str, path: Path) -> None:
    """Render simple markdown (#, ##, - bullets, paragraphs) as a DOCX."""
    doc = Document()
    for raw in text.splitlines():
        line = raw.strip().replace("**", "")
        if not line:
            continue
        if line.startswith("## "):
            doc.add_heading(line[3:], level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:], level=1)
        elif line.startswith(("- ", "* ")):
            doc.add_paragraph(line[2:], style="List Bullet")
        else:
            doc.add_paragraph(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


def _mentions(text: str, term: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", text) is not None


def prefilter(lead: JobLeadRow, prefs: dict) -> str | None:
    """Free checks that need no LLM. Returns a reason to skip the job, or None to keep it."""
    title = (lead.title or "").lower()
    place = (lead.location or "").lower()
    jd = (lead.jd_text or "").lower()

    skills = prefs.get("skills") or []
    targets = prefs.get("titles") or []
    if targets and title:
        best = max(fuzz.token_set_ratio(title, t.lower()) for t in targets)
        names_a_skill = any(_mentions(title, skill) for skill in skills)  # e.g. "Lead (Python)"
        if best < prefs.get("title_match_min", 50) and not names_a_skill:
            return f"title '{lead.title}' does not resemble your target titles"

    locations = [loc.lower() for loc in prefs.get("locations") or []]
    if locations and place:
        in_place = any(loc in place for loc in locations)
        remote_ok = "remote" in locations and "remote" in f"{title} {place} {jd}"
        if not (in_place or remote_ok):
            return f"location '{lead.location}' is not in your preferred locations"

    for term in prefs.get("avoid") or []:
        if term.lower() in f"{title} {(lead.company or '').lower()}":
            return f"matches your avoid list ('{term}')"

    if skills:
        needed = min(prefs.get("min_skill_hits", 2), len(skills))
        hits = sum(_mentions(jd, skill) for skill in skills)
        if hits < needed:
            return f"description mentions only {hits} of your skills (needs {needed})"
    return None


def _batch_prompt(batch: list[JobLeadRow], preferences: str, resume: str) -> str:
    jobs = "\n\n".join(
        f"### JOB id={lead.id}\nTitle: {lead.title}\nCompany: {lead.company}\n"
        f"Location: {lead.location}\nDescription:\n{(lead.jd_text or '')[:JD_CHARS]}"
        for lead in batch
    )
    return (
        "You screen job postings for a candidate and decide whether they should apply.\n"
        "Return exactly one verdict per job, using the job's id. Set apply=true only if the "
        "role, seniority and location fit their preferences and they meet most of the required "
        "skills. A moderate stretch is fine.\n\n"
        f"CANDIDATE PREFERENCES:\n{preferences}\n\nCANDIDATE RESUME:\n{resume}\n\n{jobs}"
    )


def evaluate_new(session: Session, profile: dict, resume: str, settings: Settings) -> int:
    """Skip obvious misses for free, score the rest in batches. Returns how many became ready."""
    prefs = profile.get("preferences", {})
    min_score = prefs.get("min_score", 60)
    leads = session.scalars(
        select(JobLeadRow).where(
            JobLeadRow.status == "new",
            JobLeadRow.jd_status == "fetched",
            JobLeadRow.possible_duplicate_of.is_(None),
        )
    ).all()

    keep = []
    for lead in leads:
        why = prefilter(lead, prefs)
        if why:
            lead.status, lead.score, lead.reason = "skipped", 0, f"prefilter: {why}"
        else:
            keep.append(lead)
    session.commit()
    print(
        f"Step 2/2 evaluate: {len(leads)} new jobs -> {len(leads) - len(keep)} dropped by the "
        f"free pre-filter, {len(keep)} to Gemini in {ceil(len(keep) / BATCH_SIZE)} batched calls",
        flush=True,
    )
    if not prefs.get("skills"):
        print("  tip: add `skills: [...]` under preferences to filter more jobs for free")

    preferences = yaml.safe_dump(prefs)
    ready = 0
    for start in range(0, len(keep), BATCH_SIZE):
        batch = keep[start : start + BATCH_SIZE]
        try:
            verdicts = ask(_batch_prompt(batch, preferences, resume), BatchEvaluation, settings)
        except errors.APIError as exc:
            print(f"  Gemini error ({exc.code}): stopping. Rerun later to continue.", flush=True)
            break
        by_id = {v.id: v for v in verdicts.verdicts}
        for lead in batch:
            verdict = by_id.get(lead.id)
            if verdict is None:
                continue  # no verdict returned: stays 'new' and is retried on the next run
            lead.score, lead.reason = verdict.score, verdict.reason
            lead.status = "ready" if verdict.apply and verdict.score >= min_score else "skipped"
            ready += lead.status == "ready"
            print(
                f"  {lead.status:<7} score={lead.score:<3} {lead.title} at {lead.company}",
                flush=True,
            )
        session.commit()
    return ready


def tailor_lead(lead: JobLeadRow, profile: dict, resume: str, settings: Settings) -> None:
    """Write a tailored resume and cover letter for one lead and record their paths."""
    out = ask(
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        "pages. Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}).\n\n"
        f"BASE RESUME:\n{resume}\n\n"
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}",
        Tailored,
        settings,
    )
    folder = Path(settings.output_dir) / str(lead.id)
    write_docx(out.resume_markdown, folder / "resume.docx")
    write_docx(out.cover_letter, folder / "cover_letter.docx")
    lead.resume_path = str(folder / "resume.docx")
    lead.cover_letter_path = str(folder / "cover_letter.docx")
