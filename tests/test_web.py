import re
import sys
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow
from jobagent.web.app import Dashboard, create_app
from jobagent.web.runner import LocalRunner
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead
from tests.test_tailor import BASE, good

HX = {"HX-Request": "true"}


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def settings(make_settings):
    return make_settings()


@pytest.fixture
def make_client(engine, settings, tmp_path):
    def make(**overrides):
        fields = dict(
            settings=settings,
            engine=engine,
            load_candidate=lambda: ({}, ""),
            make_llm=lambda budget: None,
            runner=LocalRunner(tmp_path / "logs"),
        )
        app = create_app(Dashboard(**{**fields, **overrides}))
        return TestClient(app, base_url="http://127.0.0.1")

    return make


@pytest.fixture
def client(make_client):
    return make_client()


def _add(engine, n, **kw):
    with Session(engine) as s:
        s.add(_lead(n, **{"id": n, "status": "matched", "score": 80, **kw}))
        s.commit()


def _get(engine, n):
    with Session(engine) as s:
        return s.get(JobLeadRow, n)


def _with_kit(engine, settings, n, **kw):
    folder = Path(settings.output_dir) / f"Acme_Engineer_{n}"
    folder.mkdir(parents=True)
    (folder / "resume.docx").write_bytes(b"resume")
    (folder / "cover_letter.docx").write_bytes(b"letter")
    _add(
        engine,
        n,
        **{
            "status": "kit_ready",
            "resume_path": str(folder / "resume.docx"),
            "cover_letter_path": str(folder / "cover_letter.docx"),
            **kw,
        },
    )
    return folder


def test_ready_tab_lists_matched_and_kit_jobs_best_score_first(engine, settings, client):
    _add(engine, 1, title="Role 1", score=70)
    _with_kit(engine, settings, 2, title="Role 2", score=90)
    _add(engine, 3, title="Role 3", status="applied")
    _add(engine, 4, title="Role 4", status="later")
    page = client.get("/").text
    assert page.index("Role 2") < page.index("Role 1")
    assert "Role 3" not in page and "Role 4" not in page
    assert "Ready (2)" in page and "Later (1)" in page and "Applied (1)" in page


@pytest.mark.parametrize("tab,title", [("later", "Role 4"), ("applied", "Role 3")])
def test_each_tab_shows_its_jobs(engine, client, tab, title):
    _add(engine, 1, title="Role 1")
    _add(engine, 3, title="Role 3", status="applied")
    _add(engine, 4, title="Role 4", status="later")
    page = client.get(f"/?tab={tab}").text
    assert title in page and "Role 1" not in page


def test_an_unknown_tab_shows_ready(engine, client):
    _add(engine, 1, title="Role 1")
    assert "Role 1" in client.get("/?tab=nonsense").text


def test_rows_show_reason_skills_and_the_posting_link(engine, client):
    _add(engine, 1, reason="Strong <b>fit</b>", matched_skills=["Python", "SQL"])
    page = client.get("/").text
    assert "Strong &lt;b&gt;fit&lt;/b&gt;" in page
    assert '<span class="skill">Python</span>' in page
    assert 'href="https://www.linkedin.com/jobs/view/1/"' in page and 'target="_blank"' in page


def test_only_web_links_are_rendered(engine, client):
    _add(engine, 1, url="javascript:alert(1)")
    assert "javascript:" not in client.get("/").text


def test_kit_files_download(engine, settings, client):
    _with_kit(engine, settings, 1)
    resume = client.get("/jobs/1/files/resume")
    assert resume.status_code == 200 and resume.content == b"resume"
    assert "Acme_Engineer_1_resume.docx" in resume.headers["content-disposition"]
    assert client.get("/jobs/1/files/cover_letter").content == b"letter"


