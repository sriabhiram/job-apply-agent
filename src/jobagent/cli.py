import argparse
import secrets
import sys
from pathlib import Path

import httpx
import uvicorn
from google.genai import errors
from sqlalchemy import func, select, text

from jobagent.auth import NeonAuth
from jobagent.db.session import make_engine, session_scope
from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import evaluate_new
from jobagent.housekeeping import archive_applied, expire_stale
from jobagent.ingest.gmail import authorize, build_client
from jobagent.ingest.service import run_ingest
from jobagent.jd.linkedin_guest import LinkedInGuestClient
from jobagent.llm import LLMClient, LLMModelNotFound
from jobagent.llm_log import db_recorder
from jobagent.ondemand import web_llm_factory
from jobagent.profile import load_profile, read_resume
from jobagent.settings import get_settings
from jobagent.status import ERROR, KIT_READY, TAILOR_FAILED
from jobagent.storage import ObjectStore
from jobagent.tailor import tailor_matched
from jobagent.web.app import Dashboard, create_app
from jobagent.web.runner import LocalRunner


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
    """Ingest alert emails, score new jobs, then build tailored kits for the best matches."""
    settings = get_settings()
    _require_gemini_key(settings)  # fail fast, before the slow ingest
    profile = load_profile(settings)
    resume = read_resume(profile["resume_file"])
    code = _cmd_ingest()
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings, recorder=db_recorder(engine))
    try:
        with session_scope(engine) as session:
            matched = evaluate_new(session, profile, resume, llm)
        with session_scope(engine) as session:
            kits = tailor_matched(session, profile, resume, llm, settings)
    except errors.APIError as exc:  # not retryable: LLMClient handles the ones that are
        message = " ".join(str(exc.message).split()).rstrip(".")
        print(
            f"Gemini error ({exc.code}): {message}. "
            "Check GOOGLE_API_KEY / model names in settings.",
            file=sys.stderr,
        )
        return 1
    except LLMModelNotFound as exc:
        print(f"Gemini error: {exc}", file=sys.stderr)
        return 1
    _print_all(_cleanup(engine, settings))
    print(
        f"Done: {matched} newly matched, {kits} kits built. Gemini calls this run: {llm.calls}. "
        "See them with: uv run jobagent status"
    )
    return code


def _print_all(lines: list[str]) -> None:
    for line in lines:
        print(f"  {line}", flush=True)


def _cleanup(engine, settings) -> list[str]:
    with session_scope(engine) as session:
        return expire_stale(session, settings)


def _cmd_cleanup() -> int:
    settings = get_settings()
    _print_all(_cleanup(make_engine(settings.database_url), settings) or ["nothing to clean up"])
    return 0


def _cmd_applied(ids: list[int]) -> int:
    settings = get_settings()
    with session_scope(make_engine(settings.database_url)) as session:
        messages = archive_applied(session, ids, settings)
    _print_all(messages)
    return 0


def _cmd_web(port: int) -> int:
    """Serve the dashboard on this machine only."""
    settings = get_settings()
    _require_gemini_key(settings)

    def load_candidate() -> tuple[dict, str]:
        profile = load_profile(settings)
        return profile, read_resume(profile["resume_file"])

    load_candidate()  # fail at startup, not on the first Tailor click
    engine = make_engine(settings.database_url)
    dash = Dashboard(
        settings=settings,
        engine=engine,
        load_candidate=load_candidate,
        make_llm=web_llm_factory(settings, engine),
        runner=LocalRunner(Path(settings.run_log_dir)),
    )
    print(f"Dashboard: http://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
    uvicorn.run(create_app(dash), host="127.0.0.1", port=port)
    return 0


def _cmd_status() -> int:
    settings = get_settings()
    with session_scope(make_engine(settings.database_url)) as session:
        for status, count in session.execute(
            select(JobLeadRow.status, func.count()).group_by(JobLeadRow.status)
        ):
            print(f"{status:>13}: {count}")
        ready = session.scalars(
            select(JobLeadRow)
            .where(JobLeadRow.status == KIT_READY)
            .order_by(JobLeadRow.score.desc())
        )
        for lead in ready:
            print(f"  #{lead.id} [{lead.score}] {lead.title} at {lead.company}: {lead.reason}")
            print(f"       url: {lead.url}")
            print(f"       files: {lead.resume_path}")
        for status in (TAILOR_FAILED, ERROR):
            failed = session.scalars(
                select(JobLeadRow)
                .where(JobLeadRow.status == status)
                .order_by(JobLeadRow.score.desc())
            ).all()
            if failed:
                print(f"{status} (no kit built):")
            for lead in failed:
                print(f"  #{lead.id} {lead.title} at {lead.company}: {lead.reason}")
                print(f"       url: {lead.url}")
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
    # The browser-agent apply flow lives on in jobagent/apply.py but is intentionally not wired in.
    parser = argparse.ArgumentParser(prog="jobagent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ingest", help="read alert emails, store new leads, fetch LinkedIn JDs")
    sub.add_parser("gmail-auth", help="one-time interactive Gmail OAuth (run on your machine)")
    sub.add_parser(
        "daily",
        help="ingest alert emails, score new jobs and build tailored resumes and cover letters",
    )
    sub.add_parser("status", help="show counts per status and the jobs ready to apply to")
    applied = sub.add_parser(
        "applied", help="mark jobs as applied (ids from `status`) and archive their kits"
    )
    applied.add_argument("ids", nargs="+", type=int, metavar="id")
    sub.add_parser("cleanup", help="delete kits older than kit_max_age_days and expire their jobs")
    web = sub.add_parser("web", help="open the dashboard on http://127.0.0.1 (this machine only)")
    web.add_argument("--port", type=int, default=8000)
    sub.add_parser("check-services", help="test Neon Postgres, Auth and Object Storage end to end")
    args = parser.parse_args(argv)
    if args.command == "applied":
        return _cmd_applied(args.ids)
    if args.command == "web":
        return _cmd_web(args.port)
    commands = {
        "ingest": _cmd_ingest,
        "gmail-auth": _cmd_gmail_auth,
        "daily": _cmd_daily,
        "status": _cmd_status,
        "cleanup": _cmd_cleanup,
        "check-services": _cmd_check_services,
    }
    return commands[args.command]()


if __name__ == "__main__":
    raise SystemExit(main())
