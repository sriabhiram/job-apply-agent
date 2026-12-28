"""The `tailoring` claim that keeps the dashboard and `daily` off each other's jobs.

Neither function commits: each belongs in its own short transaction, with none open while the kit
is built. Apart from `ondemand` because `ondemand` imports `tailor`, which needs these too.
"""

import re
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, or_, update
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.status import TAILORING

STALE_AFTER = timedelta(minutes=10)
# `release` finds earlier rejection notes in `reason` by this prefix.
REJECTED_NOTE = "tailoring rejected: "


def abandoned(now: datetime) -> ColumnElement[bool]:
    """A `tailoring` job whose claim nobody holds any more. `now` must be in UTC."""
    return and_(
        JobLeadRow.status == TAILORING,
        or_(
            JobLeadRow.tailor_started_at.is_(None),
            JobLeadRow.tailor_started_at < now - STALE_AFTER,
        ),
    )


def claim(
    session: Session,
    lead_id: int,
    now: datetime,
    statuses: tuple[str, ...],
    *conditions: ColumnElement[bool],
) -> bool:
    """Mark the job `tailoring` if it is in `statuses` or its claim is stale. False if not.

    `now` must be in UTC (SQLite drops the offset) and identifies the claim to `release`.
    """
    claimed = session.execute(
        update(JobLeadRow)
        .where(
            JobLeadRow.id == lead_id,
            or_(JobLeadRow.status.in_(statuses), abandoned(now)),
            *conditions,
        )
        .values(status=TAILORING, tailor_started_at=now)
        # SQLite returns naive datetimes, which the ORM cannot compare in Python.
        .execution_options(synchronize_session=False)
    ).rowcount
    return bool(claimed)


def release(
    session: Session,
    lead_id: int,
    claimed_at: datetime,
    status: str,
    *,
    reason: str | None = None,
    kit: tuple[str | None, str | None] | None = None,
) -> bool:
    """Record the result if the claim made at `claimed_at` still holds. False if it does not."""
    released = session.execute(
        update(JobLeadRow)
        .where(
            JobLeadRow.id == lead_id,
            JobLeadRow.status == TAILORING,
            JobLeadRow.tailor_started_at == claimed_at,
        )
        .values(status=status, tailor_started_at=None)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not released:
        return False
    lead = session.get(JobLeadRow, lead_id, populate_existing=True)
    if reason or kit:  # a newer result replaces any earlier rejection
        kept = re.split(rf"(?:^| \| ){REJECTED_NOTE}", lead.reason or "", maxsplit=1)[0]
        lead.reason = " | ".join(part for part in (kept, reason) if part) or None
    if kit:
        lead.resume_path, lead.cover_letter_path = kit
    return True
