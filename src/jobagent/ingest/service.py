"""Daily ingest: alert emails -> leads (deduped) -> LinkedIn job descriptions."""

from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy.orm import Session

from jobagent.db.repo import LeadRepo, RunRepo
from jobagent.db.tables import RunRow
from jobagent.ingest.gmail import EmailSource
from jobagent.ingest.parsers import parse_email
from jobagent.jd.linkedin_guest import FetchError, GuestJob

# Re-scan a day of overlap so late-arriving emails are not missed. Dedupe makes this safe.
OVERLAP = timedelta(days=1)
# Stop fetching JDs after this many consecutive failures (likely rate-limited).
MAX_CONSECUTIVE_FETCH_FAILURES = 3


class JobDescriptionSource(Protocol):
    def fetch(self, job_id: str) -> GuestJob | None: ...


def build_query(label: str, since: datetime) -> str:
    return f"label:{label} after:{int(since.timestamp())}"


def run_ingest(
    session: Session,
    emails: EmailSource,
    jd_source: JobDescriptionSource,
    *,
    label: str,
    first_run_lookback_days: int,
    now: datetime | None = None,
) -> RunRow:
    now = now or datetime.now(UTC)
    runs = RunRepo(session)
    leads = LeadRepo(session)

    last = runs.last_success_start()
    since = (last - OVERLAP) if last else now - timedelta(days=first_run_lookback_days)
    run = runs.start()
    session.commit()  # record the run, and hold no transaction open during the Gmail fetch
    errors: list[str] = []
    try:
        _ingest_emails(session, run, leads, emails, build_query(label, since), errors)
        session.commit()  # keep new leads even if the JD stage fails
        _fetch_descriptions(session, run, leads, jd_source, errors)
        runs.finish(run, "succeeded")
    except KeyboardInterrupt:
        session.rollback()
        run.errors = [*errors, "interrupted by user"]
        runs.finish(run, "interrupted")
        session.commit()
        raise
    except Exception as exc:  # noqa: BLE001 - a run must always be recorded
        session.rollback()
        errors.append(f"run aborted: {exc!r}")
        runs.finish(run, "failed")
    run.errors = errors
    session.commit()
    return run


def _ingest_emails(
    session: Session,
    run: RunRow,
    leads: LeadRepo,
    emails: EmailSource,
    query: str,
    errors: list[str],
) -> None:
    print(f"Step 1/2 ingest: scanning Gmail ({query})", flush=True)
    for email in emails.fetch(query):
        run.emails_scanned += 1
        try:
            found = parse_email(email.sender, email.html, email.id)
        except Exception as exc:  # noqa: BLE001 - one bad email must not stop the run
            errors.append(f"parse failed for email {email.id}: {exc!r}")
            continue
        for lead in found:
            run.leads_found += 1
            _, outcome = leads.add_lead(lead)
            if outcome == "new":
                run.leads_new += 1
            else:
                run.leads_duplicate += 1
    print(
        f"Parsed {run.emails_scanned} emails: {run.leads_found} job links, "
        f"{run.leads_new} new, {run.leads_duplicate} already seen",
        flush=True,
    )


def _fetch_descriptions(
    session: Session,
    run: RunRow,
    leads: LeadRepo,
    jd_source: JobDescriptionSource,
    errors: list[str],
) -> None:
    failures = 0
    pending = leads.leads_missing_jd("linkedin")
    print(f"Fetching {len(pending)} LinkedIn job descriptions (throttled, one every few seconds)")
    for number, lead in enumerate(pending, 1):
        print(f"  [{number}/{len(pending)}] {lead.title or lead.external_job_id}", flush=True)
        if not lead.external_job_id:
            leads.set_jd(lead, "unavailable")
            continue
        session.commit()  # never hold a transaction open during the (slow, throttled) fetch
        try:
            job = jd_source.fetch(lead.external_job_id)
        except FetchError as exc:
            failures += 1
            errors.append(f"JD fetch failed for {lead.external_job_id}: {exc}")
            if failures >= MAX_CONSECUTIVE_FETCH_FAILURES:
                errors.append("too many consecutive JD fetch failures; stopping JD stage")
                break
            continue
        failures = 0
        if job is None:
            leads.set_jd(lead, "unavailable")
        else:
            leads.set_jd(lead, "fetched", job.description)
            leads.fill_missing_details(lead, title=job.title, company=job.company)
            run.jds_fetched += 1
        session.commit()
