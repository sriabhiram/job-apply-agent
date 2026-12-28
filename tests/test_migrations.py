from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, text

from jobagent.db.tables import Base

ROOT = Path(__file__).resolve().parent.parent


def test_migrations_match_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    engine = create_engine(url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_status_data_migration_up_and_down(tmp_path):
    url = f"sqlite:///{tmp_path / 'data.db'}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0002")

    engine = create_engine(url)
    rows = [
        ("k0", "ready", None),
        ("k1", "ready", "output/1/resume.docx"),
        ("k2", "failed", None),
        ("k3", "applied", None),
        ("k4", "skipped", None),
        ("k5", "new", None),
    ]
    with engine.begin() as conn:
        for key, status, resume in rows:
            conn.execute(
                text(
                    "INSERT INTO job_leads (source, url, dedupe_key, jd_status, first_seen, "
                    "status, resume_path) VALUES ('linkedin', :u, :k, 'fetched', "
                    "'2026-12-20 00:00:00', :s, :r)"
                ),
                {"u": f"https://x/{key}", "k": key, "s": status, "r": resume},
            )

    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        got = dict(conn.execute(text("SELECT dedupe_key, status FROM job_leads")).all())
    assert got == {
        "k0": "matched",
        "k1": "kit_ready",
        "k2": "error",
        "k3": "applied",
        "k4": "skipped",
        "k5": "new",
    }

    command.downgrade(cfg, "0002")
    with engine.connect() as conn:
        back = dict(conn.execute(text("SELECT dedupe_key, status FROM job_leads")).all())
    assert back == {
        "k0": "ready",
        "k1": "ready",
        "k2": "failed",
        "k3": "applied",
        "k4": "skipped",
        "k5": "new",
    }


def test_dashboard_migration_down_releases_tailoring_jobs(tmp_path):
    url = f"sqlite:///{tmp_path / 'down.db'}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO job_leads (source, url, dedupe_key, jd_status, first_seen, status) "
                "VALUES ('linkedin', 'https://x/1', 'k1', 'fetched', '2026-12-28 00:00:00', "
                "'tailoring')"
            )
        )
    command.downgrade(cfg, "0003")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM job_leads")).scalar_one() == "matched"
