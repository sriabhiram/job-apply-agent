# Dashboard (Stage 3) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local web dashboard (`uv run jobagent web`) that lists matched jobs by tab, links to each posting, builds a tailored kit on demand (Tailor button), serves the kit files, records Applied / Later / Dismiss, and starts `jobagent daily` in the background (Run now).

**Architecture:** FastAPI + Jinja2 templates + HTMX, served by uvicorn on `127.0.0.1`. Domain logic lives outside the web package: `actions.py` (status changes), `ondemand.py` (one-job tailoring with a database lock and a daily Gemini budget), `housekeeping.py` (existing archive/cleanup). The web package only wires requests to those functions (`web/app.py`) and starts background runs (`web/runner.py`). Spec: `docs/superpowers/specs/2026-12-22-application-kit-redesign-design.md`, section 7.2 "First version" and section 12 stage 3.

**Tech Stack:** Python 3.12, SQLAlchemy 2, Alembic, FastAPI, Jinja2, HTMX 2 (CDN), uvicorn, python-multipart, pytest, ruff.

## Global Constraints

- Run everything through `uv`: `uv run pytest -q`, `uv run ruff check src tests`, `uv run ruff format src tests`. All three must be clean before each commit. Ruff: line length 100, rules E, F, I, UP, B.
- Database rule (spec section 4): one short transaction per unit of work. No transaction is open during a Gemini call, a network fetch, or while waiting on a subprocess.
- The dashboard binds to `127.0.0.1` only. Login (Neon Auth) is stage 4, not this plan.
- Every dashboard POST must carry the header `HX-Request: true`; anything else gets HTTP 403 (cross-site form posts cannot set it).
- Only `http://` and `https://` job URLs are rendered as links.
- Status values come from `jobagent.status`. New value: `TAILORING = "tailoring"`.
- Exact values: `web_tailor_daily_budget` default `20` Gemini calls per UTC day, counted from `llm_calls` rows whose `step` starts with `web_`; a `tailoring` claim older than `10` minutes is abandoned; a background run counts as running for at most `2` hours; `daily_kit_cap` accepts `0` (no tailoring in `daily`); `run_log_dir` default `"logs"`; matched skills kept per job: at most `8`.
- Only new runtime dependencies: `fastapi`, `jinja2`, `uvicorn`, `python-multipart`.
- Code comments only state constraints the code cannot show. Match the surrounding style (docstrings in plain sentences, no section banners in src).
- Commit with conventional messages (`feat:`, `fix:`, `docs:`, `test:`), one commit per task at minimum.

---

### Task 1: Data for the dashboard (matched skills, tailoring status, settings)

**Files:**
- Create: `migrations/versions/0004_dashboard.py`
- Modify: `src/jobagent/db/tables.py` (class `JobLeadRow`)
- Modify: `src/jobagent/status.py`
- Modify: `src/jobagent/evaluate.py` (`Verdict`, `evaluate_new`)
- Modify: `src/jobagent/settings.py` (`daily_kit_cap`, new `web_tailor_daily_budget`, `run_log_dir`)
- Modify: `src/jobagent/tailor.py` (`tailor_matched`)
- Modify: `.gitignore` (add `logs/`)
- Test: `tests/test_evaluate.py`, `tests/test_tailor.py`, `tests/test_migrations.py`

**Interfaces:**
- Produces: `JobLeadRow.matched_skills: list | None` (JSON), `JobLeadRow.tailor_started_at: datetime | None`; `jobagent.status.TAILORING = "tailoring"`; `Verdict.matched_skills: list[str]` (required); `Settings.web_tailor_daily_budget: int = 20`, `Settings.run_log_dir: str = "logs"`, `Settings.daily_kit_cap` now `ge=0`; `evaluate.MAX_SKILLS = 8`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_evaluate.py`, every `Verdict(...)` must now pass `matched_skills`. Change `_score_all` and the `partial` helper in `test_evaluate_leaves_jobs_without_a_verdict_for_next_run`:

```python
def _score_all(prompt, schema, score=80, apply=True):
    """Fake Gemini: return one verdict for every `id=N` in the prompt."""
    ids = [int(i) for i in re.findall(r"### JOB id=(\d+)", prompt)]
    return BatchEvaluation(
        verdicts=[
            Verdict(id=i, score=score, apply=apply, reason="fits", matched_skills=[])
            for i in ids
        ]
    )
```

```python
    def partial(prompt, schema):
        return BatchEvaluation(
            verdicts=[Verdict(id=1, score=90, apply=True, reason="ok", matched_skills=[])]
        )
```

Append to `tests/test_evaluate.py`:

```python
def test_matched_skills_are_kept_only_when_the_resume_names_them(session):
    def scored(prompt, schema):
        skills = ["Python", "Kubernetes", "PostgreSQL", "python"]
        return BatchEvaluation(
            verdicts=[Verdict(id=1, score=90, apply=True, reason="ok", matched_skills=skills)]
        )

    session.add(_lead(1))
    session.commit()
    evaluate_new(session, PROFILE, "Built Python and PostgreSQL services.", FakeLLM(scored))
    assert session.query(JobLeadRow).one().matched_skills == ["Python", "PostgreSQL"]


def test_matched_skills_are_capped(session):
    def scored(prompt, schema):
        skills = [f"skill{n}" for n in range(12)]
        return BatchEvaluation(
            verdicts=[Verdict(id=1, score=90, apply=True, reason="ok", matched_skills=skills)]
        )

    session.add(_lead(1))
    session.commit()
    resume = " ".join(f"skill{n}" for n in range(12))
    evaluate_new(session, PROFILE, resume, FakeLLM(scored))
    assert session.query(JobLeadRow).one().matched_skills == [f"skill{n}" for n in range(8)]
```

Append to `tests/test_tailor.py` (next to the other `tailor_matched` tests; `_matched`, `PROFILE`, `BASE`, `good`, `FakeLLM` already exist in that file):

```python
def test_a_daily_kit_cap_of_zero_builds_no_kits(session, make_settings, capsys):
    _matched(session, 1, 90)
    llm = FakeLLM(lambda p, s: good())
    assert tailor_matched(session, PROFILE, BASE, llm, make_settings(daily_kit_cap=0)) == 0
    assert llm.calls == []
    assert session.query(JobLeadRow).one().status == "matched"
    assert "Tailor button" in capsys.readouterr().out
