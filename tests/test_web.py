import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow
from jobagent.web.app import Dashboard, create_app
from jobagent.web.runner import LocalRunner
from tests.test_evaluate import _lead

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
            profile={},
            resume="",
            make_llm=lambda budget: None,
            runner=LocalRunner(tmp_path / "logs"),
        )
        return TestClient(create_app(Dashboard(**{**fields, **overrides})))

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
