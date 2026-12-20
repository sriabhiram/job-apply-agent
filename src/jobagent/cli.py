import argparse
import sys

from jobagent.db.session import make_engine, session_scope
from jobagent.ingest.gmail import authorize, build_client
from jobagent.ingest.service import run_ingest
from jobagent.jd.linkedin_guest import LinkedInGuestClient
from jobagent.settings import get_settings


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobagent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ingest", help="read alert emails, store new leads, fetch LinkedIn JDs")
    sub.add_parser("gmail-auth", help="one-time interactive Gmail OAuth (run on your machine)")
    args = parser.parse_args(argv)
    return {"ingest": _cmd_ingest, "gmail-auth": _cmd_gmail_auth}[args.command]()


if __name__ == "__main__":
    raise SystemExit(main())
