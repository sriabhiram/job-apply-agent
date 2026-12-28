import importlib

import pytest
from google.genai import errors
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from jobagent import cli
from jobagent.cli import main
from jobagent.db.tables import Base, JobLeadRow
from jobagent.llm import LLMModelNotFound


def test_apply_command_is_no_longer_available(capsys):
    with pytest.raises(SystemExit) as info:
        main(["apply"])
    assert info.value.code == 2  # argparse: invalid choice
    assert "invalid choice" in capsys.readouterr().err


def test_apply_module_is_kept_but_not_wired_into_the_cli():
    import jobagent.cli

    assert not hasattr(jobagent.cli, "apply_ready")
    assert callable(importlib.import_module("jobagent.apply").apply_ready)


@pytest.fixture
def offline_daily(monkeypatch, make_settings):
    """`daily` with ingest, the profile and both Gemini steps replaced."""
    settings = make_settings()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "_cmd_ingest", lambda: 0)
    monkeypatch.setattr(cli, "load_profile", lambda _settings: {"resume_file": "resume.md"})
    monkeypatch.setattr(cli, "read_resume", lambda _path: "resume")
    monkeypatch.setattr(cli, "evaluate_new", lambda *args: 2)
    monkeypatch.setattr(cli, "_cleanup", lambda *args: [])
    # raising=False: these names are what `daily` is expected to import.
    monkeypatch.setattr(cli, "tailor_matched", lambda *args: 1, raising=False)


def test_daily_scores_then_tailors_and_logs_llm_calls(offline_daily, monkeypatch, capsys):
    seen = []

    def tailor(session, profile, resume, llm, settings):
        seen.append(llm._recorder)
        return 1

    monkeypatch.setattr(cli, "tailor_matched", tailor, raising=False)

    assert main(["daily"]) == 0
    assert seen and seen[0] is not None
    out = capsys.readouterr().out
    assert "2 newly matched, 1 kits built" in out
    assert "apply" not in out


def test_daily_ends_with_the_cleanup_of_stale_kits(offline_daily, monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "_cleanup", lambda *args: ["#7 Engineer at Acme: expired, kit deleted"]
    )
    assert main(["daily"]) == 0
    assert "#7 Engineer at Acme: expired" in capsys.readouterr().out


@pytest.mark.parametrize("step", ["evaluate_new", "tailor_matched"])
def test_daily_reports_a_gemini_api_error_without_a_traceback(
    offline_daily, monkeypatch, capsys, step
):
    def bad_key(*args):
        raise errors.ClientError(401, {"error": {"message": "API key not valid."}})

    monkeypatch.setattr(cli, step, bad_key, raising=False)

    assert main(["daily"]) == 1
    assert capsys.readouterr().err == (
        "Gemini error (401): API key not valid. Check GOOGLE_API_KEY / model names in settings.\n"
    )


@pytest.mark.parametrize("step", ["evaluate_new", "tailor_matched"])
def test_daily_reports_missing_models_without_a_traceback(offline_daily, monkeypatch, capsys, step):
    def missing(*args):
        raise LLMModelNotFound("no model found: m1. Check JOBAGENT_GEMINI_MODELS.")

    monkeypatch.setattr(cli, step, missing)

    assert main(["daily"]) == 1
    assert capsys.readouterr().err == (
        "Gemini error: no model found: m1. Check JOBAGENT_GEMINI_MODELS.\n"
    )


@pytest.mark.parametrize("broken", ["load_profile", "read_resume"])
def test_daily_fails_before_ingest_when_profile_or_resume_is_missing(
    offline_daily, monkeypatch, broken
):
    ingested = []

    def missing(*args):
        raise FileNotFoundError("profile.yaml")

    monkeypatch.setattr(cli, "_cmd_ingest", lambda: ingested.append(1) or 0)
    monkeypatch.setattr(cli, broken, missing)

    with pytest.raises(FileNotFoundError):
        main(["daily"])
    assert ingested == []


def test_status_lists_kit_ready_jobs_with_their_files(monkeypatch, make_settings, tmp_path, capsys):
    engine = create_engine(f"sqlite:///{tmp_path / 'status.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for n, status in enumerate(["kit_ready", "tailor_failed", "error"], 1):
            session.add(
                JobLeadRow(
                    source="linkedin",
                    url=f"https://example.com/{n}",
                    dedupe_key=str(n),
                    title=f"Engineer {n}",
                    company="Acme",
                    status=status,
                    score=80,
                    reason="fits",
                    resume_path=f"output/{n}/resume.docx",
                )
            )
        session.commit()
    settings = make_settings()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "make_engine", lambda _url: engine)

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "    kit_ready: 1" in out
    assert "[80] Engineer 1 at Acme: fits" in out
    assert "files: output/1/resume.docx" in out
    assert "url: https://example.com/1" in out
    failed = out.split("tailor_failed (no kit built):")[1]
    assert "Engineer 2 at Acme: fits" in failed
    assert "url: https://example.com/2" in failed
    assert "Engineer 1" not in failed
    failed, errored = failed.split("error (no kit built):")
    assert "Engineer 3" not in failed
    assert "Engineer 3 at Acme: fits" in errored
    assert "url: https://example.com/3" in errored
    assert "Engineer 2" not in errored


def test_web_serves_on_localhost_only(monkeypatch, make_settings):
    import uvicorn

    settings = make_settings()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "load_profile", lambda _settings: {"resume_file": "resume.md"})
    monkeypatch.setattr(cli, "read_resume", lambda _path: "resume")
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port: seen.update(host=host, port=port))
    assert main(["web", "--port", "8123"]) == 0
    assert seen == {"host": "127.0.0.1", "port": 8123}


def test_web_reads_the_resume_for_each_tailor_request(monkeypatch, make_settings):
    import uvicorn

    settings = make_settings()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "load_profile", lambda _settings: {"resume_file": "resume.md"})
    text = ["old resume"]
    monkeypatch.setattr(cli, "read_resume", lambda _path: text[0])
    built = []
    monkeypatch.setattr(cli, "create_app", built.append)
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port: None)
    assert main(["web"]) == 0
    text[0] = "edited resume"
    assert built[0].load_candidate() == ({"resume_file": "resume.md"}, "edited resume")
