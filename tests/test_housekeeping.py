import os
import shutil
import time
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent import cli
from jobagent.cli import main
from jobagent.db.tables import Base, JobLeadRow
from jobagent.housekeeping import archive_applied, expire_stale


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        yield s


@pytest.fixture
def settings(make_settings):
    return make_settings(kit_max_age_days=14)


def _kit(settings, session, n, status="kit_ready", age_days=0, name=None):
    """A lead with a kit folder `age_days` old."""
    folder = Path(settings.output_dir) / (name or f"Acme_Engineer_{n}")
    folder.mkdir(parents=True)
    (folder / "resume.docx").write_text("resume")
    (folder / "cover_letter.docx").write_text("letter")
    old = time.time() - age_days * 86400
    os.utime(folder / "resume.docx", (old, old))
    lead = JobLeadRow(
        id=n,
        source="linkedin",
        url=f"https://example.com/{n}",
        dedupe_key=str(n),
        title="Engineer",
        company="Acme",
        status=status,
        resume_path=str(folder / "resume.docx"),
        cover_letter_path=str(folder / "cover_letter.docx"),
    )
    session.add(lead)
    session.commit()
    return lead, folder


# ------------------------------------------------------------ applied


def test_applied_zips_the_kit_deletes_the_folder_and_records_it(session, settings):
    lead, folder = _kit(settings, session, 5)
    (folder / "apply_link.url").write_text("link")

    messages = archive_applied(session, [5], settings)

    assert not folder.exists()
    zipped = Path(settings.output_dir) / "archive" / "Acme_Engineer_5.zip"
    with zipfile.ZipFile(zipped) as z:
        assert sorted(z.namelist()) == ["apply_link.url", "cover_letter.docx", "resume.docx"]
    assert lead.status == "applied" and lead.applied_at is not None
    assert lead.resume_path is None and lead.cover_letter_path is None
    assert "applied, kit archived at" in messages[0]


def test_applied_without_a_kit_still_marks_the_job(session, settings):
    lead = JobLeadRow(id=3, source="linkedin", url="u", dedupe_key="3", status="matched")
    session.add(lead)
    session.commit()
    assert "no kit folder" in archive_applied(session, [3], settings)[0]
    assert lead.status == "applied"


def test_applied_reports_unknown_and_already_applied_jobs(session, settings):
    lead, folder = _kit(settings, session, 1, status="applied")
    messages = archive_applied(session, [1, 99], settings)
    assert messages == ["#1: already marked applied", "#99: no such job"]
    assert folder.exists()  # untouched


def test_applied_handles_several_ids(session, settings):
    _kit(settings, session, 1)
    _kit(settings, session, 2)
    archive_applied(session, [1, 2], settings)
    assert sorted(p.name for p in (Path(settings.output_dir) / "archive").iterdir()) == [
        "Acme_Engineer_1.zip",
        "Acme_Engineer_2.zip",
    ]


def test_applied_never_touches_a_folder_outside_the_output_dir(session, settings, tmp_path):
    lead, _ = _kit(settings, session, 4)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "resume.docx").write_text("precious")
    lead.resume_path = str(elsewhere / "resume.docx")

    assert "no kit folder" in archive_applied(session, [4], settings)[0]
    assert (elsewhere / "resume.docx").exists()


def test_applied_leaves_the_job_unmarked_when_archiving_fails(session, settings, monkeypatch):
    lead, folder = _kit(settings, session, 6)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("jobagent.housekeeping.shutil.make_archive", boom)
    assert "Not marked" in archive_applied(session, [6], settings)[0]
    assert lead.status == "kit_ready" and folder.exists()


# ------------------------------------------------------------ cleanup


def test_stale_kits_are_deleted_and_their_jobs_expire(session, settings):
    lead, folder = _kit(settings, session, 1, age_days=15)
    messages = expire_stale(session, settings)
    assert not folder.exists()
    assert lead.status == "expired" and lead.resume_path is None
    assert "kit deleted after 14 days" in lead.reason
    assert messages == ["#1 Engineer at Acme: expired, kit deleted"]


@pytest.mark.parametrize("status", ["kit_ready", "notified", "later"])
def test_every_unacted_status_goes_stale(session, settings, status):
    lead, folder = _kit(settings, session, 1, status=status, age_days=20)
    expire_stale(session, settings)
    assert lead.status == "expired" and not folder.exists()