@pytest.mark.parametrize(
    "url", ["/jobs/1/files/other", "/jobs/2/files/resume", "/jobs/9/files/resume"]
)
def test_missing_files_are_404(engine, settings, client, url):
    _with_kit(engine, settings, 1)
    _add(engine, 2)
    assert client.get(url).status_code == 404


def test_files_outside_the_output_dir_are_never_served(engine, settings, client, tmp_path):
    secret = tmp_path / "elsewhere" / "resume.docx"
    secret.parent.mkdir()
    secret.write_bytes(b"secret")
    _add(engine, 1, status="kit_ready", resume_path=str(secret))
    assert client.get("/jobs/1/files/resume").status_code == 404


def test_applied_archives_the_kit_and_keeps_the_note(engine, settings, client):
    folder = _with_kit(engine, settings, 1)
    page = client.post("/jobs/1/applied", data={"note": "referral"}, headers=HX).text
    assert 'id="job-1"' in page and "applied" in page
    lead = _get(engine, 1)
    assert lead.status == "applied" and lead.user_note == "referral"
    assert not folder.exists()
    with zipfile.ZipFile(Path(settings.output_dir) / "archive" / "Acme_Engineer_1.zip") as z:
        assert "resume.docx" in z.namelist()


def test_later_then_back_to_ready(engine, client):
    _add(engine, 1)
    assert "moved to Later" in client.post("/jobs/1/later", headers=HX).text
    assert _get(engine, 1).status == "later"
    assert "back in Ready" in client.post("/jobs/1/ready", headers=HX).text
    assert _get(engine, 1).status == "matched"


def test_dismiss_deletes_the_kit(engine, settings, client):
    folder = _with_kit(engine, settings, 1)
    assert "dismissed" in client.post("/jobs/1/dismiss", headers=HX).text
    assert _get(engine, 1).status == "dismissed" and not folder.exists()


def test_a_kit_that_cannot_be_deleted_is_reported_and_the_job_kept(
    engine, settings, client, monkeypatch
):
    folder = _with_kit(engine, settings, 1)

    def locked(path):
        raise PermissionError("folder is locked")

    monkeypatch.setattr("jobagent.actions.shutil.rmtree", locked)
    response = client.post("/jobs/1/dismiss", headers=HX)
    assert response.status_code == 200
    assert 'class="error"' in response.text and "folder is locked" in response.text
    assert _get(engine, 1).status == "kit_ready" and folder.exists()


def test_a_refused_action_shows_the_reason(engine, client):
    _add(engine, 1, status="applied")
    page = client.post("/jobs/1/later", headers=HX).text
    assert 'class="error"' in page and "not possible while the job is applied" in page


def test_actions_on_unknown_jobs_are_404(client):
    assert client.post("/jobs/99/later", headers=HX).status_code == 404


def test_posts_without_the_htmx_header_are_refused(engine, client):
    _add(engine, 1)
    assert client.post("/jobs/1/later").status_code == 403
    assert _get(engine, 1).status == "matched"


def test_action_buttons_follow_the_status(engine, client):
    _add(engine, 1)
    _add(engine, 2, status="later")
    ready = client.get("/").text
    assert 'hx-post="/jobs/1/later"' in ready and 'hx-post="/jobs/1/ready"' not in ready
    later = client.get("/?tab=later").text
    assert 'hx-post="/jobs/2/ready"' in later and 'hx-post="/jobs/2/later"' not in later


@pytest.mark.parametrize("status", ["dismissed", "tailoring"])
def test_a_stale_applied_click_is_refused(engine, settings, client, status):
    folder = _with_kit(engine, settings, 1, status=status)
    response = client.post("/jobs/1/applied", data={"note": "late"}, headers=HX)
    assert response.status_code == 200
    assert 'class="error"' in response.text
    assert f"not possible while the job is {status}" in response.text
    lead = _get(engine, 1)
    assert lead.status == status and lead.user_note is None
    assert lead.resume_path == str(folder / "resume.docx")
    assert lead.cover_letter_path == str(folder / "cover_letter.docx")
    assert folder.exists() and not (Path(settings.output_dir) / "archive").exists()


