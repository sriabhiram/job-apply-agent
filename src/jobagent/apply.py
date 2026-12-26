"""Fill in applications with a Gemini-driven browser. A human reviews and clicks Submit."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import yaml
from browser_use import Agent, Browser, ChatGoogle
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.llm import LLMClient, LLMInvalidOutput, LLMUnavailable
from jobagent.settings import Settings
from jobagent.status import APPLIED, ERROR, KIT_READY, MATCHED, SKIPPED
from jobagent.tailor import TailorRejected, tailor_lead

CHOICES = {"a": APPLIED, "s": SKIPPED, "f": ERROR}


def build_task(lead: JobLeadRow, profile: dict) -> str:
    candidate = yaml.safe_dump({k: v for k, v in profile.items() if k != "preferences"})
    return (
        f'Apply for the job "{lead.title}" at "{lead.company}" ({lead.location}).\n'
        f"The LinkedIn posting is https://www.linkedin.com/jobs/view/{lead.external_job_id}/ . "
        "Use it only to confirm the role. Do NOT apply on LinkedIn.\n"
        "1. Find the official application page on the company's own careers site or ATS "
        "(search the web for the company and job title) and click Apply.\n"
        "2. Fill in every field using ONLY the candidate details below. If a question cannot be "
        "answered from them, leave it blank, or pick the most neutral option for optional "
        "demographic questions. Never invent facts.\n"
        "3. Upload resume.docx as the resume and cover_letter.docx as the cover letter "
        "when asked.\n"
        "4. STOP before the final Submit / Send application button. NEVER click it, and do not "
        "create accounts with passwords unless the form requires it to continue.\n"
        "5. Reply with the application page URL and a list of the fields you could not fill.\n\n"
        f"CANDIDATE DETAILS:\n{candidate}"
    )


async def apply_ready(
    session: Session, profile: dict, resume: str, settings: Settings, limit: int
) -> None:
    leads = session.scalars(
        select(JobLeadRow)
        .where(JobLeadRow.status.in_([MATCHED, KIT_READY]))
        .order_by(JobLeadRow.score.desc())
        .limit(limit)
    ).all()
    session.commit()  # no open transaction during tailoring, the browser run or the prompt
    if not leads:
        print("Nothing is ready to apply to. Run `jobagent daily` first.")
        return
    llm = ChatGoogle(model=settings.gemini_model, api_key=settings.google_api_key)
    tailor_llm = LLMClient(settings)
    browser = Browser("chromium", headless=False, keep_alive=True)  # stays open for your review
    for lead in leads:
        print(f"\n=== [{lead.score}] {lead.title} at {lead.company} ({lead.location})")
        print(f"    why: {lead.reason}")
        if not lead.resume_path:  # tailor only now, for jobs you are really applying to
            print("    tailoring resume and cover letter...", flush=True)
            try:
                tailor_lead(lead, profile, resume, tailor_llm, settings.output_dir)
            except LLMUnavailable as exc:
                print(f"    Gemini unavailable ({exc}): stopping. Rerun later.")
                return
            except LLMInvalidOutput as exc:
                print(f"    could not tailor ({exc}): skipping this job")
                continue
            except TailorRejected as exc:
                print(f"    could not tailor safely ({exc}): skipping this job")
                continue
            session.commit()
        print(f"    files: {Path(lead.resume_path).parent}")
        agent = Agent(
            build_task(lead, profile),
            llm=llm,
            browser=browser,
            workspace=Path(lead.resume_path).parent.resolve(),
        )
        history = await agent.run(max_steps=60)
        print(f"\nAgent report:\n{history.final_result()}\n")
        answer = ""
        while answer not in {*CHOICES, "q"}:
            answer = (
                (
                    await asyncio.to_thread(
                        input,
                        "Review the form in the browser and submit it yourself if it looks right.\n"
                        "[a] I submitted it  [s] skip this job  [f] failed / retry later  "
                        "[q] quit: ",
                    )
                )
                .strip()
                .lower()
            )
        if answer == "q":
            return
        lead.status = CHOICES[answer]
        if answer == "a":
            lead.applied_at = datetime.now(UTC)
        session.commit()