def test_fresh_applied_and_archived_kits_are_kept(session, settings):
    fresh, fresh_dir = _kit(settings, session, 1, age_days=13)
    applied, applied_dir = _kit(settings, session, 2, status="applied", age_days=40)
    archive = Path(settings.output_dir) / "archive"
    archive.mkdir()
    (archive / "old.zip").write_text("zip")

    assert expire_stale(session, settings) == []
    assert fresh.status == "kit_ready" and fresh_dir.exists()
    assert applied.status == "applied" and applied_dir.exists()
    assert (archive / "old.zip").exists()


def test_a_kit_whose_folder_was_deleted_by_hand_is_expired(session, settings):
    lead, folder = _kit(settings, session, 1)
    shutil.rmtree(folder)
    expire_stale(session, settings)
    assert lead.status == "expired" and lead.resume_path is None


def test_one_undeletable_folder_does_not_stop_the_rest(session, settings, monkeypatch):
    stuck, stuck_dir = _kit(settings, session, 1, age_days=30)
    other, other_dir = _kit(settings, session, 2, age_days=30)
    real = __import__("shutil").rmtree

    def flaky(path, *args, **kwargs):
        if Path(path) == stuck_dir.resolve():
            raise PermissionError("locked")
        real(path, *args, **kwargs)

    monkeypatch.setattr("jobagent.housekeeping.shutil.rmtree", flaky)
    messages = expire_stale(session, settings)
    assert stuck.status == "kit_ready" and stuck_dir.exists()
    assert other.status == "expired" and not other_dir.exists()
    assert any("could not delete" in m for m in messages)


def test_cleanup_refuses_paths_outside_the_output_dir(session, settings, tmp_path):
    lead, _ = _kit(settings, session, 1, age_days=30)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "resume.docx").write_text("precious")
    lead.resume_path = str(elsewhere / "resume.docx")
    expire_stale(session, settings)
    assert (elsewhere / "resume.docx").exists() and lead.status == "kit_ready"


def test_folders_of_no_job_are_left_alone_and_counted(session, settings):
    (Path(settings.output_dir) / "mystery").mkdir(parents=True)
    messages = expire_stale(session, settings)
    assert messages == [f"1 folders in {settings.output_dir} belong to no job; left alone"]
    assert (Path(settings.output_dir) / "mystery").exists()


@pytest.fixture
def file_session(tmp_path):
    """A file-backed database, so a second session gets a connection of its own."""
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        yield s
    engine.dispose()


@pytest.mark.parametrize(
    "applied_during,applied_id",
    [
        (1, 2),  # before cleanup reaches the job
        (1, 1),  # while cleanup is deleting that job's own folder
    ],
)
def test_cleanup_never_expires_a_job_applied_while_it_runs(
    file_session, settings, monkeypatch, applied_during, applied_id
):
    folders = {n: _kit(settings, file_session, n, age_days=30)[1] for n in (1, 2)}
    real = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        monkeypatch.setattr("jobagent.housekeeping.shutil.rmtree", real)
        if Path(path) == folders[applied_during].resolve():
            with Session(file_session.get_bind()) as dashboard:
                archive_applied(dashboard, [applied_id], settings)
        real(path, *args, **kwargs)
        monkeypatch.setattr("jobagent.housekeeping.shutil.rmtree", rmtree)

    monkeypatch.setattr("jobagent.housekeeping.shutil.rmtree", rmtree)
    messages = expire_stale(file_session, settings)

    file_session.expire_all()
    other_id = 3 - applied_id
    assert file_session.get(JobLeadRow, applied_id).status == "applied"
    assert file_session.get(JobLeadRow, other_id).status == "expired"
    assert messages == [f"#{other_id} Engineer at Acme: expired, kit deleted"]


# ------------------------------------------------------------ cli


@pytest.fixture
def cli_db(monkeypatch, settings, session):
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "make_engine", lambda _url: session.get_bind())


def test_cli_applied_and_cleanup(cli_db, session, settings, capsys):
    _, folder = _kit(settings, session, 1)
    _, stale_dir = _kit(settings, session, 2, age_days=20)

    assert main(["cleanup"]) == 0
    assert "#2 Engineer at Acme: expired" in capsys.readouterr().out and not stale_dir.exists()
    assert main(["applied", "1"]) == 0
    assert "#1 Engineer at Acme: applied" in capsys.readouterr().out and not folder.exists()
    assert main(["cleanup"]) == 0
    assert "nothing to clean up" in capsys.readouterr().out


def test_cli_applied_needs_numeric_ids(capsys):
    with pytest.raises(SystemExit):
        main(["applied", "acme"])
