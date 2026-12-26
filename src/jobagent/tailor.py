"""Tailor the base resume and write a cover letter for one job."""

from pathlib import Path

from pydantic import BaseModel, Field

from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import JD_CHARS
from jobagent.llm import LLMClient
from jobagent.profile import write_docx


class Tailored(BaseModel):
    resume_markdown: str = Field(description="Tailored resume. '# Name', '## Section', '- bullet'")
    cover_letter: str = Field(description="Plain-text cover letter, three short paragraphs")


def build_prompt(lead: JobLeadRow, profile: dict, resume: str) -> str:
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        "pages. Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}).\n\n"
        f"BASE RESUME:\n{resume}\n\n"
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}"
    )


def tailor_lead(lead: JobLeadRow, profile: dict, resume: str, llm: LLMClient, out_dir: str) -> None:
    """Write a tailored resume and cover letter for one lead and record their paths."""
    out = llm.ask(build_prompt(lead, profile, resume), Tailored, step="tailor")
    folder = Path(out_dir) / str(lead.id)
    write_docx(out.resume_markdown, folder / "resume.docx")
    write_docx(out.cover_letter, folder / "cover_letter.docx")
    lead.resume_path = str(folder / "resume.docx")
    lead.cover_letter_path = str(folder / "cover_letter.docx")
