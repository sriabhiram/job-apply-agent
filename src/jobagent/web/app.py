"""The dashboard: job lists, kit downloads and status buttons. Started by `jobagent web`."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from starlette.middleware.trustedhost import TrustedHostMiddleware

from jobagent.actions import LATER_FROM, ActionRefused, back_to_ready, dismiss, mark_later
from jobagent.db.session import session_scope
from jobagent.db.tables import JobLeadRow
from jobagent.housekeeping import archive_applied, kit_folder
from jobagent.llm import LLMClient
from jobagent.ondemand import tailor_one
from jobagent.settings import Settings
from jobagent.status import (
    APPLIED,
    DISMISSED,
    KIT_READY,
    LATER,
    MATCHED,
    NOTIFIED,
    TAILOR_FAILED,
    TAILORING,
)
from jobagent.web.runner import LocalRunner, RunRefused, RunStatus

TABS = {
    "ready": ("Ready", (MATCHED, TAILORING, TAILOR_FAILED, KIT_READY, NOTIFIED)),
    "later": ("Later", (LATER,)),
    "applied": ("Applied", (APPLIED,)),
    "dismissed": ("Dismissed", (DISMISSED,)),
}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
KIT_FILES = ("resume", "cover_letter")

APPLY_FROM = (*LATER_FROM, LATER)


def _is_web_url(url: str | None) -> bool:
    try:
        return urlsplit(url or "").scheme in ("http", "https")
    except ValueError:  # e.g. an unclosed IPv6 bracket in a scraped URL
        return False


TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["web_url"] = _is_web_url
TEMPLATES.env.filters["clock"] = lambda ts: time.strftime("%d %b %H:%M", time.localtime(ts))
TEMPLATES.env.globals["READY_ACTIONS"] = LATER_FROM
TEMPLATES.env.globals["LATER"] = LATER


@dataclass
class Dashboard:
    settings: Settings
    engine: Engine
    # Called for every Tailor request: the base resume may be edited while the dashboard runs.
    load_candidate: Callable[[], tuple[dict, str]]
    make_llm: Callable[[int], LLMClient]
    runner: LocalRunner


def create_app(dash: Dashboard) -> FastAPI:
    app = FastAPI(title="Job Apply Agent")

    @app.middleware("http")
    async def posts_come_from_the_page(request: Request, call_next):
        # Cross-site forms cannot set this header, so another site cannot press our buttons.
        if request.method == "POST" and request.headers.get("HX-Request") != "true":
            return PlainTextResponse("Use the dashboard page.", status_code=403)
        return await call_next(request)

    # A DNS-rebinding page is same-origin with us and can send any header except Host.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    def row(request: Request, lead_id: int, message: str, error: bool = False, expect=None):
        with session_scope(dash.engine) as session:
            lead = session.get(JobLeadRow, lead_id)
            if lead is None:
                raise HTTPException(404, "no such job")
            if expect is not None:
                error = lead.status != expect
            return TEMPLATES.TemplateResponse(
                request, "_row.html", {"lead": lead, "message": message, "error": error}
            )

    def refused(request: Request, lead_id: int, exc: ActionRefused):
        if "no such job" in str(exc):
            raise HTTPException(404, "no such job") from exc
        return row(request, lead_id, str(exc), error=True)

    def act(request: Request, lead_id: int, action: Callable[[Session], object], done: str):
        try:
            with session_scope(dash.engine) as session:
                action(session)
        except ActionRefused as exc:
            return refused(request, lead_id, exc)
        except OSError as exc:  # dismiss could not delete the kit; the status is unchanged
            return row(request, lead_id, f"#{lead_id}: could not delete the kit: {exc}", error=True)
        return row(request, lead_id, done)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, tab: str = "ready"):
        if tab not in TABS:
            tab = "ready"
        with session_scope(dash.engine) as session:
            counts = dict(
                session.execute(
                    select(JobLeadRow.status, func.count()).group_by(JobLeadRow.status)
                ).all()
            )
            leads = session.scalars(
                select(JobLeadRow)
                .where(JobLeadRow.status.in_(TABS[tab][1]))
                .order_by(JobLeadRow.score.desc().nulls_last(), JobLeadRow.id)
            ).all()
        tabs = [
            (key, label, sum(counts.get(status, 0) for status in statuses))
            for key, (label, statuses) in TABS.items()
        ]
        context = {"tabs": tabs, "tab": tab, "leads": leads}
        context |= {"run": dash.runner.status(), "message": ""}
        return TEMPLATES.TemplateResponse(request, "index.html", context)

    @app.get("/jobs/{lead_id}/files/{kind}")
    def download(lead_id: int, kind: str):
        if kind not in KIT_FILES:
            raise HTTPException(404, "no such file")
        with session_scope(dash.engine) as session:
            lead = session.get(JobLeadRow, lead_id)
            folder = kit_folder(lead, dash.settings) if lead else None
            path = getattr(lead, f"{kind}_path") if lead else None
        if folder is None or not path:
            raise HTTPException(404, "no such file")
        file = Path(path).resolve()
        if file.parent != folder or not file.is_file():
            raise HTTPException(404, "no such file")
        return FileResponse(file, media_type=DOCX, filename=f"{folder.name}_{kind}.docx")

    @app.post("/jobs/{lead_id}/applied", response_class=HTMLResponse)
    def applied(request: Request, lead_id: int, note: Annotated[str, Form()] = ""):
        try:
            with session_scope(dash.engine) as session:
                lead = session.get(JobLeadRow, lead_id)
                if lead is None:
                    raise ActionRefused(f"#{lead_id}: no such job")
                # archive_applied takes any status (the CLI relies on that); a stale page must not.
                if lead.status not in APPLY_FROM:
                    raise ActionRefused(f"#{lead_id}: not possible while the job is {lead.status}")
                message = archive_applied(session, [lead_id], dash.settings, note=note)[0]
        except ActionRefused as exc:
            return refused(request, lead_id, exc)
        return row(request, lead_id, message, expect=APPLIED)

    @app.post("/jobs/{lead_id}/later", response_class=HTMLResponse)
    def later(request: Request, lead_id: int):
        return act(request, lead_id, lambda s: mark_later(s, lead_id), "moved to Later")

    @app.post("/jobs/{lead_id}/ready", response_class=HTMLResponse)
    def ready(request: Request, lead_id: int):
        return act(request, lead_id, lambda s: back_to_ready(s, lead_id), "back in Ready")

    @app.post("/jobs/{lead_id}/dismiss", response_class=HTMLResponse)
    def dismissed(request: Request, lead_id: int):
        return act(request, lead_id, lambda s: dismiss(s, lead_id, dash.settings), "dismissed")

    def run_panel(request: Request, run: RunStatus, message: str = "", error: bool = False):
        context = {"run": run, "message": message, "error": error}
        return TEMPLATES.TemplateResponse(request, "_run.html", context)

    @app.post("/jobs/{lead_id}/tailor", response_class=HTMLResponse)
    def tailor(request: Request, lead_id: int):
        try:
            profile, resume = dash.load_candidate()
        except (Exception, SystemExit) as exc:  # load_profile exits when the file is missing
            message = f"could not read your profile or resume: {exc}"
            return row(request, lead_id, message, error=True)
        outcome = tailor_one(dash.engine, lead_id, profile, resume, dash.settings, dash.make_llm)
        return row(request, lead_id, outcome.message, error=not outcome.ok)

    @app.get("/run", response_class=HTMLResponse)
    def run_status(request: Request):
        return run_panel(request, dash.runner.status())

    @app.post("/run", response_class=HTMLResponse)
    def run_now(request: Request):
        try:
            return run_panel(request, dash.runner.start(), "started")
        except RunRefused as exc:
            return run_panel(request, dash.runner.status(), str(exc))
        except OSError as exc:  # e.g. the log folder cannot be written
            message = f"could not start the run: {exc}"
            return run_panel(request, dash.runner.status(), message, error=True)

    return app
