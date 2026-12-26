import argparse
import asyncio
import secrets
import sys

import httpx
from sqlalchemy import func, select, text

from jobagent.apply import apply_ready
from jobagent.auth import NeonAuth
from jobagent.db.session import make_engine, session_scope
from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import evaluate_new
from jobagent.ingest.gmail import authorize, build_client
from jobagent.ingest.service import run_ingest
from jobagent.jd.linkedin_guest import LinkedInGuestClient
from jobagent.llm import LLMClient
from jobagent.profile import load_profile, read_resume
from jobagent.settings import get_settings
from jobagent.storage import ObjectStore


def _cmd_ingest() -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    gmail = build_client(settings.gmail_token_file)
    guest = LinkedInGuestClient(min_interval=settings.linkedin_min_interval_seconds)
    with session_scope(engine) as session:
        run = run_ingest(
            session,
            gmail,
            guest,
            label=settings.gmail_label,
            first_run_lookback_days=settings.first_run_lookback_days,
        )
        print(
            f"run {run.id} {run.status}: emails={run.emails_scanned} found={run.leads_found} "
            f"new={run.leads_new} duplicate={run.leads_duplicate} jds={run.jds_fetched} "
            f"errors={len(run.errors)}"
        )
        for error in run.errors:
            print(f"  - {error}", file=sys.stderr)
        return 0 if run.status == "succeeded" else 1


def _cmd_gmail_auth() -> int:
    settings = get_settings()
    authorize(settings.gmail_credentials_file, settings.gmail_token_file)
    print(f"Saved Gmail token to {settings.gmail_token_file}")
    return 0


def _require_gemini_key(settings) -> None:
    if not settings.google_api_key:
        raise SystemExit("GOOGLE_API_KEY is not set. Add it to .env (or app.env) and retry.")


def _cmd_daily() -> int:
    """Ingest alert emails, then score the new jobs. Tailoring happens later, in `apply`."""
    settings = get_settings()
    _require_gemini_key(settings)  # fail fast, before the slow ingest
    code = _cmd_ingest()
    profile = load_profile(settings)
    resume = read_resume(profile["resume_file"])
    llm = LLMClient(settings)
    with session_scope(make_engine(settings.database_url)) as session:
        ready = evaluate_new(session, profile, resume, llm)
    print(
        f"Done: {ready} newly ready jobs. Gemini calls this run: {llm.calls}. "
        "Next: uv run jobagent apply"
    )
    return code


def _cmd_apply(limit: int) -> int:
    settings = get_settings()
    _require_gemini_key(settings)
    profile = load_profile(settings)
    resume = read_resume(profile["resume_file"])
    with session_scope(make_engine(settings.database_url)) as session:
        asyncio.run(apply_ready(session, profile, resume, settings, limit))
    return 0


def _cmd_status() -> int:
    settings = get_settings()
    with session_scope(make_engine(settings.database_url)) as session:
        for status, count in session.execute(
            select(JobLeadRow.status, func.count()).group_by(JobLeadRow.status)
        ):
            print(f"{status:>8}: {count}")
        ready = session.scalars(
            select(JobLeadRow).where(JobLeadRow.status == "ready").order_by(JobLeadRow.score.desc())
        )
        for lead in ready:
            print(f"  [{lead.score}] {lead.title} at {lead.company}: {lead.reason}")
    return 0


def _cmd_check_services() -> int:
    """End-to-end check of every Neon service the app uses. Cleans up after itself."""
    settings = get_settings()
    failures = 0

    def report(name: str, ok: bool, detail: str) -> None:
        nonlocal failures
        failures += 0 if ok else 1
        print(f"[{'ok' if ok else 'FAIL'}] {name}: {detail}")

    engine = make_engine(settings.database_url)
    try:
        with session_scope(engine) as session:
            host = session.execute(text("select inet_server_addr() is not null")).scalar()
            tables = session.execute(
                text("select count(*) from information_schema.tables where table_name='job_leads'")
            ).scalar()
        report("postgres", True, f"query ok; job_leads table present={bool(tables)} ({host})")
    except Exception as exc:
        report("postgres", False, repr(exc))

    try:
        store = ObjectStore(settings)
        key = f"healthcheck/{secrets.token_hex(8)}.txt"
        payload = b"jobagent object storage check"
        store.put(key, payload, "text/plain")
        got = store.get(key)
        url = store.presigned_url(key, 60)
        via_url = httpx.get(url, timeout=15.0).content
        listed = key in store.list_keys("healthcheck/")
        store.delete(key)
        ok = got == payload and via_url == payload and listed and not store.exists(key)
        report("object-storage", ok, f"put/get/presign/list/delete on bucket '{store.bucket}'")
    except Exception as exc:
        report("object-storage", False, repr(exc))

    email = f"check-{secrets.token_hex(6)}@example.com"
    password = secrets.token_urlsafe(18)
    try:
        auth = NeonAuth(settings)
        created = auth.sign_up_email(email, password, "jobagent check")
        user, cookies = auth.sign_in_email(email, password)
        session_user = auth.get_session(cookies)
        verified = auth.verify_token(auth.get_token(cookies))
        ok = created.id == user.id == verified.id and session_user is not None
        report("auth", ok, f"sign-up, sign-in, session, JWT verified for user {verified.id}")
        try:
            auth.verify_token("not.a.jwt")
            report("auth", False, "bad token was accepted")
        except Exception:
            report("auth", True, "invalid token rejected")
    except Exception as exc:
        report("auth", False, repr(exc))
    finally:
        # Remove the throwaway user (sessions/accounts cascade).
        try:
            with session_scope(engine) as session:
                session.execute(text('delete from neon_auth."user" where email = :e'), {"e": email})
        except Exception as exc:
            print(f"warning: could not remove check user {email}: {exc!r}", file=sys.stderr)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobagent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ingest", help="read alert emails, store new leads, fetch LinkedIn JDs")
    sub.add_parser("gmail-auth", help="one-time interactive Gmail OAuth (run on your machine)")
    sub.add_parser("daily", help="ingest alert emails and score new jobs (run this once a day)")
    apply_parser = sub.add_parser("apply", help="fill ready applications; you review and submit")
    apply_parser.add_argument("--limit", type=int, default=5, help="max applications per session")
    sub.add_parser("status", help="show counts per status and the jobs ready to apply to")
    sub.add_parser("check-services", help="test Neon Postgres, Auth and Object Storage end to end")
    args = parser.parse_args(argv)
    commands = {
        "ingest": _cmd_ingest,
        "gmail-auth": _cmd_gmail_auth,
        "daily": _cmd_daily,
        "status": _cmd_status,
        "check-services": _cmd_check_services,
    }
    if args.command == "apply":
        return _cmd_apply(args.limit)
    return commands[args.command]()


if __name__ == "__main__":
    raise SystemExit(main())