def test_applied_on_an_unknown_job_is_404(client):
    assert client.post("/jobs/99/applied", headers=HX).status_code == 404


def test_a_job_that_cannot_be_archived_is_shown_as_an_error(engine, settings, client, monkeypatch):
    folder = _with_kit(engine, settings, 1)

    def full(*args):
        raise OSError("disk is full")

    monkeypatch.setattr("jobagent.housekeeping.shutil.make_archive", full)
    page = client.post("/jobs/1/applied", headers=HX).text
    assert 'class="error"' in page and "disk is full" in page and "Not marked." in page
    assert _get(engine, 1).status == "kit_ready" and folder.exists()


def test_requests_for_another_host_are_rejected(engine, client):
    _add(engine, 1)
    evil = {"Host": "evil.example"}
    assert client.get("/", headers=evil).status_code == 400
    assert client.post("/jobs/1/later", headers={**HX, **evil}).status_code == 400
    assert _get(engine, 1).status == "matched"
    assert client.get("/", headers={"Host": "localhost:8000"}).status_code == 200


def test_a_malformed_posting_url_is_not_linked(engine, client):
    _add(engine, 1, title="Role 1", url="http://[x")
    response = client.get("/")
    assert response.status_code == 200 and "Role 1" in response.text
    assert "Open job" not in response.text


def test_the_cover_letter_link_needs_a_cover_letter(engine, settings, client):
    _with_kit(engine, settings, 1, cover_letter_path=None)
    page = client.get("/").text
    assert "/jobs/1/files/resume" in page and "/jobs/1/files/cover_letter" not in page


FAST_RUN = [sys.executable, "-c", "print('Step 1/3 ingest', flush=True); print('Done')"]
SLOW_RUN = [sys.executable, "-c", "import time; time.sleep(30)"]


@pytest.fixture
def tailoring_client(make_client):
    return make_client(
        load_candidate=lambda: (PROFILE, BASE),
        make_llm=lambda budget: FakeLLM(lambda p, s: good()),
    )


def test_tailor_builds_the_kit_and_shows_the_downloads(engine, tailoring_client):
    _add(engine, 1)
    page = tailoring_client.post("/jobs/1/tailor", headers=HX).text
    assert "kit ready" in page and 'href="/jobs/1/files/resume"' in page
    assert _get(engine, 1).status == "kit_ready"
    assert tailoring_client.get("/jobs/1/files/resume").status_code == 200


def test_a_refused_tailor_shows_why(engine, tailoring_client):
    _add(engine, 1, status="applied")
    page = tailoring_client.post("/jobs/1/tailor", headers=HX).text
    assert 'class="error"' in page and "cannot tailor a job that is applied" in page


def test_tailor_buttons_follow_the_status(engine, settings, client):
    _add(engine, 1)
    _add(engine, 2, status="tailor_failed", reason="tailoring rejected: x")
    _with_kit(engine, settings, 3)
    _add(engine, 4, status="tailoring")
    page = client.get("/").text
    assert 'hx-post="/jobs/1/tailor"' in page and ">Tailor<" in page
    assert 'hx-post="/jobs/2/tailor"' in page and ">Try again<" in page
    assert 'hx-post="/jobs/3/tailor"' not in page
    assert 'hx-post="/jobs/4/tailor"' in page and "Tailoring…" in page
    assert page.count(">Try again<") == 2


def test_run_now_starts_a_run_and_reports_progress(make_client, tmp_path):
    runner = LocalRunner(tmp_path / "runs", FAST_RUN)
    client = make_client(runner=runner)
    assert 'hx-post="/run"' in client.get("/").text
    assert '<span class="flash">started</span>' in client.post("/run", headers=HX).text
    deadline = time.monotonic() + 10
    while runner.status().running:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    panel = client.get("/run").text
    assert "Done" in panel and "Last run" in panel and "every 3s" not in panel


