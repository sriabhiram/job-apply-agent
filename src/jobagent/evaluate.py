"""Score new leads: a free code filter first, then batched Gemini calls."""

from math import ceil

import yaml
from pydantic import BaseModel, Field
from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.llm import LLMClient, LLMInvalidOutput, LLMUnavailable
from jobagent.status import MATCHED, NEW, SKIPPED
from jobagent.textutil import mentions, normalize

BATCH_SIZE = 10  # jobs scored per Gemini call
JD_CHARS = 3000  # job description characters sent to Gemini per job
MAX_SKILLS = 8  # matched skills kept per job


class Verdict(BaseModel):
    id: int = Field(description="The job id given in the prompt")
    score: int = Field(description="0-100: how well the candidate fits this job")
    apply: bool = Field(description="true if the candidate should apply")
    reason: str = Field(description="One short sentence explaining the decision")
    matched_skills: list[str] = Field(
        description="Skills from the candidate's resume that this job asks for, "
        "most important first"
    )


class BatchEvaluation(BaseModel):
    verdicts: list[Verdict]


def prefilter(lead: JobLeadRow, prefs: dict) -> str | None:
    """Free checks that need no LLM. Returns a reason to skip the job, or None to keep it."""
    title = (lead.title or "").lower()
    place = (lead.location or "").lower()
    jd = (lead.jd_text or "").lower()

    skills = prefs.get("skills") or []
    targets = prefs.get("titles") or []
    if targets and title:
        best = max(fuzz.token_set_ratio(title, t.lower()) for t in targets)
        names_a_skill = any(mentions(title, skill) for skill in skills)  # e.g. "Lead (Python)"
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
        hits = sum(mentions(jd, skill) for skill in skills)
        if hits < needed:
            return f"description mentions only {hits} of your skills (needs {needed})"
    return None


def _known_skills(skills: list[str], resume: str) -> list[str]:
    """The skills the resume really names, without duplicates, at most MAX_SKILLS."""
    kept: dict[str, str] = {}
    for skill in skills:
        if mentions(resume, skill):
            kept.setdefault(normalize(skill), skill.strip())
    return list(kept.values())[:MAX_SKILLS]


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


def evaluate_new(session: Session, profile: dict, resume: str, llm: LLMClient) -> int:
    """Skip obvious misses for free, score the rest in batches. Returns how many were matched.

    The session is committed before every LLM call so no transaction is open while waiting.
    """
    prefs = profile.get("preferences", {})
    min_score = prefs.get("min_score", 60)
    leads = session.scalars(
        select(JobLeadRow).where(
            JobLeadRow.status == NEW,
            JobLeadRow.jd_status == "fetched",
            JobLeadRow.possible_duplicate_of.is_(None),
        )
    ).all()

    keep = []
    for lead in leads:
        why = prefilter(lead, prefs)
        if why:
            lead.status, lead.score, lead.reason = SKIPPED, 0, f"prefilter: {why}"
        else:
            keep.append(lead)
    session.commit()
    print(
        f"Step 2/3 score: {len(leads)} new jobs -> {len(leads) - len(keep)} dropped by the "
        f"free pre-filter, {len(keep)} to Gemini in {ceil(len(keep) / BATCH_SIZE)} batched calls",
        flush=True,
    )
    if not prefs.get("skills"):
        print("  tip: add `skills: [...]` under preferences to filter more jobs for free")

    preferences = yaml.safe_dump(prefs)
    matched = 0
    for start in range(0, len(keep), BATCH_SIZE):
        batch = keep[start : start + BATCH_SIZE]
        prompt = _batch_prompt(batch, preferences, resume)
        session.commit()  # no open transaction during the LLM call
        try:
            verdicts = llm.ask(prompt, BatchEvaluation, step="score")
        except LLMUnavailable as exc:
            print(f"  Gemini unavailable ({exc}): stopping. Rerun later to continue.", flush=True)
            break
        except LLMInvalidOutput as exc:
            print(f"  batch returned invalid output ({exc}): its jobs stay new", flush=True)
            continue
        by_id = {v.id: v for v in verdicts.verdicts}
        for lead in batch:
            verdict = by_id.get(lead.id)
            if verdict is None:
                continue  # no verdict returned: stays 'new' and is retried on the next run
            lead.score, lead.reason = verdict.score, verdict.reason
            lead.matched_skills = _known_skills(verdict.matched_skills, resume)
            lead.status = MATCHED if verdict.apply and verdict.score >= min_score else SKIPPED
            matched += lead.status == MATCHED
            print(
                f"  {lead.status:<7} score={lead.score:<3} {lead.title} at {lead.company}",
                flush=True,
            )
        session.commit()
    return matched
