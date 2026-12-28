"""Tailor one job on request (the dashboard's Tailor button), with a lock and a daily budget."""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, exists, func, select
from sqlalchemy.orm import Session, aliased

from jobagent.claims import REJECTED_NOTE, STALE_AFTER, claim, release
from jobagent.db.session import session_scope
from jobagent.db.tables import JobLeadRow, LlmCallRow
from jobagent.llm import LLMClient, LLMInvalidOutput, LLMUnavailable
from jobagent.llm_log import db_recorder
from jobagent.settings import Settings
from jobagent.status import KIT_READY, MATCHED, TAILOR_FAILED, TAILORING
from jobagent.tailor import TailorRejected, tailor_lead

WEB_STEP_PREFIX = "web_"
TAILORABLE = (MATCHED, TAILOR_FAILED)
# NOT EXISTS alone is not exclusive between concurrent transactions under Postgres READ
# COMMITTED. The dashboard is one process, so a process lock around the claim is enough.
_claim_lock = threading.Lock()


@dataclass(frozen=True)
class TailorOutcome:
    ok: bool
    message: str


def web_calls_today(session: Session, now: datetime) -> int:
    """Gemini calls the dashboard made since UTC midnight."""
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    count = session.scalar(
        select(func.count())
        .select_from(LlmCallRow)
        .where(
            LlmCallRow.step.startswith(WEB_STEP_PREFIX, autoescape=True),
            LlmCallRow.created_at >= midnight,
        )
    )
    return count or 0


def web_llm_factory(settings: Settings, engine: Engine) -> Callable[[int], LLMClient]:
    """Clients for dashboard tailoring: limited to `budget` calls, logged as `web_` steps."""

    def make(budget: int) -> LLMClient:
        return LLMClient(
            settings.model_copy(update={"llm_budget_per_run": budget}),
            recorder=db_recorder(engine, step_prefix=WEB_STEP_PREFIX),
        )

    return make


def tailor_one(
    engine: Engine,
    lead_id: int,
    profile: dict,
    resume: str,
    settings: Settings,
    make_llm: Callable[[int], LLMClient],
    now: datetime | None = None,
) -> TailorOutcome:
    """Build the kit for one job, as the dashboard's Tailor button does.

    The job is claimed (status `tailoring`) in its own transaction, so a second click cannot
    start a second build, and only one job is built at a time so that the daily budget is not
    spent twice. A claim older than STALE_AFTER counts as abandoned. The result is recorded
    only if the claim has not been taken over since.
    """
    # SQLite drops the offset, so the claim timestamp must always be written in UTC.
    now = (now or datetime.now(UTC)).astimezone(UTC)
    with _claim_lock, session_scope(engine) as session:
        lead = session.get(JobLeadRow, lead_id)
        if lead is None:
            return TailorOutcome(False, f"#{lead_id}: no such job")
        if lead.status not in (*TAILORABLE, TAILORING):
            return TailorOutcome(False, f"cannot tailor a job that is {lead.status}")
        budget = settings.web_tailor_daily_budget - web_calls_today(session, now)
        if budget <= 0:
            return TailorOutcome(
                False,
                f"today's dashboard budget of {settings.web_tailor_daily_budget} Gemini calls "
                "is spent; try again tomorrow",
            )
        # An abandoned claim has lost the status it was made from.
        previous = lead.status if lead.status in TAILORABLE else MATCHED
        other = aliased(JobLeadRow)
        other_busy = exists().where(
            other.id != lead_id,
            other.status == TAILORING,
            other.tailor_started_at > now - STALE_AFTER,
        )
        claimed = claim(session, lead_id, now, TAILORABLE, ~other_busy)
        if not claimed:
            if session.scalar(select(other_busy)):
                return TailorOutcome(
                    False,
                    "another job is being tailored (dashboard or daily run); try again shortly",
                )
            return TailorOutcome(False, "already being tailored; wait for it to finish")
        session.refresh(lead)

    status, reason, kit = previous, None, None
    try:
        tailor_lead(lead, profile, resume, make_llm(budget), settings.output_dir)
    except TailorRejected as exc:
        status, reason = TAILOR_FAILED, f"{REJECTED_NOTE}{exc}"
        outcome = TailorOutcome(False, f"the fact check rejected the kit: {exc}")
    except (LLMUnavailable, LLMInvalidOutput) as exc:
        outcome = TailorOutcome(False, f"Gemini could not tailor it now ({exc}); try again later")
    except Exception as exc:  # noqa: BLE001 - shown on the page; the job must not stay claimed
        logging.getLogger(__name__).exception("tailoring job #%s failed", lead_id)
        outcome = TailorOutcome(False, f"tailoring failed: {exc!r}")
    else:
        status, kit = KIT_READY, (lead.resume_path, lead.cover_letter_path)
        outcome = TailorOutcome(True, "kit ready")
    with session_scope(engine) as session:
        released = release(session, lead_id, now, status, reason=reason, kit=kit)
    if not released:
        return TailorOutcome(
            False, f"#{lead_id}: a newer Tailor request took over; this result was discarded"
        )
    return outcome