def test_run_now_is_refused_while_a_run_is_going(make_client, tmp_path):
    runner = LocalRunner(tmp_path / "runs", SLOW_RUN)
    client = make_client(runner=runner)
    try:
        client.post("/run", headers=HX)
        panel = client.post("/run", headers=HX).text
        assert "already in progress" in panel and 'hx-trigger="every 3s"' in panel
    finally:
        runner._process.terminate()
        runner._process.wait()


def test_a_stale_tailoring_job_can_be_tailored_again_from_the_row(engine, tailoring_client):
    stale = datetime.now(UTC) - timedelta(minutes=11)
    _add(engine, 1, status="tailoring", tailor_started_at=stale)
    assert 'hx-post="/jobs/1/tailor"' in tailoring_client.get("/").text
    assert "kit ready" in tailoring_client.post("/jobs/1/tailor", headers=HX).text
    assert _get(engine, 1).status == "kit_ready"


def test_tailor_on_an_unknown_job_is_404(tailoring_client):
    assert tailoring_client.post("/jobs/99/tailor", headers=HX).status_code == 404


def _run_to_the_end(make_client, tmp_path, script):
    runner = LocalRunner(tmp_path / "runs", [sys.executable, "-c", script])
    client = make_client(runner=runner)
    client.post("/run", headers=HX)
    runner._process.wait(timeout=10)
    return client.get("/run").text


def test_a_failed_run_shows_its_exit_code(make_client, tmp_path):
    panel = _run_to_the_end(make_client, tmp_path, "raise SystemExit(3)")
    assert "failed (exit 3)" in panel


def test_run_output_is_escaped(make_client, tmp_path):
    panel = _run_to_the_end(make_client, tmp_path, "print('<b>boom</b>')")
    assert "&lt;b&gt;boom&lt;/b&gt;" in panel and "<b>boom" not in panel


def test_a_run_that_cannot_start_is_reported_in_the_panel(make_client, tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    client = make_client(runner=LocalRunner(blocker / "runs", FAST_RUN))
    response = client.post("/run", headers=HX)
    assert response.status_code == 200 and 'id="run"' in response.text
    assert 'class="error"' in response.text and "could not start the run" in response.text


def test_each_tailor_request_reads_the_resume_again(engine, make_client):
    _add(engine, 1)
    _add(engine, 2)
    resumes = iter(["Ada Lovelace", BASE])
    client = make_client(
        load_candidate=lambda: (PROFILE, next(resumes)),
        make_llm=lambda budget: FakeLLM(lambda p, s: good()),
    )
    first = client.post("/jobs/1/tailor", headers=HX).text
    assert "fact check rejected" in first and "not in base resume" in first
    assert "kit ready" in client.post("/jobs/2/tailor", headers=HX).text


@pytest.mark.parametrize("error", [FileNotFoundError("resume.docx"), SystemExit("no profile")])
def test_an_unreadable_resume_is_shown_on_the_row(engine, make_client, error):
    def load():
        raise error

    _add(engine, 1)
    response = make_client(load_candidate=load).post("/jobs/1/tailor", headers=HX)
    assert response.status_code == 200 and 'class="error"' in response.text
    assert "could not read your profile or resume" in response.text
    assert _get(engine, 1).status == "matched"


def test_the_htmx_script_is_pinned_and_integrity_checked(client):
    page = client.get("/").text
    tag = re.search(r'<script src="https://unpkg\.com/[^>]*>', page)[0]
    assert "htmx.org@2.0.4" in tag
    assert 'integrity="sha384-' in tag and 'crossorigin="anonymous"' in tag


def test_failed_requests_are_shown_on_the_page(client):
    page = client.get("/").text
    assert 'id="htmx-error"' in page and "htmx:responseError" in page
