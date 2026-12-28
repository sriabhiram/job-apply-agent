"""Archive the kit of a job you applied to, and delete kits that went stale.

A kit is a folder directly inside `output_dir`. Only such folders are ever zipped or deleted.
"""

import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.settings import Settings
from jobagent.status import APPLIED, EXPIRED, KIT_READY, LATER, NOTIFIED

ARCHIVE_DIR = "archive"
STALE_STATUSES = (KIT_READY, NOTIFIED, LATER)


def archive_path(settings: Settings) -> Path:
    return Path(settings.output_dir) / ARCHIVE_DIR


def kit_folder(lead: JobLeadRow, settings: Settings) -> Path | None:
    """The lead's kit folder, or None when it has none or it is not a safe one to remove."""
    if not lead.resume_path:
        return None
    output = Path(settings.output_dir).resolve()
    folder = Path(lead.resume_path).resolve().parent
    if folder.parent != output or folder.name == ARCHIVE_DIR:
        return None
    return folder


def forget_kit(lead: JobLeadRow) -> None:
    lead.resume_path = None
    lead.cover_letter_path = None


def archive_applied(
    session: Session, ids: list[int], settings: Settings, note: str | None = None
) -> list[str]:
    """Mark jobs applied, zip their kit folders into the archive and delete the folders.

    `note` (optional) is stored on every job marked applied. Returns one message per job.
    """
    messages = []
    for lead_id in ids:
        lead = session.get(JobLeadRow, lead_id)
        if lead is None:
            messages.append(f"#{lead_id}: no such job")
            continue
        if lead.status == APPLIED:
            messages.append(f"#{lead_id}: already marked applied")
            continue
        folder = kit_folder(lead, settings)
        outcome = "no kit folder"
        if folder is not None and folder.is_dir():
            try:
                archive_dir = archive_path(settings)
                archive_dir.mkdir(parents=True, exist_ok=True)
                zipped = shutil.make_archive(str(archive_dir / folder.name), "zip", folder)
                shutil.rmtree(folder)
                outcome = f"kit archived at {zipped}"
            except OSError as exc:
                messages.append(f"#{lead_id}: could not archive {folder}: {exc}. Not marked.")
                continue
        lead.status = APPLIED
        lead.applied_at = lead.acted_at = datetime.now(UTC)
        if note and note.strip():
            lead.user_note = note.strip()
        forget_kit(lead)
        session.commit()
        messages.append(f"#{lead_id} {lead.title} at {lead.company}: applied, {outcome}")
    return messages


def expire_stale(session: Session, settings: Settings, now: float | None = None) -> list[str]:
    """Delete the kits of jobs left alone for `kit_max_age_days` and mark those jobs expired.

    Returns one message per job, plus one about folders no job points to.
    """
    now = time.time() if now is None else now
    cutoff = now - settings.kit_max_age_days * 86400
    messages = []
    leads = session.scalars(
        select(JobLeadRow).where(
            JobLeadRow.status.in_(STALE_STATUSES), JobLeadRow.resume_path.is_not(None)
        )
    ).all()
    for lead in leads:
        loaded_path = lead.resume_path
        session.commit()
        # The dashboard may have acted on this job since the list was loaded.
        session.refresh(lead)
        if lead.status not in STALE_STATUSES or lead.resume_path != loaded_path:
            continue
        folder = kit_folder(lead, settings)
        resume = Path(lead.resume_path)
        if folder is None:
            continue
        if resume.exists() and resume.stat().st_mtime > cutoff:
            continue  # still fresh
        try:
            shutil.rmtree(folder, ignore_errors=False)
        except FileNotFoundError:
            pass  # already gone: just record it
        except OSError as exc:
            messages.append(f"#{lead.id}: could not delete {folder}: {exc}. Left as is.")
            continue
        note = f"kit deleted after {settings.kit_max_age_days} days"
        # Conditional: the job may have been marked applied while its folder was being deleted.
        expired = session.execute(
            update(JobLeadRow)
            .where(
                JobLeadRow.id == lead.id,
                JobLeadRow.status == lead.status,
                JobLeadRow.resume_path == loaded_path,
            )
            .values(
                status=EXPIRED,
                reason=f"{lead.reason or ''} | {note}".strip(" |"),
                resume_path=None,
                cover_letter_path=None,
            )
        ).rowcount
        session.commit()
        if not expired:
            continue
        messages.append(f"#{lead.id} {lead.title} at {lead.company}: expired, kit deleted")
    orphans = _unreferenced_folders(session, settings)
    if orphans:
        messages.append(f"{orphans} folders in {settings.output_dir} belong to no job; left alone")
    return messages


def _unreferenced_folders(session: Session, settings: Settings) -> int:
    output = Path(settings.output_dir)
    if not output.is_dir():
        return 0
    used = {
        folder
        for lead in session.scalars(select(JobLeadRow).where(JobLeadRow.resume_path.is_not(None)))
        if (folder := kit_folder(lead, settings))
    }
    return sum(
        1
        for child in output.iterdir()
        if child.is_dir() and child.name != ARCHIVE_DIR and child.resolve() not in used
    )
