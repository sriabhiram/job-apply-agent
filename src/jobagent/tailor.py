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
from jobagent.textutil import mentions

_NUMBER = re.compile(r"\d[\d,.]*\d|\d")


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
    return {match.rstrip(".,") for match in _NUMBER.findall(text)}


def find_violations(out: Tailored, base_resume: str) -> list[str]:
    """List every employer, title, skill, number or date in `out` that the base resume lacks."""
    violations = []
    for kind, items in (
        ("employer", out.employers),
        ("job title", out.job_titles),
        ("skill", out.skills),
    ):
        for item in items:
            if item.strip() and not mentions(base_resume, item):
                violations.append(f"{kind} not in base resume: {item}")
    unknown = _numbers(out.resume_markdown + "\n" + out.cover_letter) - _numbers(base_resume)
    violations += [f"number or date not in base resume: {n}" for n in sorted(unknown)]
    return violations


def build_prompt(lead: JobLeadRow, profile: dict, resume: str) -> str:
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        "pages. Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}). Also list every employer, job title "
        "and skill you used in the resume.\n\n"
        f"BASE RESUME:\n{resume}\n\n"
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}"
    )


def tailor_lead(lead: JobLeadRow, profile: dict, resume: str, llm: LLMClient, out_dir: str) -> None:
    """Write a verified resume and cover letter for one lead and record their paths.

    Raises TailorRejected if a second attempt still contains claims missing from the resume.
    """
    prompt = build_prompt(lead, profile, resume)
    out = llm.ask(prompt, Tailored, step="tailor")
    violations = find_violations(out, resume)
    if violations:
        retry = (
            f"{prompt}\n\nYOUR PREVIOUS ANSWER WAS REJECTED because it contained claims that are "
            "not in the base resume:\n- "
            + "\n- ".join(violations)
            + "\nRewrite it using only facts from the base resume."
        )
        out = llm.ask(retry, Tailored, step="tailor_retry")
        violations = find_violations(out, resume)
        if violations:
            raise TailorRejected(violations)
    folder = Path(out_dir) / str(lead.id)
    write_docx(out.resume_markdown, folder / "resume.docx")
    write_docx(out.cover_letter, folder / "cover_letter.docx")
    lead.resume_path = str(folder / "resume.docx")
    lead.cover_letter_path = str(folder / "cover_letter.docx")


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
            lead.reason = f"tailoring failed: {exc!r}"
            session.commit()
            print(f"  error {lead.title} at {lead.company}: {exc!r}", flush=True)
            continue
        lead.status = KIT_READY
        session.commit()
        built += 1
        print(f"  kit_ready {lead.title} at {lead.company}", flush=True)
    return built