```

Append to `tests/test_migrations.py`:

```python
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest -q tests/test_evaluate.py tests/test_tailor.py tests/test_migrations.py`
Expected: FAIL (`matched_skills` is not a field of `Verdict`; `daily_kit_cap=0` fails validation; no revision after `0003`).

- [ ] **Step 3: Implement**

Create `migrations/versions/0004_dashboard.py`:

```python
"""dashboard: matched skills per job, on-demand tailoring lock

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_leads", sa.Column("matched_skills", sa.JSON()))
    op.add_column("job_leads", sa.Column("tailor_started_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.execute("UPDATE job_leads SET status = 'matched' WHERE status = 'tailoring'")
    op.drop_column("job_leads", "tailor_started_at")
    op.drop_column("job_leads", "matched_skills")
```

In `src/jobagent/db/tables.py`, add to `JobLeadRow` after `jd_source`:

```python
    # Skills from the resume that the job asks for, as reported by the scorer.
    matched_skills: Mapped[list | None] = mapped_column(JSON)
    # Set while the dashboard builds this job's kit (status `tailoring`).
    tailor_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
```

Replace the docstring and add the constant in `src/jobagent/status.py`:

```python
"""Lead lifecycle statuses stored in `job_leads.status`.

new -> matched -> kit_ready -> notified -> applied | dismissed | later
matched | tailor_failed -> tailoring (dashboard Tailor) -> kit_ready | tailor_failed | matched
new -> skipped (prefilter or low score);  matched -> tailor_failed;  any -> error | expired
The JD stage is tracked separately in `job_leads.jd_status`.
"""

NEW = "new"
MATCHED = "matched"
SKIPPED = "skipped"
TAILORING = "tailoring"
TAILOR_FAILED = "tailor_failed"
KIT_READY = "kit_ready"
NOTIFIED = "notified"
APPLIED = "applied"
DISMISSED = "dismissed"
LATER = "later"
EXPIRED = "expired"
ERROR = "error"
```

In `src/jobagent/evaluate.py`: import `normalize` (`from jobagent.textutil import mentions, normalize`), add `MAX_SKILLS = 8  # matched skills kept per job` under `JD_CHARS`, add the field to `Verdict`:

```python
    matched_skills: list[str] = Field(
        description="Skills from the candidate's resume that this job asks for, most important first"
    )
```

add this function above `_batch_prompt`:

```python
def _known_skills(skills: list[str], resume: str) -> list[str]:
    """The skills the resume really names, without duplicates, at most MAX_SKILLS."""
    kept: dict[str, str] = {}
    for skill in skills:
        if mentions(resume, skill):
            kept.setdefault(normalize(skill), skill.strip())
    return list(kept.values())[:MAX_SKILLS]
```

and in `evaluate_new`, directly after `lead.score, lead.reason = verdict.score, verdict.reason`:

```python
            lead.matched_skills = _known_skills(verdict.matched_skills, resume)
```

In `src/jobagent/settings.py`, replace the `daily_kit_cap` lines and add two settings after `kit_max_age_days`:

```python
    # Max tailored resume/cover-letter kits built per daily run. 0 builds none: kits are then
    # built on demand with the dashboard's Tailor button.
    daily_kit_cap: int = Field(default=10, ge=0)
    # Kits not acted on for this many days are deleted and their jobs marked expired.
    kit_max_age_days: int = Field(default=14, ge=1)
    # Gemini calls per UTC day for the dashboard's Tailor button.
    web_tailor_daily_budget: int = Field(default=20, ge=1)
    # Where the dashboard writes the logs of the runs it starts.
    run_log_dir: str = "logs"
```

In `src/jobagent/tailor.py`, at the top of `tailor_matched` (before the `leads = session.scalars(...)` query):

```python
    if settings.daily_kit_cap == 0:
        print("Step 3/3 tailor: off (daily_kit_cap=0); use the dashboard's Tailor button", flush=True)
        return 0
```

Append `logs/` as a new line to `.gitignore`.

- [ ] **Step 4: Run all tests and lint**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format src tests`
Expected: all pass (includes `test_migrations_match_models`, which proves the migration matches the models).

- [ ] **Step 5: Commit**

```bash
git add migrations/versions/0004_dashboard.py src/jobagent/db/tables.py src/jobagent/status.py src/jobagent/evaluate.py src/jobagent/settings.py src/jobagent/tailor.py .gitignore tests/test_evaluate.py tests/test_tailor.py tests/test_migrations.py
git commit -m "feat: matched skills, tailoring status and dashboard settings"
```

---

### Task 2: Status actions (Later, back to Ready, Dismiss, Applied note)

**Files:**
- Create: `src/jobagent/actions.py`
- Modify: `src/jobagent/housekeeping.py` (make `_kit_folder` / `_forget_kit` public; `archive_applied` gains `note`)
- Test: `tests/test_actions.py`

**Interfaces:**
- Consumes: `JobLeadRow` columns `status`, `acted_at`, `user_note`, `resume_path`, `cover_letter_path`; statuses from Task 1.
- Produces:
  - `jobagent.housekeeping.kit_folder(lead: JobLeadRow, settings: Settings) -> Path | None` (renamed from `_kit_folder`, same behaviour)
  - `jobagent.housekeeping.forget_kit(lead: JobLeadRow) -> None` (renamed from `_forget_kit`)
  - `jobagent.housekeeping.archive_applied(session, ids: list[int], settings, note: str | None = None) -> list[str]`
  - `jobagent.actions.ActionRefused(Exception)`
  - `jobagent.actions.mark_later(session: Session, lead_id: int) -> JobLeadRow`
  - `jobagent.actions.back_to_ready(session: Session, lead_id: int) -> JobLeadRow`
  - `jobagent.actions.dismiss(session: Session, lead_id: int, settings: Settings) -> JobLeadRow`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_actions.py`:

```python
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.actions import ActionRefused, back_to_ready, dismiss, mark_later
from jobagent.db.tables import Base, JobLeadRow
from jobagent.housekeeping import archive_applied
from tests.test_housekeeping import _kit


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        yield s


@pytest.fixture
def settings(make_settings):
    return make_settings()


def _plain(session, n, status="matched"):
    lead = JobLeadRow(id=n, source="linkedin", url=f"https://x/{n}", dedupe_key=str(n), status=status)
    session.add(lead)
    session.commit()
    return lead


@pytest.mark.parametrize("status", ["matched", "kit_ready", "notified", "tailor_failed"])
def test_later_keeps_the_kit(session, settings, status):
    lead, folder = _kit(settings, session, 1, status=status)
    assert mark_later(session, 1).status == "later"
    assert lead.acted_at is not None and folder.exists() and lead.resume_path


def test_back_to_ready_restores_kit_ready_or_matched(session, settings):
    with_kit, _ = _kit(settings, session, 1, status="later")
    without = _plain(session, 2, status="later")
    assert back_to_ready(session, 1).status == "kit_ready"
    assert back_to_ready(session, 2).status == "matched"
    assert with_kit.acted_at is not None and without.acted_at is not None


def test_dismiss_deletes_the_kit(session, settings):
    lead, folder = _kit(settings, session, 1)
    assert dismiss(session, 1, settings).status == "dismissed"
    assert not folder.exists() and lead.resume_path is None and lead.cover_letter_path is None


def test_dismiss_never_deletes_outside_the_output_dir(session, settings, tmp_path):
    lead, _ = _kit(settings, session, 1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "resume.docx").write_text("precious")
    lead.resume_path = str(elsewhere / "resume.docx")
    session.commit()
    dismiss(session, 1, settings)
    assert (elsewhere / "resume.docx").exists()


@pytest.mark.parametrize(
    "action,status",
    [
        (lambda s, st: mark_later(s, 1), "applied"),
        (lambda s, st: mark_later(s, 1), "tailoring"),
        (lambda s, st: back_to_ready(s, 1), "matched"),
        (lambda s, st: dismiss(s, 1, st), "applied"),
    ],
)
def test_actions_refuse_other_statuses(session, settings, action, status):
    _plain(session, 1, status=status)
    with pytest.raises(ActionRefused, match=f"while the job is {status}"):
        action(session, settings)
    assert session.get(JobLeadRow, 1).status == status


def test_actions_refuse_unknown_jobs(session, settings):
    with pytest.raises(ActionRefused, match="no such job"):
        mark_later(session, 99)


def test_applied_records_the_note(session, settings):
    lead, _ = _kit(settings, session, 1)
    archive_applied(session, [1], settings, note="  referral from Priya ")
    assert lead.status == "applied" and lead.user_note == "referral from Priya"


def test_applied_without_a_note_keeps_none(session, settings):
    lead, _ = _kit(settings, session, 1)
    archive_applied(session, [1], settings, note="  ")
    assert lead.user_note is None
    assert not Path(settings.output_dir, "Acme_Engineer_1").exists()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest -q tests/test_actions.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'jobagent.actions'`.

- [ ] **Step 3: Implement**

In `src/jobagent/housekeeping.py`: rename `_kit_folder` to `kit_folder` and `_forget_kit` to `forget_kit` (definitions and every call in the file). Change `archive_applied`'s signature and docstring, and record the note just before `session.commit()` in the success path:

```python
def archive_applied(
    session: Session, ids: list[int], settings: Settings, note: str | None = None
) -> list[str]:
    """Mark jobs applied, zip their kit folders into the archive and delete the folders.

    `note` (optional) is stored on every job. Returns one message per job.
    """
```

```python
        lead.status = APPLIED
        lead.applied_at = lead.acted_at = datetime.now(UTC)
        if note and note.strip():
            lead.user_note = note.strip()
        forget_kit(lead)
        session.commit()
```

Create `src/jobagent/actions.py`:

```python
"""Status changes the user makes from the dashboard: Later, back to Ready, Dismiss."""

import shutil
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.housekeeping import forget_kit, kit_folder
from jobagent.settings import Settings
from jobagent.status import DISMISSED, KIT_READY, LATER, MATCHED, NOTIFIED, TAILOR_FAILED

LATER_FROM = (MATCHED, KIT_READY, NOTIFIED, TAILOR_FAILED)
DISMISS_FROM = (*LATER_FROM, LATER)


class ActionRefused(Exception):
    """The job does not exist, or its status does not allow the action."""


def _lead(session: Session, lead_id: int, allowed: tuple[str, ...]) -> JobLeadRow:
    lead = session.get(JobLeadRow, lead_id)
    if lead is None:
        raise ActionRefused(f"#{lead_id}: no such job")
    if lead.status not in allowed:
        raise ActionRefused(f"#{lead_id}: not possible while the job is {lead.status}")
    return lead


def mark_later(session: Session, lead_id: int) -> JobLeadRow:
    lead = _lead(session, lead_id, LATER_FROM)
    lead.status = LATER
    lead.acted_at = datetime.now(UTC)
    session.commit()
    return lead


def back_to_ready(session: Session, lead_id: int) -> JobLeadRow:
    lead = _lead(session, lead_id, (LATER,))
    lead.status = KIT_READY if lead.resume_path else MATCHED
    lead.acted_at = datetime.now(UTC)
    session.commit()
    return lead


def dismiss(session: Session, lead_id: int, settings: Settings) -> JobLeadRow:
    """Dismiss a job and delete its kit folder, which cleanup would never reach."""
    lead = _lead(session, lead_id, DISMISS_FROM)
    folder = kit_folder(lead, settings)
    if folder is not None and folder.is_dir():
        shutil.rmtree(folder)
    forget_kit(lead)
    lead.status = DISMISSED
    lead.acted_at = datetime.now(UTC)
    session.commit()
    return lead
```

- [ ] **Step 4: Run all tests and lint**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format src tests`
Expected: all pass (the existing `tests/test_housekeeping.py` must still pass after the rename).

- [ ] **Step 5: Commit**

```bash
git add src/jobagent/actions.py src/jobagent/housekeeping.py tests/test_actions.py
git commit -m "feat: later, back to ready and dismiss actions; note on applied"
```

---

### Task 3: On-demand tailoring of one job (lock + daily budget)

**Files:**
- Create: `src/jobagent/ondemand.py`
- Modify: `src/jobagent/llm_log.py` (`db_recorder` gains `step_prefix`)
- Test: `tests/test_ondemand.py`

**Interfaces:**
- Consumes: `tailor.tailor_lead(lead, profile, resume, llm, out_dir)` and `tailor.TailorRejected` (existing); `llm.LLMClient`, `LLMUnavailable`, `LLMInvalidOutput`, `CallRecord` (existing); `db.session.session_scope(engine)` (existing); `TAILORING`, `JobLeadRow.tailor_started_at`, `Settings.web_tailor_daily_budget` (Task 1).
- Produces:
  - `jobagent.llm_log.db_recorder(engine: Engine, step_prefix: str = "") -> Callable[[CallRecord], None]`
  - `jobagent.ondemand.WEB_STEP_PREFIX = "web_"`
  - `jobagent.ondemand.STALE_AFTER = timedelta(minutes=10)`
  - `jobagent.ondemand.TailorOutcome(ok: bool, message: str)` (frozen dataclass)
  - `jobagent.ondemand.web_calls_today(session: Session, now: datetime) -> int`
  - `jobagent.ondemand.tailor_one(engine: Engine, lead_id: int, profile: dict, resume: str, settings: Settings, make_llm: Callable[[int], LLMClient], now: datetime | None = None) -> TailorOutcome` — `make_llm(budget)` returns the client to use, limited to `budget` calls.
  - `jobagent.ondemand.web_llm_factory(settings: Settings, engine: Engine) -> Callable[[int], LLMClient]`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_ondemand.py`:

```python
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow, LlmCallRow
from jobagent.llm import CallRecord, LLMUnavailable
from jobagent.ondemand import WEB_STEP_PREFIX, tailor_one, web_llm_factory
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead
from tests.test_tailor import BASE, good

NOW = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return engine


def _add(engine, **kw):
    with Session(engine) as s:
        s.add(_lead(1, **{"status": "matched", "score": 90, **kw}))
        s.commit()


def _get(engine):
    with Session(engine) as s:
        return s.get(JobLeadRow, 1)


def _calls(engine, n, step="web_tailor", at=NOW):
    with Session(engine) as s:
        s.add_all(LlmCallRow(step=step, model="m", status="ok", created_at=at) for _ in range(n))
        s.commit()


def _tailor(engine, settings, llm=None, now=NOW):
    budgets = []

    def make(budget):
        budgets.append(budget)
        return llm or FakeLLM(lambda p, s: good())

    return tailor_one(engine, 1, PROFILE, BASE, settings, make, now=now), budgets


def test_tailor_builds_the_kit_and_releases_the_lock(engine, make_settings):
    _add(engine)
    outcome, budgets = _tailor(engine, make_settings())
    lead = _get(engine)
    assert outcome.ok and outcome.message == "kit ready"
    assert lead.status == "kit_ready" and lead.resume_path and lead.cover_letter_path
    assert lead.tailor_started_at is None
    assert budgets == [20]


def test_a_job_being_tailored_is_not_tailored_twice(engine, make_settings):
    _add(engine, status="tailoring", tailor_started_at=NOW - timedelta(minutes=2))
    outcome, budgets = _tailor(engine, make_settings())
    assert not outcome.ok and "already being tailored" in outcome.message
    assert budgets == [] and _get(engine).status == "tailoring"


def test_an_abandoned_tailoring_claim_is_taken_over(engine, make_settings):
    _add(engine, status="tailoring", tailor_started_at=NOW - timedelta(minutes=11))
    outcome, _ = _tailor(engine, make_settings())
    assert outcome.ok and _get(engine).status == "kit_ready"


@pytest.mark.parametrize("status", ["applied", "kit_ready", "dismissed", "new", "later"])
def test_only_matched_or_failed_jobs_are_tailored(engine, make_settings, status):
    _add(engine, status=status)
    outcome, budgets = _tailor(engine, make_settings())
    assert not outcome.ok and status in outcome.message and budgets == []
    assert _get(engine).status == status


def test_a_failed_kit_can_be_tried_again(engine, make_settings):
    _add(engine, status="tailor_failed")
    assert _tailor(engine, make_settings())[0].ok


def test_unknown_job(engine, make_settings):
    outcome, budgets = _tailor(engine, make_settings())
    assert not outcome.ok and "no such job" in outcome.message and budgets == []


def test_the_budget_counts_only_todays_dashboard_calls(engine, make_settings):
    _add(engine)
    _calls(engine, 5, at=NOW - timedelta(hours=1))
    _calls(engine, 1, at=NOW - timedelta(days=1))
    _calls(engine, 1, step="tailor")
    _, budgets = _tailor(engine, make_settings(web_tailor_daily_budget=8))
    assert budgets == [3]


def test_a_spent_budget_refuses_without_calling_gemini(engine, make_settings):
    _add(engine)
    _calls(engine, 2)
    outcome, budgets = _tailor(engine, make_settings(web_tailor_daily_budget=2))
    assert not outcome.ok and "budget" in outcome.message and budgets == []
    assert _get(engine).status == "matched"


def test_a_rejected_kit_marks_the_job_tailor_failed(engine, make_settings):
    _add(engine)
    bad = FakeLLM(lambda p, s: good(employers=["Google"]))
    outcome, _ = _tailor(engine, make_settings(), llm=bad)
    lead = _get(engine)
    assert not outcome.ok and "fact check" in outcome.message
    assert lead.status == "tailor_failed" and "Google" in lead.reason
    assert lead.tailor_started_at is None and lead.resume_path is None


def test_gemini_unavailable_puts_the_job_back(engine, make_settings):
    def down(prompt, schema):
        raise LLMUnavailable("busy")

    _add(engine)
    outcome, _ = _tailor(engine, make_settings(), llm=FakeLLM(down))
    assert not outcome.ok and "try again later" in outcome.message
    assert _get(engine).status == "matched"


def test_an_unexpected_error_puts_the_job_back(engine, make_settings):
    def boom(prompt, schema):
        raise RuntimeError("bug")

    _add(engine)
    outcome, _ = _tailor(engine, make_settings(), llm=FakeLLM(boom))
    assert not outcome.ok and "bug" in outcome.message
    assert _get(engine).status == "matched" and _get(engine).tailor_started_at is None


def test_web_llm_clients_are_budgeted_and_logged_as_web_steps(engine, make_settings):
    llm = web_llm_factory(make_settings(), engine)(3)
    assert llm.budget == 3
    llm._recorder(CallRecord("tailor", "m", "ok", 5))
    with Session(engine) as s:
        assert s.scalars(select(LlmCallRow.step)).all() == [f"{WEB_STEP_PREFIX}tailor"]
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest -q tests/test_ondemand.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'jobagent.ondemand'`.

- [ ] **Step 3: Implement**

In `src/jobagent/llm_log.py`, replace `db_recorder` with:

```python
def db_recorder(engine: Engine, step_prefix: str = "") -> Callable[[CallRecord], None]:
    def record(call: CallRecord) -> None:
        with session_scope(engine) as session:
            session.add(
                LlmCallRow(
                    step=f"{step_prefix}{call.step}",
                    model=call.model,
                    status=call.status,
                    duration_ms=call.duration_ms,
                )
            )

    return record
```

Create `src/jobagent/ondemand.py`:

```python
"""Tailor one job on request (the dashboard's Tailor button), with a lock and a daily budget."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, and_, func, or_, select, update
from sqlalchemy.orm import Session

from jobagent.db.session import session_scope
from jobagent.db.tables import JobLeadRow, LlmCallRow
from jobagent.llm import LLMClient, LLMInvalidOutput, LLMUnavailable
from jobagent.llm_log import db_recorder
from jobagent.settings import Settings
from jobagent.status import KIT_READY, MATCHED, TAILOR_FAILED, TAILORING
from jobagent.tailor import TailorRejected, tailor_lead

WEB_STEP_PREFIX = "web_"
STALE_AFTER = timedelta(minutes=10)
TAILORABLE = (MATCHED, TAILOR_FAILED)


@dataclass(frozen=True)
class TailorOutcome:
    ok: bool
    message: str


def web_calls_today(session: Session, now: datetime) -> int:
    """Gemini calls the dashboard made since UTC midnight."""
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    count = session.scalar(
        select(func.count())
        .select_from(LlmCallRow)
        .where(LlmCallRow.step.like(f"{WEB_STEP_PREFIX}%"), LlmCallRow.created_at >= midnight)
    )
    return count or 0


def web_llm_factory(settings: Settings, engine: Engine) -> Callable[[int], LLMClient]:
    """Clients for dashboard tailoring: limited to `budget` calls, logged as `web_` steps."""

    def make(budget: int) -> LLMClient:
        return LLMClient(
            settings.model_copy(update={"llm_budget_per_run": budget}),
            recorder=db_recorder(engine, step_prefix=WEB_STEP_PREFIX),
        )

    return make


def tailor_one(
    engine: Engine,
    lead_id: int,
    profile: dict,
    resume: str,
    settings: Settings,
    make_llm: Callable[[int], LLMClient],
    now: datetime | None = None,
) -> TailorOutcome:
    """Build the kit for one job, as the dashboard's Tailor button does.

    The job is claimed (status `tailoring`) in its own transaction, so a second click cannot
    start a second build. A claim older than STALE_AFTER counts as abandoned.
    """
    now = now or datetime.now(UTC)
    with session_scope(engine) as session:
        lead = session.get(JobLeadRow, lead_id)
        if lead is None:
            return TailorOutcome(False, f"#{lead_id}: no such job")
        if lead.status not in (*TAILORABLE, TAILORING):
            return TailorOutcome(False, f"cannot tailor a job that is {lead.status}")
        budget = settings.web_tailor_daily_budget - web_calls_today(session, now)
        if budget <= 0:
            return TailorOutcome(
                False,
                f"today's dashboard budget of {settings.web_tailor_daily_budget} Gemini calls "
                "is spent; try again tomorrow",
            )
        claimed = session.execute(
            update(JobLeadRow)
            .where(
                JobLeadRow.id == lead_id,
                or_(
                    JobLeadRow.status.in_(TAILORABLE),
                    and_(
                        JobLeadRow.status == TAILORING,
                        or_(
                            JobLeadRow.tailor_started_at.is_(None),
                            JobLeadRow.tailor_started_at < now - STALE_AFTER,
                        ),
                    ),
                ),
            )
            .values(status=TAILORING, tailor_started_at=now)
        ).rowcount
        if not claimed:
            return TailorOutcome(False, "already being tailored; wait for it to finish")
        session.refresh(lead)
    try:
        tailor_lead(lead, profile, resume, make_llm(budget), settings.output_dir)
    except TailorRejected as exc:
        _release(engine, lead_id, TAILOR_FAILED, reason=f"tailoring rejected: {exc}")
        return TailorOutcome(False, f"the fact check rejected the kit: {exc}")
    except (LLMUnavailable, LLMInvalidOutput) as exc:
        _release(engine, lead_id, MATCHED)
        return TailorOutcome(False, f"Gemini could not tailor it now ({exc}); try again later")
    except Exception as exc:  # noqa: BLE001 - shown on the page; the job must not stay claimed
        _release(engine, lead_id, MATCHED)
        return TailorOutcome(False, f"tailoring failed: {exc!r}")
    _release(engine, lead_id, KIT_READY, kit=(lead.resume_path, lead.cover_letter_path))
    return TailorOutcome(True, "kit ready")


def _release(
    engine: Engine,
    lead_id: int,
    status: str,
    *,
    reason: str | None = None,
    kit: tuple[str | None, str | None] | None = None,
) -> None:
    with session_scope(engine) as session:
        lead = session.get(JobLeadRow, lead_id)
        lead.status, lead.tailor_started_at = status, None
        if reason:
            lead.reason = f"{lead.reason or ''} | {reason}".strip(" |")
        if kit:
            lead.resume_path, lead.cover_letter_path = kit
```

- [ ] **Step 4: Run all tests and lint**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format src tests`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/jobagent/ondemand.py src/jobagent/llm_log.py tests/test_ondemand.py
git commit -m "feat: tailor one job on demand with a claim and a daily Gemini budget"
```

---

### Task 4: Background runner for Run now

**Files:**
- Create: `src/jobagent/web/__init__.py` (empty file)
- Create: `src/jobagent/web/runner.py`
- Test: `tests/test_runner.py`

**Interfaces:**
- Produces:
  - `jobagent.web.runner.MAX_RUN_SECONDS = 2 * 3600`, `TAIL_LINES = 15`
  - `jobagent.web.runner.RunStatus(running: bool, started_at: float | None = None, lines: list[str] = [], exit_code: int | None = None)` (frozen dataclass; `lines` uses `field(default_factory=list)`)
  - `jobagent.web.runner.RunRefused(Exception)`
  - `jobagent.web.runner.LocalRunner(log_dir: str | Path, command: list[str] | None = None, clock: Callable[[], float] = time.time)` with `.status() -> RunStatus` and `.start() -> RunStatus` (raises `RunRefused` while a run is in progress). Default command: `[sys.executable, "-u", "-m", "jobagent.cli", "daily"]`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_runner.py`:

```python
import json
import os
import subprocess
import sys
import time

import pytest

from jobagent.web.runner import LocalRunner, RunRefused

FAST = [
    sys.executable,
    "-c",
    "import time; print('Step 1/3 ingest', flush=True); time.sleep(0.3); print('Done')",
]
SLOW = [sys.executable, "-c", "import time; time.sleep(30)"]


def _wait(runner, timeout=10):
    deadline = time.time() + timeout
    while runner.status().running:
        assert time.time() < deadline, "run did not finish"
        time.sleep(0.05)
    return runner.status()


def _stop(runner):
    runner._process.terminate()
    runner._process.wait()


def test_nothing_has_run_yet(tmp_path):
    status = LocalRunner(tmp_path, FAST).status()
    assert status.running is False and status.started_at is None and status.lines == []


def test_a_run_is_started_logged_and_finishes(tmp_path):
    runner = LocalRunner(tmp_path, FAST)
    assert runner.start().running
    status = _wait(runner)
    assert status.exit_code == 0
    assert status.lines == ["Step 1/3 ingest", "Done"]
    assert len(list(tmp_path.glob("daily-*.log"))) == 1


def test_a_second_run_is_refused_while_one_is_running(tmp_path):
    runner = LocalRunner(tmp_path, SLOW)
    runner.start()
    try:
        with pytest.raises(RunRefused, match="already in progress"):
            runner.start()
    finally:
        _stop(runner)
    assert runner.status().running is False


def test_a_run_started_before_a_dashboard_restart_is_still_seen(tmp_path):
    first = LocalRunner(tmp_path, SLOW)
    first.start()
    second = LocalRunner(tmp_path, FAST)
    try:
        assert second.status().running
        with pytest.raises(RunRefused):
            second.start()
    finally:
        _stop(first)
    assert second.status().running is False


def test_a_dead_process_is_not_running(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    (tmp_path / "current.json").write_text(
        json.dumps({"pid": process.pid, "log": str(tmp_path / "x.log"), "started": time.time()})
    )
    assert LocalRunner(tmp_path, FAST).status().running is False


def test_a_run_older_than_two_hours_is_not_running(tmp_path):
    (tmp_path / "current.json").write_text(
        json.dumps({"pid": os.getpid(), "log": str(tmp_path / "x.log"), "started": 0.0})
    )
    runner = LocalRunner(tmp_path, FAST, clock=lambda: 2 * 3600 + 1.0)
    assert runner.status().running is False


def test_the_log_tail_is_limited(tmp_path):
    many = [sys.executable, "-c", "for n in range(40): print(n)"]
    runner = LocalRunner(tmp_path, many)
    runner.start()
    assert _wait(runner).lines == [str(n) for n in range(25, 40)]
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest -q tests/test_runner.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'jobagent.web'`.

- [ ] **Step 3: Implement**

Create the empty file `src/jobagent/web/__init__.py`.

Create `src/jobagent/web/runner.py`:

```python
"""Start `jobagent daily` in the background from the dashboard and report its progress."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

MAX_RUN_SECONDS = 2 * 3600  # a run still "running" after this is treated as dead
TAIL_LINES = 15


@dataclass(frozen=True)
class RunStatus:
    running: bool
    started_at: float | None = None
    lines: list[str] = field(default_factory=list)
    exit_code: int | None = None


class RunRefused(Exception):
    """A run is already in progress."""


class LocalRunner:
    """Runs one `jobagent daily` at a time as a child process, logging to `log_dir`.

    `log_dir/current.json` records the latest run, so a restarted dashboard still sees it.
    """

    def __init__(
        self,
        log_dir: str | Path,
        command: list[str] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.log_dir = Path(log_dir)
        self.command = command or [sys.executable, "-u", "-m", "jobagent.cli", "daily"]
        self._clock = clock
        self._state = self.log_dir / "current.json"
        self._process: subprocess.Popen | None = None

    def status(self) -> RunStatus:
        state = self._read()
        if state is None:
            return RunStatus(running=False)
        running = self._alive(state["pid"]) and (
            self._clock() - state["started"] < MAX_RUN_SECONDS
        )
        own = self._process is not None and self._process.pid == state["pid"]
        exit_code = self._process.returncode if own else None
        return RunStatus(running, state["started"], _tail(Path(state["log"])), exit_code)

    def start(self) -> RunStatus:
        if self.status().running:
            raise RunRefused("a run is already in progress")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        started = self._clock()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
        log = self.log_dir / f"daily-{stamp}.log"
        with log.open("w") as out:
            self._process = subprocess.Popen(
                self.command, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
            )
        self._state.write_text(
            json.dumps({"pid": self._process.pid, "log": str(log), "started": started})
        )
        return self.status()

    def _read(self) -> dict | None:
        try:
            return json.loads(self._state.read_text())
        except (OSError, ValueError):
            return None

    def _alive(self, pid: int) -> bool:
        if self._process is not None and self._process.pid == pid:
            return self._process.poll() is None  # poll() also reaps a finished child
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True


def _tail(log: Path) -> list[str]:
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return []
    return [line for line in text.splitlines() if line.strip()][-TAIL_LINES:]
```

- [ ] **Step 4: Run all tests and lint**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format src tests`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/jobagent/web/__init__.py src/jobagent/web/runner.py tests/test_runner.py
git commit -m "feat: background runner for the dashboard's Run now"
```

---

### Task 5: Dashboard pages: lists, Open job, downloads, Applied/Later/Dismiss

**Files:**
- Modify: `pyproject.toml`, `uv.lock` (via `uv add`)
- Create: `src/jobagent/web/app.py`
- Create: `src/jobagent/web/templates/base.html`
- Create: `src/jobagent/web/templates/index.html`
- Create: `src/jobagent/web/templates/_row.html`
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `actions.ActionRefused`, `mark_later`, `back_to_ready`, `dismiss`; `housekeeping.archive_applied(..., note=)`, `housekeeping.kit_folder` (Task 2); `web.runner.LocalRunner` (Task 4); `db.session.session_scope`.
- Produces:
  - `jobagent.web.app.Dashboard` dataclass with fields `settings: Settings`, `engine: Engine`, `profile: dict`, `resume: str`, `make_llm: Callable[[int], LLMClient]`, `runner: LocalRunner` (Task 6 uses `profile`, `resume`, `make_llm`, `runner`).
  - `jobagent.web.app.create_app(dash: Dashboard) -> FastAPI`
  - `jobagent.web.app.TABS: dict[str, tuple[str, tuple[str, ...]]]`
  - Routes: `GET /?tab=ready|later|applied|dismissed`, `GET /jobs/{id}/files/{resume|cover_letter}`, `POST /jobs/{id}/applied` (form field `note`), `POST /jobs/{id}/later`, `POST /jobs/{id}/ready`, `POST /jobs/{id}/dismiss`. POST responses are the job's `_row.html` (a `<tr id="job-{id}">`) with a message.
  - `tests/test_web.py` fixtures `engine`, `settings`, `make_client(**dashboard_overrides) -> TestClient`, helpers `_add`, `_with_kit`, constant `HX` (Task 6 appends tests that use them).

- [ ] **Step 1: Add the dependencies**

Run: `uv add fastapi jinja2 uvicorn python-multipart`
Expected: `pyproject.toml` lists the four packages; `uv.lock` updated.

- [ ] **Step 2: Write the failing tests**

Create `tests/test_web.py`:

```python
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


@pytest.mark.parametrize("url", ["/jobs/1/files/other", "/jobs/2/files/resume", "/jobs/9/files/resume"])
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
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest -q tests/test_web.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'jobagent.web.app'`.

- [ ] **Step 4: Implement**

Create `src/jobagent/web/app.py`:

```python
"""The dashboard: job lists, kit downloads and status buttons. Started by `jobagent web`."""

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

from jobagent.actions import ActionRefused, back_to_ready, dismiss, mark_later
from jobagent.db.session import session_scope
from jobagent.db.tables import JobLeadRow
from jobagent.housekeeping import archive_applied, kit_folder
from jobagent.llm import LLMClient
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
from jobagent.web.runner import LocalRunner

TABS = {
    "ready": ("Ready", (MATCHED, TAILORING, TAILOR_FAILED, KIT_READY, NOTIFIED)),
    "later": ("Later", (LATER,)),
    "applied": ("Applied", (APPLIED,)),
    "dismissed": ("Dismissed", (DISMISSED,)),
}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
KIT_FILES = ("resume", "cover_letter")

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["web_url"] = lambda url: urlsplit(url or "").scheme in ("http", "https")
TEMPLATES.env.globals["READY_ACTIONS"] = (MATCHED, TAILOR_FAILED, KIT_READY, NOTIFIED)
TEMPLATES.env.globals["LATER"] = LATER


@dataclass
class Dashboard:
    settings: Settings
    engine: Engine
    profile: dict
    resume: str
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

    def act(request: Request, lead_id: int, action: Callable[[Session], object], done: str):
        try:
            with session_scope(dash.engine) as session:
                action(session)
        except ActionRefused as exc:
            if "no such job" in str(exc):
                raise HTTPException(404, "no such job") from exc
            return row(request, lead_id, str(exc), error=True)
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
        return TEMPLATES.TemplateResponse(
            request, "index.html", {"tabs": tabs, "tab": tab, "leads": leads}
        )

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
        with session_scope(dash.engine) as session:
            message = archive_applied(session, [lead_id], dash.settings, note=note)[0]
        return row(request, lead_id, message, expect=APPLIED)

    @app.post("/jobs/{lead_id}/later", response_class=HTMLResponse)
    def later(request: Request, lead_id: int):
        return act(request, lead_id, lambda s: mark_later(s, lead_id), "moved to Later")

    @app.post("/jobs/{lead_id}/ready", response_class=HTMLResponse)
    def ready(request: Request, lead_id: int):
        return act(request, lead_id, lambda s: back_to_ready(s, lead_id), "back in Ready")

    @app.post("/jobs/{lead_id}/dismiss", response_class=HTMLResponse)
    def dismissed(request: Request, lead_id: int):
        return act(
            request, lead_id, lambda s: dismiss(s, lead_id, dash.settings), "dismissed"
        )

    return app
```

Create `src/jobagent/web/templates/base.html`:

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Job Apply Agent</title>
<script src="https://unpkg.com/htmx.org@2.0.4" crossorigin="anonymous"></script>
<style>
  body { font-family: system-ui, sans-serif; margin: 1.5rem; color: #222; }
  nav a { margin-right: 1rem; text-decoration: none; }
  nav a.active { font-weight: 700; border-bottom: 2px solid #2463eb; }
  table { border-collapse: collapse; width: 100%; margin-top: 1rem; }
  td, th { border-bottom: 1px solid #ddd; padding: .5rem; vertical-align: top; text-align: left; }
  .skill { display: inline-block; background: #eef2ff; border-radius: 4px; padding: 0 .35rem; margin: .1rem; font-size: .85em; }
  .flash { color: #155724; }
  .error { color: #b00020; }
  .htmx-indicator { display: none; }
  .htmx-request .htmx-indicator, .htmx-request.htmx-indicator { display: inline; }
  form { display: inline; }
  pre { background: #f6f8fa; padding: .5rem; max-height: 15rem; overflow: auto; }
</style>
</head>
<body>
{% block content %}{% endblock %}
</body>
</html>
```

Create `src/jobagent/web/templates/index.html`:

```html
{% extends "base.html" %}
{% block content %}
<h1>Job Apply Agent</h1>
<nav>
{% for key, label, count in tabs %}
  <a href="/?tab={{ key }}" class="{{ 'active' if key == tab else '' }}">{{ label }} ({{ count }})</a>
{% endfor %}
</nav>
<table>
  <thead><tr><th>Score</th><th>Job</th><th>Why it matches</th><th>Kit</th><th>Actions</th></tr></thead>
  <tbody>
  {% for lead in leads %}{% include "_row.html" %}{% else %}
    <tr><td colspan="5">No jobs here.</td></tr>
  {% endfor %}
  </tbody>
</table>
{% endblock %}
```

Create `src/jobagent/web/templates/_row.html`:

```html
<tr id="job-{{ lead.id }}">
  <td>{{ lead.score if lead.score is not none else "" }}</td>
  <td>
    <strong>{{ lead.title or "" }}</strong><br>
    {{ lead.company or "" }}{% if lead.location %} · {{ lead.location }}{% endif %}<br>
    <small>#{{ lead.id }} · {{ lead.status }}</small>
    {% if lead.url | web_url %}<br><a href="{{ lead.url }}" target="_blank" rel="noopener noreferrer">Open job</a>{% endif %}
  </td>
  <td>
    {{ lead.reason or "" }}<br>
    {% for skill in lead.matched_skills or [] %}<span class="skill">{{ skill }}</span>{% endfor %}
  </td>
  <td>
    {% if lead.resume_path %}
      <a href="/jobs/{{ lead.id }}/files/resume">Resume</a> ·
      <a href="/jobs/{{ lead.id }}/files/cover_letter">Cover letter</a>
    {% endif %}
  </td>
  <td>
    {% if message %}<div class="{{ 'error' if error else 'flash' }}">{{ message }}</div>{% endif %}
    {% if lead.status in READY_ACTIONS or lead.status == LATER %}
      <form hx-post="/jobs/{{ lead.id }}/applied" hx-target="#job-{{ lead.id }}" hx-swap="outerHTML">
        <input name="note" placeholder="note (optional)" size="14">
        <button>Applied</button>
      </form>
      {% if lead.status == LATER %}
        <button hx-post="/jobs/{{ lead.id }}/ready" hx-target="#job-{{ lead.id }}" hx-swap="outerHTML">Back to Ready</button>
      {% else %}
        <button hx-post="/jobs/{{ lead.id }}/later" hx-target="#job-{{ lead.id }}" hx-swap="outerHTML">Later</button>
      {% endif %}
      <button hx-post="/jobs/{{ lead.id }}/dismiss" hx-target="#job-{{ lead.id }}" hx-swap="outerHTML"
              hx-confirm="Dismiss this job and delete its kit?">Dismiss</button>
    {% endif %}
  </td>
</tr>
```

- [ ] **Step 5: Run all tests and lint**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format src tests`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml uv.lock src/jobagent/web/app.py src/jobagent/web/templates tests/test_web.py
git commit -m "feat: dashboard lists, posting links, kit downloads and status buttons"
```

---

### Task 6: Tailor and Run now on the dashboard, `jobagent web`, README

**Files:**
- Create: `src/jobagent/web/templates/_run.html`
- Modify: `src/jobagent/web/app.py` (tailor and run routes, run panel on the index)
- Modify: `src/jobagent/web/templates/_row.html` (Kit cell), `src/jobagent/web/templates/index.html` (run panel)
- Modify: `src/jobagent/cli.py` (`web` command)
- Modify: `README.md`
- Test: `tests/test_web.py` (append), `tests/test_cli.py` (append)

**Interfaces:**
- Consumes: `ondemand.tailor_one`, `ondemand.web_llm_factory` (Task 3); `web.runner.LocalRunner`, `RunRefused`, `RunStatus` (Task 4); `web.app.Dashboard`, `create_app`, test fixtures `make_client`, `engine`, `settings`, helpers `_add`, `_get`, `_with_kit`, `HX` (Task 5).
- Produces: routes `POST /jobs/{id}/tailor`, `GET /run`, `POST /run`; CLI `jobagent web [--port N]` (default port 8000, host `127.0.0.1`).

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_web.py` (add these imports at the top of the file: `import sys`, `import time`, `from tests.fakes import FakeLLM`, `from tests.test_evaluate import PROFILE`, `from tests.test_tailor import BASE, good`; keep `_lead` in the existing `tests.test_evaluate` import):

```python
FAST_RUN = [sys.executable, "-c", "print('Step 1/3 ingest', flush=True); print('Done')"]
SLOW_RUN = [sys.executable, "-c", "import time; time.sleep(30)"]


@pytest.fixture
def tailoring_client(make_client):
    return make_client(
        profile=PROFILE, resume=BASE, make_llm=lambda budget: FakeLLM(lambda p, s: good())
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
    assert 'hx-post="/jobs/4/tailor"' not in page and "Tailoring…" in page


def test_run_now_starts_a_run_and_reports_progress(make_client, tmp_path):
    runner = LocalRunner(tmp_path / "runs", FAST_RUN)
    client = make_client(runner=runner)
    assert 'hx-post="/run"' in client.get("/").text
    assert "started" in client.post("/run", headers=HX).text
    deadline = time.time() + 10
    while runner.status().running:
        assert time.time() < deadline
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
```

Append to `tests/test_cli.py`:

```python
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest -q tests/test_web.py tests/test_cli.py`
Expected: FAIL (no `/jobs/{id}/tailor` or `/run` route: 404/405; `web` is not a CLI choice).

- [ ] **Step 3: Implement**

In `src/jobagent/web/app.py`:
- add imports: `import time`, `from jobagent.ondemand import tailor_one`, `from jobagent.web.runner import LocalRunner, RunRefused, RunStatus` (replacing the existing `LocalRunner` import);
- register a filter under the other `TEMPLATES.env` lines:

```python
TEMPLATES.env.filters["clock"] = lambda ts: time.strftime("%d %b %H:%M", time.localtime(ts))
```

- in `index`, add `"run": dash.runner.status(), "message": ""` to the template context;
- add these routes inside `create_app`, before `return app`:

```python
    def run_panel(request: Request, run: RunStatus, message: str = ""):
        return TEMPLATES.TemplateResponse(
            request, "_run.html", {"run": run, "message": message}
        )

    @app.post("/jobs/{lead_id}/tailor", response_class=HTMLResponse)
    def tailor(request: Request, lead_id: int):
        outcome = tailor_one(
            dash.engine, lead_id, dash.profile, dash.resume, dash.settings, dash.make_llm
        )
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
```

Note: `row()` raises 404 for an unknown job, which is correct for `tailor` too.

Create `src/jobagent/web/templates/_run.html`:

```html
<section id="run" {% if run.running %}hx-get="/run" hx-trigger="every 3s" hx-swap="outerHTML"{% endif %}>
  <button hx-post="/run" hx-target="#run" hx-swap="outerHTML" {% if run.running %}disabled{% endif %}>Run now</button>
  {% if run.running %}
    <span>Running <code>jobagent daily</code> (started {{ run.started_at | clock }})…</span>
  {% elif run.started_at %}
    <span>Last run started {{ run.started_at | clock }}{% if run.exit_code not in (none, 0) %}, failed (exit {{ run.exit_code }}){% endif %}.</span>
  {% else %}
    <span>Reads job-alert emails and scores new jobs.</span>
  {% endif %}
  {% if message %}<span class="flash">{{ message }}</span>{% endif %}
  {% if run.lines %}<pre>{{ run.lines | join("\n") }}</pre>{% endif %}
</section>
```

In `src/jobagent/web/templates/index.html`, add `{% include "_run.html" %}` on the line after `<h1>Job Apply Agent</h1>`.

In `src/jobagent/web/templates/_row.html`, replace the Kit cell (`<td>` that starts with `{% if lead.resume_path %}`) with:

```html
  <td>
    {% if lead.resume_path %}
      <a href="/jobs/{{ lead.id }}/files/resume">Resume</a> ·
      <a href="/jobs/{{ lead.id }}/files/cover_letter">Cover letter</a>
    {% elif lead.status in ("matched", "tailor_failed") %}
      <button hx-post="/jobs/{{ lead.id }}/tailor" hx-target="#job-{{ lead.id }}" hx-swap="outerHTML"
              hx-disabled-elt="this" hx-indicator="#spin-{{ lead.id }}">{{ "Try again" if lead.status == "tailor_failed" else "Tailor" }}</button>
      <span id="spin-{{ lead.id }}" class="htmx-indicator">tailoring, about 30 seconds…</span>
    {% elif lead.status == "tailoring" %}
      Tailoring…
    {% endif %}
  </td>
```

In `src/jobagent/cli.py`:
- add imports: `from pathlib import Path`, `import uvicorn`, `from jobagent.ondemand import web_llm_factory`, `from jobagent.web.app import Dashboard, create_app`, `from jobagent.web.runner import LocalRunner` (keep ruff's import order);
- add the command function after `_cmd_applied`:

```python
def _cmd_web(port: int) -> int:
    """Serve the dashboard on this machine only."""
    settings = get_settings()
    _require_gemini_key(settings)
    profile = load_profile(settings)
    resume = read_resume(profile["resume_file"])
    engine = make_engine(settings.database_url)
    dash = Dashboard(
        settings=settings,
        engine=engine,
        profile=profile,
        resume=resume,
        make_llm=web_llm_factory(settings, engine),
        runner=LocalRunner(Path(settings.run_log_dir)),
    )
    print(f"Dashboard: http://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
    uvicorn.run(create_app(dash), host="127.0.0.1", port=port)
    return 0
```

- in `main`, register the parser after the `cleanup` parser:

```python
    web = sub.add_parser("web", help="open the dashboard on http://127.0.0.1 (this machine only)")
    web.add_argument("--port", type=int, default=8000)
```

- and dispatch it next to `applied`:

```python
    if args.command == "web":
        return _cmd_web(args.port)
```

In `README.md`, add a row to the command table after the `cleanup` row:

```markdown
| `uv run jobagent web` | Opens the dashboard at http://127.0.0.1:8000 (this machine only). Tabs Ready, Later, Applied and Dismissed; each job has its score, reason, matched skills and an Open job link. **Tailor** builds the resume and cover letter for one job (about 30 seconds; at most `JOBAGENT_WEB_TAILOR_DAILY_BUDGET` Gemini calls a day), then shows download links. **Applied**, **Later** and **Dismiss** replace the `applied` command. **Run now** starts `jobagent daily` in the background and shows its output. |
```

and two rows to the settings table after `JOBAGENT_KIT_MAX_AGE_DAYS`:

```markdown
| `JOBAGENT_WEB_TAILOR_DAILY_BUDGET` | `20` | Gemini calls per day (UTC) for the dashboard's Tailor button. |
| `JOBAGENT_RUN_LOG_DIR` | `logs` | Where the dashboard writes the output of runs it starts. |
```

and change the `JOBAGENT_DAILY_KIT_CAP` row's description to: `Most resume and cover letter kits built per daily run. 0 builds none, so kits are built only with the dashboard's Tailor button.`

- [ ] **Step 4: Run all tests and lint**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format src tests`
Expected: all pass.

- [ ] **Step 5: Smoke-check the server starts**

Run: `JOBAGENT_DATABASE_URL=sqlite:///$(mktemp -d)/smoke.db uv run python -c "from jobagent.web.app import create_app; print('import ok')"`
Expected: `import ok`.

- [ ] **Step 6: Commit**

```bash
git add src/jobagent/web src/jobagent/cli.py README.md tests/test_web.py tests/test_cli.py
git commit -m "feat: Tailor and Run now on the dashboard; jobagent web command"
```
