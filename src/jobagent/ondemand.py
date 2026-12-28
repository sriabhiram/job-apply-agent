"""Tailor one job on request (the dashboard's Tailor button), with a lock and a daily budget."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, and_, func, or_, select, update
from sqlalchemy.orm import Session

from jobagent.db.session import session_scope
from jobagent.db.tables import JobLeadRow, LlmCallRow
from jobagent.llm import LLMClient, LLMInvalidOutput, LLMUnavailable
from jobagent.llm_log import db_recorder
from jobagent.settings import Settings
from jobagent.status import KIT_READY, MATCHED, TAILOR_FAILED, TAILORING
from jobagent.tailor import TailorRejected, tailor_lead

WEB_STEP_PREFIX = "web_"
STALE_AFTER = timedelta(minutes=10)
TAILORABLE = (MATCHED, TAILOR_FAILED)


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
        .where(LlmCallRow.step.like(f"{WEB_STEP_PREFIX}%"), LlmCallRow.created_at >= midnight)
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
    start a second build. A claim older than STALE_AFTER counts as abandoned.
    """
    now = now or datetime.now(UTC)
    with session_scope(engine) as session:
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
        claimed = session.execute(
            update(JobLeadRow)
            .where(
                JobLeadRow.id == lead_id,
                or_(
                    JobLeadRow.status.in_(TAILORABLE),
                    and_(
                        JobLeadRow.status == TAILORING,
                        or_(
                            JobLeadRow.tailor_started_at.is_(None),
                            JobLeadRow.tailor_started_at < now - STALE_AFTER,
                        ),
                    ),
                ),
            )
            .values(status=TAILORING, tailor_started_at=now)
            # SQLite returns naive datetimes, which the ORM cannot compare in Python.
            .execution_options(synchronize_session=False)
        ).rowcount
        if not claimed:
            return TailorOutcome(False, "already being tailored; wait for it to finish")
        session.refresh(lead)
    try:
        tailor_lead(lead, profile, resume, make_llm(budget), settings.output_dir)
    except TailorRejected as exc:
        _release(engine, lead_id, TAILOR_FAILED, reason=f"tailoring rejected: {exc}")
        return TailorOutcome(False, f"the fact check rejected the kit: {exc}")
    except (LLMUnavailable, LLMInvalidOutput) as exc:
        _release(engine, lead_id, MATCHED)
        return TailorOutcome(False, f"Gemini could not tailor it now ({exc}); try again later")
    except Exception as exc:  # noqa: BLE001 - shown on the page; the job must not stay claimed
        _release(engine, lead_id, MATCHED)
        return TailorOutcome(False, f"tailoring failed: {exc!r}")
    _release(engine, lead_id, KIT_READY, kit=(lead.resume_path, lead.cover_letter_path))
    return TailorOutcome(True, "kit ready")


def _release(
    engine: Engine,
    lead_id: int,
    status: str,
    *,
    reason: str | None = None,
    kit: tuple[str | None, str | None] | None = None,
) -> None:
    with session_scope(engine) as session:
        lead = session.get(JobLeadRow, lead_id)
        lead.status, lead.tailor_started_at = status, None
        if reason:
            lead.reason = f"{lead.reason or ''} | {reason}".strip(" |")
        if kit:
            lead.resume_path, lead.cover_letter_path = kit
