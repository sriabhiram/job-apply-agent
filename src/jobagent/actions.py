"""Status changes the user makes from the dashboard: Later, back to Ready, Dismiss."""

import shutil
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.housekeeping import forget_kit, kit_folder
from jobagent.settings import Settings
from jobagent.status import DISMISSED, KIT_READY, LATER, MATCHED, NOTIFIED, TAILOR_FAILED

LATER_FROM = (MATCHED, KIT_READY, NOTIFIED, TAILOR_FAILED)
DISMISS_FROM = (*LATER_FROM, LATER)


class ActionRefused(Exception):
    """The job does not exist, or its status does not allow the action."""


def _lead(session: Session, lead_id: int, allowed: tuple[str, ...]) -> JobLeadRow:
    lead = session.get(JobLeadRow, lead_id)
    if lead is None:
        raise ActionRefused(f"#{lead_id}: no such job")
    if lead.status not in allowed:
        raise ActionRefused(f"#{lead_id}: not possible while the job is {lead.status}")
    return lead


def mark_later(session: Session, lead_id: int) -> JobLeadRow:
    lead = _lead(session, lead_id, LATER_FROM)
    lead.status = LATER
    lead.acted_at = datetime.now(UTC)
    session.commit()
    return lead


def back_to_ready(session: Session, lead_id: int) -> JobLeadRow:
    lead = _lead(session, lead_id, (LATER,))
    lead.status = KIT_READY if lead.resume_path else MATCHED
    lead.acted_at = datetime.now(UTC)
    session.commit()
    return lead


def dismiss(session: Session, lead_id: int, settings: Settings) -> JobLeadRow:
    """Dismiss a job and delete its kit folder, which cleanup would never reach."""
    lead = _lead(session, lead_id, DISMISS_FROM)
    folder = kit_folder(lead, settings)
    if folder is not None and folder.is_dir():
        shutil.rmtree(folder)
    forget_kit(lead)
    lead.status = DISMISSED
    lead.acted_at = datetime.now(UTC)
    session.commit()
    return lead
