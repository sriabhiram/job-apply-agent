# Stabilize and Kits Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the daily run reliable (no long-lived DB transactions, Gemini model chain with fallback and budget), move jobs through the new lifecycle, and build a verified resume and cover letter for each matched job, while unwiring (not deleting) the browser-agent `apply` command.

**Architecture:** A new `llm.py` owns every Gemini call (pinned model chain, backoff, per-run budget, call log via a recorder callback). `pipeline.py` is split into `profile.py`, `evaluate.py` and `tailor.py`, which receive an `LLMClient` instead of calling Gemini directly. `jobagent daily` = ingest, score, tailor. Every unit of DB work commits before any LLM call or network fetch.

**Tech Stack:** Python 3.12, uv, SQLAlchemy 2, Alembic, pydantic v2, google-genai, python-docx, pytest, ruff.

Spec: `docs/superpowers/specs/2026-12-22-application-kit-redesign-design.md` (sections 4 to 6, 12 stage 1 and the verifier of stage 2). Out of scope for this plan (later plans): PDF rendering, object-storage upload of kits, ATS and Naukri JD fetchers, digest email, dashboard, Cloud Run, `--dry-run`, run per-step counters.

## Global Constraints

- Python 3.12; run everything with `uv run`; lint with `uv run ruff check .` and format with `uv run ruff format .` (line length 100). All tests must pass offline: no network, no real Gemini, no Postgres (tests use SQLite).
- One short transaction per unit of work. **No DB transaction may be open during an LLM call, a network fetch or user input.** Sessions made by `session_scope` use `expire_on_commit=False`; tests that check this must create their session the same way.
- `apply.py` and the `browser_use` dependency stay in the codebase and must keep importing and passing their tests. Only the `jobagent apply` CLI command is removed (nothing in the CLI or the daily job may call `apply_ready`).
- Gemini models are pinned versions from `JOBAGENT_GEMINI_MODELS` (comma separated). `-latest` aliases are rejected by settings validation.
- Tailoring must never invent facts: every employer, job title, skill, number and date in a tailored resume or cover letter must exist in the base resume; otherwise the job becomes `tailor_failed`.
- `status` values: `new`, `matched`, `skipped`, `tailor_failed`, `kit_ready`, `notified`, `applied`, `dismissed`, `later`, `expired`, `error`. The JD stage keeps using the existing `jd_status` column.
- Never read, print or commit `app.env`, `.env.local`, `profile.yaml`, `secrets/`. Do not modify files outside this plan's file list.

## File Structure

| File | Responsibility |
|---|---|
| `src/jobagent/status.py` (new) | Status string constants |
| `src/jobagent/db/tables.py` | New columns on `JobLeadRow`, new `LlmCallRow` |
| `migrations/versions/0003_application_kit.py` (new) | Schema and data migration |
| `src/jobagent/settings.py` | New LLM and kit settings |
| `src/jobagent/llm.py` (new) | `LLMClient`, `LLMUnavailable`, `CallRecord` |
| `src/jobagent/llm_log.py` (new) | `db_recorder(engine)` writes `llm_calls` rows |
| `src/jobagent/textutil.py` (new) | `mentions()` whole-word matching |
| `src/jobagent/profile.py` (new) | `load_profile`, `read_resume`, `write_docx` |
| `src/jobagent/evaluate.py` (new) | `prefilter`, batched scoring (`evaluate_new`) |
| `src/jobagent/tailor.py` (new) | Tailoring, fact check, `tailor_matched` |
| `src/jobagent/pipeline.py` | Deleted in Task 3 |
| `src/jobagent/apply.py` | Kept, adapted to the new modules, unwired |
| `src/jobagent/cli.py` | `daily`, `status`; `apply` command removed |
| `src/jobagent/ingest/service.py` | Commit before each JD fetch |

---

### Task 1: Statuses, schema and migration

**Files:**
- Create: `src/jobagent/status.py`
- Modify: `src/jobagent/db/tables.py`
- Create: `migrations/versions/0003_application_kit.py`
- Test: `tests/test_migrations.py`

**Interfaces:**
- Produces: `jobagent.status` constants `NEW, MATCHED, SKIPPED, TAILOR_FAILED, KIT_READY, NOTIFIED, APPLIED, DISMISSED, LATER, EXPIRED, ERROR` (each a `str` equal to its lowercase name, for example `KIT_READY == "kit_ready"`).
- Produces: `JobLeadRow` new nullable columns `notified_at: datetime`, `acted_at: datetime`, `user_note: str`, `kit_prefix: str`, `jd_source: str`.
- Produces: `LlmCallRow` (table `llm_calls`): `id`, `step: str(30)`, `model: str(80)`, `status: str(20)`, `duration_ms: int`, `created_at: datetime`.

- [ ] **Step 1: Write the failing test.** Append to `tests/test_migrations.py` (add `from sqlalchemy import text` to the imports):

```python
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
```

- [ ] **Step 2: Run it, expect FAIL.** `uv run pytest tests/test_migrations.py -v` fails because revision `head` is still `0002` (statuses unchanged).

- [ ] **Step 3: Create `src/jobagent/status.py`:**

```python
"""Lead lifecycle statuses stored in `job_leads.status`.

new -> matched -> kit_ready -> notified -> applied | dismissed | later
new -> skipped (prefilter or low score);  matched -> tailor_failed;  any -> error | expired
The JD stage is tracked separately in `job_leads.jd_status`.
"""

NEW = "new"
MATCHED = "matched"
SKIPPED = "skipped"
TAILOR_FAILED = "tailor_failed"
KIT_READY = "kit_ready"
NOTIFIED = "notified"
APPLIED = "applied"
DISMISSED = "dismissed"
LATER = "later"
EXPIRED = "expired"
ERROR = "error"
```

- [ ] **Step 4: Edit `src/jobagent/db/tables.py`.** Replace the comment line above `status` with `# See jobagent.status for the lifecycle.` Add after the `applied_at` column of `JobLeadRow`:

```python
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_note: Mapped[str | None] = mapped_column(Text)
    kit_prefix: Mapped[str | None] = mapped_column(String(500))
    jd_source: Mapped[str | None] = mapped_column(String(20))
```

Append at the end of the file:

```python
class LlmCallRow(Base):
    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    step: Mapped[str] = mapped_column(String(30))
    model: Mapped[str] = mapped_column(String(80))
    # ok | retry | unavailable | invalid | error
    status: Mapped[str] = mapped_column(String(20))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
```

- [ ] **Step 5: Create `migrations/versions/0003_application_kit.py`:**

```python
"""application kit lifecycle: new status values, notification columns, llm_calls

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-26
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_leads", sa.Column("notified_at", sa.DateTime(timezone=True)))
    op.add_column("job_leads", sa.Column("acted_at", sa.DateTime(timezone=True)))
    op.add_column("job_leads", sa.Column("user_note", sa.Text()))
    op.add_column("job_leads", sa.Column("kit_prefix", sa.String(500)))
    op.add_column("job_leads", sa.Column("jd_source", sa.String(20)))
    op.create_table(
        "llm_calls",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("step", sa.String(30), nullable=False),
        sa.Column("model", sa.String(80), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(
        "UPDATE job_leads SET status = 'kit_ready' "
        "WHERE status = 'ready' AND resume_path IS NOT NULL"
    )
    op.execute("UPDATE job_leads SET status = 'matched' WHERE status = 'ready'")
    op.execute("UPDATE job_leads SET status = 'error' WHERE status = 'failed'")


def downgrade() -> None:
    op.execute(
        "UPDATE job_leads SET status = 'ready' "
        "WHERE status IN ('matched', 'kit_ready', 'notified', 'later')"
    )
    op.execute(
        "UPDATE job_leads SET status = 'skipped' "
        "WHERE status IN ('tailor_failed', 'dismissed', 'expired')"
    )
    op.execute("UPDATE job_leads SET status = 'failed' WHERE status = 'error'")
    op.drop_table("llm_calls")
    for column in ("jd_source", "kit_prefix", "user_note", "acted_at", "notified_at"):
        op.drop_column("job_leads", column)
```

- [ ] **Step 6: Run `uv run pytest tests/test_migrations.py -v`.** Expected: both tests PASS (the existing models-match-migrations test proves the model and migration agree). Run `uv run ruff check . && uv run ruff format --check .`.

- [ ] **Step 7: Commit.**

```bash
git add src/jobagent/status.py src/jobagent/db/tables.py migrations/versions/0003_application_kit.py tests/test_migrations.py
git commit -m "feat: application kit lifecycle statuses, llm_calls table and migration"
```

---

### Task 2: LLM client with Gemini model chain

**Files:**
- Modify: `src/jobagent/settings.py`
- Create: `src/jobagent/llm.py`
- Create: `src/jobagent/llm_log.py`
- Create: `tests/conftest.py`
- Create: `tests/test_llm.py`
- Modify: `tests/test_settings.py` (append)

**Interfaces:**
- Consumes: `LlmCallRow` (Task 1), `session_scope`, `Settings`.
- Produces `Settings` fields (env prefix `JOBAGENT_`): `gemini_models: str = "gemini-2.5-flash,gemini-2.5-flash-lite"`, `llm_backoff_seconds: str = "5,15,30"`, `llm_budget_per_run: int = 60`, `daily_kit_cap: int = 10`; properties `model_chain -> list[str]`, `backoffs -> list[float]`. Existing `gemini_model` (used by `apply.py`) and `gemini_min_interval_seconds` stay.
- Produces `jobagent.llm`: `class LLMUnavailable(Exception)`; `@dataclass(frozen=True) class CallRecord(step: str, model: str, status: str, duration_ms: int)`; `class LLMClient(settings, *, generate=None, sleep=time.sleep, clock=time.monotonic, recorder=None)` with attribute `calls: int` and method `ask(prompt: str, schema: type[BaseModel], step: str) -> BaseModel`.
- Produces `jobagent.llm_log.db_recorder(engine) -> Callable[[CallRecord], None]`.
- Produces test fixture `make_settings(**overrides) -> Settings` in `tests/conftest.py`.

- [ ] **Step 1: Create `tests/conftest.py`:**

```python
import pytest

from jobagent.settings import Settings


@pytest.fixture
def make_settings(monkeypatch, tmp_path):
    """Build offline Settings. Aliased fields (database url, API key) come from env vars."""
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    monkeypatch.setenv("JOBAGENT_GOOGLE_API_KEY", "test-key")

    def build(**overrides) -> Settings:
        values = {
            "output_dir": str(tmp_path / "out"),
            "gemini_min_interval_seconds": 0,
            **overrides,
        }
        return Settings(_env_file=None, **values)

    return build
```

- [ ] **Step 2: Append settings tests to `tests/test_settings.py`** (keep the file's existing imports; add `import pytest` and `from pydantic import ValidationError` if missing):

```python
def test_model_chain_and_backoffs_are_parsed(make_settings):
    s = make_settings(gemini_models="a, b ,", llm_backoff_seconds="1, 2.5")
    assert s.model_chain == ["a", "b"]
    assert s.backoffs == [1.0, 2.5]


def test_latest_alias_is_rejected(make_settings):
    with pytest.raises(ValidationError):
        make_settings(gemini_models="gemini-flash-lite-latest")
```

- [ ] **Step 3: Run them, expect FAIL** (`uv run pytest tests/test_settings.py -v`: unknown field).

- [ ] **Step 4: Edit `src/jobagent/settings.py`.** Add after `gemini_min_interval_seconds`:

```python
    # Ordered chain of PINNED Gemini model versions. When one is overloaded (429/503) the next
    # is tried; each model has its own free-tier quota. `-latest` aliases are rejected.
    gemini_models: str = "gemini-2.5-flash,gemini-2.5-flash-lite"
    # Seconds to wait between retries of the same model after a 429/503.
    llm_backoff_seconds: str = "5,15,30"
    # Hard cap on Gemini attempts per process run (every attempt counts).
    llm_budget_per_run: int = 60
    # Max tailored resume/cover-letter kits built per daily run.
    daily_kit_cap: int = 10
```

Add a validator next to `_use_psycopg` (keep the existing one):

```python
    @field_validator("gemini_models")
    @classmethod
    def _pinned_models_only(cls, value: str) -> str:
        names = [m.strip() for m in value.split(",") if m.strip()]
        if not names:
            raise ValueError("JOBAGENT_GEMINI_MODELS must list at least one model")
        if any("latest" in name for name in names):
            raise ValueError("use pinned Gemini model versions, not -latest aliases")
        return value

    @property
    def model_chain(self) -> list[str]:
        return [m.strip() for m in self.gemini_models.split(",") if m.strip()]

    @property
    def backoffs(self) -> list[float]:
        return [float(x) for x in self.llm_backoff_seconds.split(",") if x.strip()]
```

- [ ] **Step 5: Run `uv run pytest tests/test_settings.py -v`, expect PASS.**

- [ ] **Step 6: Write `tests/test_llm.py`:**

```python
import pytest
from google.genai import errors
from pydantic import BaseModel

from jobagent.llm import CallRecord, LLMClient, LLMUnavailable


class Out(BaseModel):
    answer: str


def _err(code: int) -> Exception:
    if code >= 500:
        return errors.ServerError(code, {"error": {}})
    return errors.ClientError(code, {"error": {}})


def _client(make_settings, outcomes, **overrides):
    """outcomes are consumed one per generate() call: an Out, None (invalid) or an Exception."""
    seen, sleeps, records = [], [], []
    queue = iter(outcomes)

    def generate(model, prompt, schema):
        seen.append(model)
        item = next(queue)
        if isinstance(item, Exception):
            raise item
        return item

    settings = make_settings(gemini_models="m1,m2", llm_backoff_seconds="1,2", **overrides)
    client = LLMClient(settings, generate=generate, sleep=sleeps.append, recorder=records.append)
    return client, seen, sleeps, records


def _statuses(records):
    return [r.status for r in records]


def test_success_on_first_model(make_settings):
    client, seen, sleeps, records = _client(make_settings, [Out(answer="hi")])
    assert client.ask("p", Out, "score") == Out(answer="hi")
    assert seen == ["m1"] and sleeps == [] and client.calls == 1
    assert len(records) == 1
    assert (records[0].step, records[0].model, records[0].status) == ("score", "m1", "ok")
    assert isinstance(records[0], CallRecord)


def test_retries_same_model_with_backoff_on_503(make_settings):
    client, seen, sleeps, records = _client(make_settings, [_err(503), Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1"] and sleeps == [1.0]
    assert _statuses(records) == ["retry", "ok"]


def test_falls_through_to_next_model_after_backoffs_are_spent(make_settings):
    client, seen, sleeps, records = _client(
        make_settings, [_err(503), _err(429), _err(503), Out(answer="ok")]
    )
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1", "m1", "m2"] and sleeps == [1.0, 2.0]
    assert _statuses(records) == ["retry", "retry", "unavailable", "ok"]


def test_raises_llm_unavailable_when_every_model_fails(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(503)] * 6)
    with pytest.raises(LLMUnavailable):
        client.ask("p", Out, "score")
    assert len(seen) == 6


def test_invalid_output_is_retried_once_then_next_model(make_settings):
    client, seen, _, records = _client(make_settings, [None, None, Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m1", "m2"]
    assert _statuses(records) == ["invalid", "invalid", "ok"]


def test_budget_stops_the_run(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(503)] * 5, llm_budget_per_run=2)
    with pytest.raises(LLMUnavailable, match="budget"):
        client.ask("p", Out, "score")
    assert len(seen) == 2


def test_budget_is_shared_across_asks(make_settings):
    client, _, _, _ = _client(
        make_settings, [Out(answer="a"), Out(answer="b")], llm_budget_per_run=1
    )
    client.ask("p", Out, "score")
    with pytest.raises(LLMUnavailable, match="budget"):
        client.ask("p", Out, "score")


def test_non_retryable_client_error_propagates(make_settings):
    client, seen, _, records = _client(make_settings, [_err(400)])
    with pytest.raises(errors.ClientError):
        client.ask("p", Out, "score")
    assert seen == ["m1"] and _statuses(records) == ["error"]


def test_unknown_model_404_moves_to_next_model(make_settings):
    client, seen, _, _ = _client(make_settings, [_err(404), Out(answer="ok")])
    assert client.ask("p", Out, "score").answer == "ok"
    assert seen == ["m1", "m2"]


def test_a_failing_recorder_never_breaks_a_call(make_settings):
    def boom(_record):
        raise RuntimeError("db down")

    settings = make_settings(gemini_models="m1")
    client = LLMClient(settings, generate=lambda m, p, s: Out(answer="ok"), recorder=boom)
    assert client.ask("p", Out, "score").answer == "ok"


def test_calls_are_spaced_by_the_minimum_interval(make_settings):
    now, sleeps = [100.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    settings = make_settings(gemini_models="m1", gemini_min_interval_seconds=5)
    client = LLMClient(
        settings, generate=lambda m, p, s: Out(answer="x"), sleep=sleep, clock=lambda: now[0]
    )
    client.ask("p", Out, "t")
    client.ask("p", Out, "t")
    assert sleeps == [5.0]


def test_db_recorder_writes_llm_calls_rows():
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from jobagent.db.tables import Base, LlmCallRow
    from jobagent.llm_log import db_recorder

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db_recorder(engine)(CallRecord(step="score", model="m1", status="ok", duration_ms=12))
    with Session(engine) as session:
        row = session.scalars(select(LlmCallRow)).one()
    assert (row.step, row.model, row.status, row.duration_ms) == ("score", "m1", "ok", 12)
```

- [ ] **Step 7: Run `uv run pytest tests/test_llm.py -v`, expect FAIL** (`ModuleNotFoundError: jobagent.llm`).

- [ ] **Step 8: Create `src/jobagent/llm.py`:**

```python
"""Every Gemini call goes through here: pinned model chain, backoff, per-run budget, call log."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from jobagent.settings import Settings

RETRYABLE_CODES = {429, 500, 503}
_FAILED = object()  # this model is exhausted; try the next one

Generate = Callable[[str, str, type[BaseModel]], Any]  # (model, prompt, schema) -> parsed


class LLMUnavailable(Exception):
    """Every model in the chain failed, or the per-run call budget is spent."""


@dataclass(frozen=True)
class CallRecord:
    step: str
    model: str
    status: str  # ok | retry | unavailable | invalid | error
    duration_ms: int


def _gemini_generate(api_key: str | None) -> Generate:
    client = genai.Client(api_key=api_key)

    def generate(model: str, prompt: str, schema: type[BaseModel]):
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_schema=schema
            ),
        )
        return response.parsed

    return generate


class LLMClient:
    def __init__(
        self,
        settings: Settings,
        *,
        generate: Generate | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        recorder: Callable[[CallRecord], None] | None = None,
    ):
        self.models = settings.model_chain
        self.backoffs = settings.backoffs
        self.budget = settings.llm_budget_per_run
        self.min_interval = settings.gemini_min_interval_seconds
        self.calls = 0
        self._generate = generate or _gemini_generate(settings.google_api_key)
        self._sleep = sleep
        self._clock = clock
        self._recorder = recorder
        self._last_call: float | None = None

    def ask(self, prompt: str, schema: type[BaseModel], step: str) -> BaseModel:
        """Return a validated `schema` object, or raise LLMUnavailable."""
        for model in self.models:
            result = self._try_model(model, prompt, schema, step)
            if result is not _FAILED:
                return result
        raise LLMUnavailable(f"every model failed: {', '.join(self.models)}")

    def _try_model(self, model: str, prompt: str, schema: type[BaseModel], step: str):
        waits = iter(self.backoffs)
        invalid_retries_left = 1
        while True:
            self._spend_budget()
            self._pace()
            started = self._clock()
            try:
                parsed = self._generate(model, prompt, schema)
                if not isinstance(parsed, schema):
                    raise ValueError("response did not match the schema")
            except errors.APIError as exc:
                if exc.code in RETRYABLE_CODES:
                    delay = next(waits, None)
                    self._record(step, model, "retry" if delay is not None else "unavailable", started)
                    if delay is None:
                        return _FAILED
                    self._sleep(delay)
                    continue
                self._record(step, model, "error", started)
                if exc.code == 404:  # unknown or retired model: try the next one
                    return _FAILED
                raise
            except (ValidationError, ValueError):
                self._record(step, model, "invalid", started)
                if invalid_retries_left:
                    invalid_retries_left -= 1
                    continue
                return _FAILED
            self._record(step, model, "ok", started)
            return parsed

    def _spend_budget(self) -> None:
        if self.calls >= self.budget:
            raise LLMUnavailable(f"per-run budget of {self.budget} Gemini calls is spent")
        self.calls += 1

    def _pace(self) -> None:
        if self._last_call is not None:
            wait = self.min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)

    def _record(self, step: str, model: str, status: str, started: float) -> None:
        self._last_call = self._clock()
        if self._recorder is None:
            return
        record = CallRecord(step, model, status, int((self._last_call - started) * 1000))
        try:
            self._recorder(record)
        except Exception:  # noqa: BLE001 - call logging must never break a run
            pass
```

Wrap the long `self._record(...)` line to stay within 100 columns (ruff format will do it).

- [ ] **Step 9: Create `src/jobagent/llm_log.py`:**

```python
"""Persist LLM call records to the `llm_calls` table, one short transaction per record."""

from collections.abc import Callable

from sqlalchemy import Engine

from jobagent.db.session import session_scope
from jobagent.db.tables import LlmCallRow
from jobagent.llm import CallRecord


def db_recorder(engine: Engine) -> Callable[[CallRecord], None]:
    def record(call: CallRecord) -> None:
        with session_scope(engine) as session:
            session.add(
                LlmCallRow(
                    step=call.step,
                    model=call.model,
                    status=call.status,
                    duration_ms=call.duration_ms,
                )
            )

    return record
```

- [ ] **Step 10: Run `uv run pytest tests/test_llm.py tests/test_settings.py -v`, expect PASS.** Then `uv run ruff format . && uv run ruff check .` and the full suite `uv run pytest -q`.

- [ ] **Step 11: Commit.**

```bash
git add -A src/jobagent/settings.py src/jobagent/llm.py src/jobagent/llm_log.py tests/conftest.py tests/test_llm.py tests/test_settings.py
git commit -m "feat: LLMClient with pinned Gemini model chain, backoff, budget and call log"
```

---

### Task 3: Split pipeline.py onto LLMClient

**Files:**
- Create: `src/jobagent/textutil.py`, `src/jobagent/profile.py`, `src/jobagent/evaluate.py`, `src/jobagent/tailor.py`
- Create: `tests/fakes.py`, `tests/test_evaluate.py`, `tests/test_profile.py`, `tests/test_tailor.py`, `tests/test_apply.py`
- Delete: `src/jobagent/pipeline.py`, `tests/test_pipeline.py`
- Modify: `src/jobagent/apply.py`, `src/jobagent/cli.py` (minimal, to stay importable; Task 5 reworks the CLI)

**Interfaces:**
- Consumes: `LLMClient`, `LLMUnavailable` (Task 2); `status` constants (Task 1).
- Produces `jobagent.textutil.mentions(text: str, term: str) -> bool`: case-insensitive whole-word match; whitespace in both is collapsed; empty term returns False.
- Produces `jobagent.profile`: `load_profile(settings) -> dict`, `read_resume(path: str) -> str`, `write_docx(text: str, path: Path) -> None` (moved verbatim from `pipeline.py`).
- Produces `jobagent.evaluate`: `BATCH_SIZE = 10`, `JD_CHARS = 3000`, `Verdict`, `BatchEvaluation`, `prefilter(lead, prefs) -> str | None` (moved verbatim, using `textutil.mentions`), `evaluate_new(session, profile, resume, llm) -> int` (number of leads newly `matched`).
- Produces `jobagent.tailor`: `Tailored(resume_markdown, cover_letter)`, `tailor_lead(lead, profile, resume, llm, out_dir: str) -> None` (writes `<out_dir>/<lead.id>/resume.docx` and `cover_letter.docx`, sets `lead.resume_path` and `lead.cover_letter_path`).
- Produces `tests/fakes.py`: `FakeLLM(handler)` with `.ask(prompt, schema, step)` that records `(step, prompt)` in `.calls` and returns `handler(prompt, schema)`.

- [ ] **Step 1: Create `tests/fakes.py`:**

```python
class FakeLLM:
    """Stands in for LLMClient. `handler(prompt, schema)` returns the parsed object."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str]] = []

    def ask(self, prompt, schema, step):
        self.calls.append((step, prompt))
        return self.handler(prompt, schema)
```

- [ ] **Step 2: Create `src/jobagent/textutil.py`:**

```python
import re


def _squash(text: str) -> str:
    return " ".join(text.lower().split())


def mentions(text: str, term: str) -> bool:
    """True if `term` appears in `text` as a whole word or phrase (case and spacing ignored)."""
    term = _squash(term)
    if not term:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", _squash(text)) is not None
```

- [ ] **Step 3: Create `src/jobagent/profile.py`** containing `load_profile`, `read_resume`, `write_docx` moved verbatim from `pipeline.py` (imports needed: `Path`, `yaml`, `Document` from `docx`, `Settings`). Create `tests/test_profile.py` by moving verbatim the tests `test_read_resume_includes_table_cells_and_plain_text` and `test_write_docx_creates_parent_dirs` from `tests/test_pipeline.py`, importing from `jobagent.profile`.

- [ ] **Step 4: Create `src/jobagent/evaluate.py`.** Move verbatim from `pipeline.py`: constants `BATCH_SIZE`, `JD_CHARS`; classes `Verdict`, `BatchEvaluation`; functions `prefilter` and `_batch_prompt` (replace `_mentions(` with `mentions(` imported from `jobagent.textutil`; delete the old `_mentions`). Then add `evaluate_new` as follows (this replaces the old one):

```python
def evaluate_new(session: Session, profile: dict, resume: str, llm: LLMClient) -> int:
    """Skip obvious misses for free, score the rest in batches. Returns how many were matched.

    The session is committed before every LLM call so no transaction is open while waiting.
    """
    prefs = profile.get("preferences", {})
    min_score = prefs.get("min_score", 60)
    leads = session.scalars(
        select(JobLeadRow).where(
            JobLeadRow.status == NEW,
            JobLeadRow.jd_status == "fetched",
            JobLeadRow.possible_duplicate_of.is_(None),
        )
    ).all()

    keep = []
    for lead in leads:
        why = prefilter(lead, prefs)
        if why:
            lead.status, lead.score, lead.reason = SKIPPED, 0, f"prefilter: {why}"
        else:
            keep.append(lead)
    session.commit()
    print(
        f"Step 2/3 score: {len(leads)} new jobs -> {len(leads) - len(keep)} dropped by the "
        f"free pre-filter, {len(keep)} to Gemini in {ceil(len(keep) / BATCH_SIZE)} batched calls",
        flush=True,
    )
    if not prefs.get("skills"):
        print("  tip: add `skills: [...]` under preferences to filter more jobs for free")

    preferences = yaml.safe_dump(prefs)
    matched = 0
    for start in range(0, len(keep), BATCH_SIZE):
        batch = keep[start : start + BATCH_SIZE]
        prompt = _batch_prompt(batch, preferences, resume)
        session.commit()  # no open transaction during the LLM call
        try:
            verdicts = llm.ask(prompt, BatchEvaluation, step="score")
        except LLMUnavailable as exc:
            print(f"  Gemini unavailable ({exc}): stopping. Rerun later to continue.", flush=True)
            break
        by_id = {v.id: v for v in verdicts.verdicts}
        for lead in batch:
            verdict = by_id.get(lead.id)
            if verdict is None:
                continue  # no verdict returned: stays 'new' and is retried on the next run
            lead.score, lead.reason = verdict.score, verdict.reason
            lead.status = MATCHED if verdict.apply and verdict.score >= min_score else SKIPPED
            matched += lead.status == MATCHED
            print(
                f"  {lead.status:<7} score={lead.score:<3} {lead.title} at {lead.company}",
                flush=True,
            )
        session.commit()
    return matched
```

Imports for this module: `from math import ceil`, `yaml`, `from rapidfuzz import fuzz`, `pydantic BaseModel, Field`, `select`, `Session`, `JobLeadRow`, `LLMClient, LLMUnavailable`, `from jobagent.status import MATCHED, NEW, SKIPPED`, `from jobagent.textutil import mentions`.

- [ ] **Step 5: Create `tests/test_evaluate.py`.** Move from `tests/test_pipeline.py` verbatim: the `PROFILE`, `GOOD_JD` constants, the `_lead` helper, `_score_all`, and the prefilter tests (`test_prefilter`, `test_prefilter_without_skills_only_uses_other_rules`, `test_prefilter_skill_match_is_whole_word_and_handles_symbols`). Import `prefilter`, `evaluate_new`, `BATCH_SIZE`, `BatchEvaluation`, `Verdict` from `jobagent.evaluate`. Change `_score_all(prompt, schema, score=80, apply=True)` to drop the `_settings` parameter. Use this session fixture (mirrors production `session_scope`) and rewritten evaluate tests:

```python
import re

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow
from jobagent.evaluate import BATCH_SIZE, BatchEvaluation, Verdict, evaluate_new, prefilter
from jobagent.llm import LLMUnavailable
from tests.fakes import FakeLLM


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:  # same as session_scope in production
        yield s


def test_evaluate_prefilters_free_and_batches_the_rest(session):
    llm = FakeLLM(_score_all)
    good = [_lead(n) for n in range(1, 13)]  # 12 jobs -> batches of 10 and 2
    bad = [_lead(20, title="Sales Manager"), _lead(21, jd_text="Java only")]
    ineligible = [
        _lead(30, jd_status="pending", jd_text=None),  # no JD yet
        _lead(31, possible_duplicate_of=1),  # same job as another
    ]
    session.add_all(good + bad + ineligible)
    session.commit()

    assert evaluate_new(session, PROFILE, "resume", llm) == 12
    prompts = [p for _, p in llm.calls]
    assert len(prompts) == 2 and BATCH_SIZE == 10
    assert prompts[0].count("### JOB id=") == 10 and prompts[1].count("### JOB id=") == 2
    assert prompts[0].count("CANDIDATE RESUME") == 1
    assert {step for step, _ in llm.calls} == {"score"}
    by_n = {row.external_job_id: row for row in session.query(JobLeadRow)}
    assert by_n["1"].status == "matched" and by_n["1"].score == 80
    assert by_n["20"].status == "skipped" and by_n["20"].reason.startswith("prefilter:")
    assert by_n["21"].status == "skipped"
    assert by_n["30"].status == "new" and by_n["31"].status == "new"


def test_evaluate_applies_model_decision_and_min_score(session):
    session.add(_lead(1))
    session.commit()
    llm = FakeLLM(lambda p, s: _score_all(p, s, score=40, apply=True))
    assert evaluate_new(session, PROFILE, "resume", llm) == 0
    assert session.query(JobLeadRow).one().status == "skipped"  # below min_score


def test_evaluate_leaves_jobs_without_a_verdict_for_next_run(session):
    def partial(prompt, schema):
        return BatchEvaluation(verdicts=[Verdict(id=1, score=90, apply=True, reason="ok")])

    session.add_all([_lead(1), _lead(2)])
    session.commit()
    assert evaluate_new(session, PROFILE, "resume", FakeLLM(partial)) == 1
    by_n = {row.external_job_id: row.status for row in session.query(JobLeadRow)}
    assert by_n == {"1": "matched", "2": "new"}


def test_evaluate_stops_cleanly_when_llm_is_unavailable(session, capsys):
    state = {"n": 0}

    def flaky(prompt, schema):
        state["n"] += 1
        if state["n"] == 2:
            raise LLMUnavailable("every model failed")
        return _score_all(prompt, schema)

    session.add_all([_lead(n) for n in range(1, 16)])  # 2 batches
    session.commit()
    assert evaluate_new(session, PROFILE, "resume", FakeLLM(flaky)) == 10
    statuses = [r.status for r in session.query(JobLeadRow).order_by(JobLeadRow.id)]
    assert statuses == ["matched"] * 10 + ["new"] * 5
    assert "Gemini unavailable" in capsys.readouterr().out


def test_no_transaction_is_open_during_the_llm_call(session):
    seen = []

    def handler(prompt, schema):
        seen.append(session.in_transaction())
        return _score_all(prompt, schema)

    session.add_all([_lead(n) for n in range(1, 13)])
    session.commit()
    evaluate_new(session, PROFILE, "resume", FakeLLM(handler))
    assert seen == [False, False]
```

- [ ] **Step 6: Create `src/jobagent/tailor.py`** (verification is added in Task 4):

```python
"""Tailor the base resume and write a cover letter for one job."""

from pathlib import Path

from pydantic import BaseModel, Field

from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import JD_CHARS
from jobagent.llm import LLMClient
from jobagent.profile import write_docx


class Tailored(BaseModel):
    resume_markdown: str = Field(description="Tailored resume. '# Name', '## Section', '- bullet'")
    cover_letter: str = Field(description="Plain-text cover letter, three short paragraphs")


def build_prompt(lead: JobLeadRow, profile: dict, resume: str) -> str:
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        "pages. Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}).\n\n"
        f"BASE RESUME:\n{resume}\n\n"
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}"
    )


def tailor_lead(
    lead: JobLeadRow, profile: dict, resume: str, llm: LLMClient, out_dir: str
) -> None:
    """Write a tailored resume and cover letter for one lead and record their paths."""
    out = llm.ask(build_prompt(lead, profile, resume), Tailored, step="tailor")
    folder = Path(out_dir) / str(lead.id)
    write_docx(out.resume_markdown, folder / "resume.docx")
    write_docx(out.cover_letter, folder / "cover_letter.docx")
    lead.resume_path = str(folder / "resume.docx")
    lead.cover_letter_path = str(folder / "cover_letter.docx")
```

- [ ] **Step 7: Create `tests/test_tailor.py`** (reusing helpers by importing from `tests.test_evaluate`):

```python
from jobagent.profile import read_resume
from jobagent.tailor import Tailored, tailor_lead
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead


def test_tailor_lead_writes_docx_and_trims_jd(tmp_path):
    def handler(prompt, schema):
        return Tailored(
            resume_markdown="# Ada Lovelace\n## Skills\n- Python\n- **SQL**",
            cover_letter="Dear team,\n\nI would love to join.",
        )

    llm = FakeLLM(handler)
    lead = _lead(1, jd_text="x" * 10000)
    lead.id = 1
    tailor_lead(lead, PROFILE, "base resume text", llm, str(tmp_path))

    assert lead.resume_path.endswith("resume.docx")
    text = read_resume(lead.resume_path)
    assert "Ada Lovelace" in text and "Python" in text and "SQL" in text and "**" not in text
    assert "I would love to join." in read_resume(lead.cover_letter_path)
    step, prompt = llm.calls[0]
    assert step == "tailor"
    assert "ONLY facts present in the base resume" in prompt and "base resume text" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt
```

- [ ] **Step 8: Adapt `apply.py` minimally, keeping it importable.** Replace `from jobagent.pipeline import tailor_lead` with `from jobagent.llm import LLMClient, LLMUnavailable`, `from jobagent.status import APPLIED, KIT_READY, MATCHED`, `from jobagent.tailor import tailor_lead`. Inside `apply_ready`: select leads with `JobLeadRow.status.in_([MATCHED, KIT_READY])`; create `tailor_llm = LLMClient(settings)`; call `tailor_lead(lead, profile, resume, tailor_llm, settings.output_dir)` and catch `LLMUnavailable` (print a message and `return`) instead of `errors.APIError`; remove the now-unused `google.genai.errors` import; after the user answers `a` set status `APPLIED`; the `CHOICES` map becomes `{"a": "applied", "s": "skipped", "f": "error"}`. Leave `build_task` untouched.

- [ ] **Step 9: Create `tests/test_apply.py`** with `test_apply_task_has_guardrails_and_candidate_details_but_not_preferences` moved verbatim from `tests/test_pipeline.py` (import `build_task` from `jobagent.apply`, `PROFILE` and `_lead` from `tests.test_evaluate`).

- [ ] **Step 10: Minimal `cli.py` adaptation so the module still imports and runs.** Replace `from jobagent import pipeline`, and the `jobagent.pipeline` import line, with imports from `jobagent.profile` (`load_profile`, `read_resume`), `jobagent.evaluate` (`evaluate_new`), `jobagent.llm` (`LLMClient`). In `_cmd_daily` build `llm = LLMClient(settings)` and call `evaluate_new(session, profile, resume, llm)`, and print `llm.calls` instead of `pipeline.calls`. In `_cmd_apply`, nothing else changes yet (Task 5 removes it).

- [ ] **Step 11: Delete `src/jobagent/pipeline.py` and `tests/test_pipeline.py`** (`git rm`). Confirm nothing imports them: `rg "jobagent.pipeline|from jobagent import pipeline" src tests` returns nothing.

- [ ] **Step 12: Run `uv run pytest -q` (all pass), `uv run ruff format . && uv run ruff check .`, and `uv run python -c "import jobagent.cli, jobagent.apply"`.**

- [ ] **Step 13: Commit.**

```bash
git add -A src tests
git commit -m "refactor: split pipeline.py into profile, evaluate and tailor on top of LLMClient"
```

---

### Task 4: No-fabrication check and daily tailoring step

**Files:**
- Modify: `src/jobagent/tailor.py`, `src/jobagent/apply.py`
- Modify: `tests/test_tailor.py`

**Interfaces:**
- Consumes: `LLMClient`, `LLMUnavailable`, `mentions`, `status` constants, `Settings.daily_kit_cap`.
- Produces in `jobagent.tailor`: `Tailored` gains `employers: list[str]`, `job_titles: list[str]`, `skills: list[str]`; `find_violations(out: Tailored, base_resume: str) -> list[str]`; `class TailorRejected(Exception)` with `.violations: list[str]`; `tailor_lead(...)` unchanged signature but now verifies (one retry, then raises `TailorRejected`); `tailor_matched(session, profile, resume, llm, settings) -> int` (kits built).

- [ ] **Step 1: Write the failing tests.** Replace `tests/test_tailor.py` entirely with:

```python
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from jobagent.db.tables import Base, JobLeadRow
from jobagent.llm import LLMUnavailable
from jobagent.profile import read_resume
from jobagent.tailor import (
    TailorRejected,
    Tailored,
    find_violations,
    tailor_lead,
    tailor_matched,
)
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead

BASE = (
    "Ada Lovelace\nSenior Engineer at Analytical Engines Ltd, 2019 - 2024\n"
    "Built Python and PostgreSQL services. Cut latency by 40%.\nSkills: Python, PostgreSQL, SQL"
)


def good(**kw) -> Tailored:
    base = dict(
        resume_markdown="# Ada Lovelace\n## Experience\n- Senior Engineer, Analytical Engines Ltd "
        "(2019 - 2024)\n- Cut latency by 40% with Python and PostgreSQL",
        cover_letter="Dear team,\n\nI cut latency by 40%.",
        employers=["Analytical Engines Ltd"],
        job_titles=["Senior Engineer"],
        skills=["Python", "PostgreSQL"],
    )
    return Tailored(**{**base, **kw})


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:  # same as session_scope in production
        yield s


# ------------------------------------------------------------ the fact check


def test_faithful_output_has_no_violations():
    assert find_violations(good(), BASE) == []


@pytest.mark.parametrize(
    "change,fragment",
    [
        ({"employers": ["Google"]}, "employer not in base resume: Google"),
        ({"job_titles": ["Staff Engineer"]}, "job title not in base resume: Staff Engineer"),
        ({"skills": ["Kubernetes"]}, "skill not in base resume: Kubernetes"),
        ({"resume_markdown": "# Ada\n- Cut latency by 90%"}, "number or date not in base resume: 90"),
        ({"cover_letter": "I have 12 years of experience."}, "not in base resume: 12"),
    ],
)
def test_fabricated_claims_are_reported(change, fragment):
    violations = find_violations(good(**change), BASE)
    assert any(fragment in v for v in violations), violations


def test_skill_matching_is_whole_word_and_case_insensitive():
    assert find_violations(good(skills=["sql"]), BASE) == []  # "SQL" is listed in BASE
    # "Java" must not be satisfied by "Javascript"
    assert find_violations(good(skills=["Java"]), BASE + " Javascript") == [
        "skill not in base resume: Java"
    ]


# ------------------------------------------------------------ tailor_lead


def test_tailor_lead_writes_docx_and_trims_jd(tmp_path):
    llm = FakeLLM(lambda prompt, schema: good())
    lead = _lead(1, jd_text="x" * 10000)
    lead.id = 1
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))

    text = read_resume(lead.resume_path)
    assert "Ada Lovelace" in text and "PostgreSQL" in text
    assert "I cut latency by 40%." in read_resume(lead.cover_letter_path)
    step, prompt = llm.calls[0]
    assert step == "tailor"
    assert "ONLY facts present in the base resume" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt


def test_tailor_lead_retries_once_with_the_violations_listed(tmp_path):
    answers = iter([good(skills=["Kubernetes"]), good()])
    llm = FakeLLM(lambda p, s: next(answers))
    lead = _lead(1)
    lead.id = 1
    tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert [step for step, _ in llm.calls] == ["tailor", "tailor_retry"]
    assert "skill not in base resume: Kubernetes" in llm.calls[1][1]
    assert lead.resume_path is not None


def test_tailor_lead_rejects_after_a_second_failure(tmp_path):
    llm = FakeLLM(lambda p, s: good(employers=["Google"]))
    lead = _lead(1)
    lead.id = 1
    with pytest.raises(TailorRejected) as info:
        tailor_lead(lead, PROFILE, BASE, llm, str(tmp_path))
    assert "Google" in str(info.value)
    assert lead.resume_path is None  # nothing is written for a rejected kit
    assert not (tmp_path / "1").exists()


# ------------------------------------------------------------ tailor_matched


def _matched(session, n, score, **kw):
    lead = _lead(n, status="matched", score=score, reason="fits", **kw)
    session.add(lead)
    session.commit()
    return lead


def test_tailor_matched_builds_best_scores_first_up_to_the_cap(session, make_settings):
    for n, score in [(1, 70), (2, 95), (3, 80)]:
        _matched(session, n, score)
    llm = FakeLLM(lambda p, s: good())
    settings = make_settings(daily_kit_cap=2)
    assert tailor_matched(session, PROFILE, BASE, llm, settings) == 2
    by_n = {r.external_job_id: r.status for r in session.query(JobLeadRow)}
    assert by_n == {"1": "matched", "2": "kit_ready", "3": "kit_ready"}


def test_tailor_matched_marks_rejected_kits_and_continues(session, make_settings):
    for n, score in [(1, 90), (2, 80)]:
        _matched(session, n, score)
    # first lead (score 90) is rejected twice, second succeeds
    outputs = iter([good(skills=["Kubernetes"]), good(skills=["Kubernetes"]), good()])
    llm = FakeLLM(lambda p, s: next(outputs))
    assert tailor_matched(session, PROFILE, BASE, llm, make_settings()) == 1
    by_n = {r.external_job_id: r for r in session.query(JobLeadRow)}
    assert by_n["1"].status == "tailor_failed" and "Kubernetes" in by_n["1"].reason
    assert by_n["2"].status == "kit_ready"


def test_tailor_matched_stops_when_llm_is_unavailable(session, make_settings, capsys):
    _matched(session, 1, 90)
    _matched(session, 2, 80)

    def down(prompt, schema):
        raise LLMUnavailable("every model failed")

    assert tailor_matched(session, PROFILE, BASE, FakeLLM(down), make_settings()) == 0
    assert {r.status for r in session.query(JobLeadRow)} == {"matched"}
    assert "Gemini unavailable" in capsys.readouterr().out


def test_unexpected_error_marks_only_that_job(session, make_settings):
    _matched(session, 1, 90)
    _matched(session, 2, 80)
    outputs = iter([RuntimeError("disk full"), good()])

    def handler(prompt, schema):
        item = next(outputs)
        if isinstance(item, Exception):
            raise item
        return item

    assert tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings()) == 1
    by_n = {r.external_job_id: r for r in session.query(JobLeadRow)}
    assert by_n["1"].status == "error" and "disk full" in by_n["1"].reason
    assert by_n["2"].status == "kit_ready"


def test_no_transaction_is_open_during_the_llm_call(session, make_settings):
    for n in (1, 2):
        _matched(session, n, 90 - n)
    seen = []

    def handler(prompt, schema):
        seen.append(session.in_transaction())
        return good()

    tailor_matched(session, PROFILE, BASE, FakeLLM(handler), make_settings())
    assert seen == [False, False]
```

- [ ] **Step 2: Run `uv run pytest tests/test_tailor.py -v`, expect FAIL** (missing names).

- [ ] **Step 3: Rewrite `src/jobagent/tailor.py`:**

```python
"""Tailor the base resume and write a cover letter for one job, without inventing anything."""

import re
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow
from jobagent.evaluate import JD_CHARS
from jobagent.llm import LLMClient, LLMUnavailable
from jobagent.profile import write_docx
from jobagent.settings import Settings
from jobagent.status import ERROR, KIT_READY, MATCHED, TAILOR_FAILED
from jobagent.textutil import mentions

_NUMBER = re.compile(r"\d[\d,.]*\d|\d")


class Tailored(BaseModel):
    resume_markdown: str = Field(description="Tailored resume. '# Name', '## Section', '- bullet'")
    cover_letter: str = Field(description="Plain-text cover letter, three short paragraphs")
    employers: list[str] = Field(description="Every employer named in the tailored resume")
    job_titles: list[str] = Field(description="Every job title named in the tailored resume")
    skills: list[str] = Field(description="Every skill or technology named in the tailored resume")


class TailorRejected(Exception):
    """The tailored text contains claims that are not in the base resume."""

    def __init__(self, violations: list[str]):
        super().__init__("; ".join(violations))
        self.violations = violations


def _numbers(text: str) -> set[str]:
    return {match.rstrip(".,") for match in _NUMBER.findall(text)}


def find_violations(out: Tailored, base_resume: str) -> list[str]:
    """List every employer, title, skill, number or date in `out` that the base resume lacks."""
    violations = []
    for kind, items in (
        ("employer", out.employers),
        ("job title", out.job_titles),
        ("skill", out.skills),
    ):
        for item in items:
            if item.strip() and not mentions(base_resume, item):
                violations.append(f"{kind} not in base resume: {item}")
    unknown = _numbers(out.resume_markdown + "\n" + out.cover_letter) - _numbers(base_resume)
    violations += [f"number or date not in base resume: {n}" for n in sorted(unknown)]
    return violations


def build_prompt(lead: JobLeadRow, profile: dict, resume: str) -> str:
    return (
        "Tailor this candidate's resume and write a cover letter for the job below.\n"
        "STRICT RULES: use ONLY facts present in the base resume. Never invent or inflate "
        "skills, employers, titles, dates, degrees or numbers. You may reorder, emphasise and "
        "rephrase real content to match the job's keywords. Keep the resume to one or two "
        "pages. Address the cover letter to the hiring team at the company and sign it with "
        f"the candidate's name ({profile.get('name')}). Also list every employer, job title "
        "and skill you used in the resume.\n\n"
        f"BASE RESUME:\n{resume}\n\n"
        f"JOB: {lead.title} at {lead.company} ({lead.location})\n\n"
        f"JOB DESCRIPTION:\n{(lead.jd_text or '')[:JD_CHARS]}"
    )


def tailor_lead(
    lead: JobLeadRow, profile: dict, resume: str, llm: LLMClient, out_dir: str
) -> None:
    """Write a verified resume and cover letter for one lead and record their paths.

    Raises TailorRejected if a second attempt still contains claims missing from the resume.
    """
    prompt = build_prompt(lead, profile, resume)
    out = llm.ask(prompt, Tailored, step="tailor")
    violations = find_violations(out, resume)
    if violations:
        retry = (
            f"{prompt}\n\nYOUR PREVIOUS ANSWER WAS REJECTED because it contained claims that are "
            "not in the base resume:\n- "
            + "\n- ".join(violations)
            + "\nRewrite it using only facts from the base resume."
        )
        out = llm.ask(retry, Tailored, step="tailor_retry")
        violations = find_violations(out, resume)
        if violations:
            raise TailorRejected(violations)
    folder = Path(out_dir) / str(lead.id)
    write_docx(out.resume_markdown, folder / "resume.docx")
    write_docx(out.cover_letter, folder / "cover_letter.docx")
    lead.resume_path = str(folder / "resume.docx")
    lead.cover_letter_path = str(folder / "cover_letter.docx")


def tailor_matched(
    session: Session, profile: dict, resume: str, llm: LLMClient, settings: Settings
) -> int:
    """Build kits for matched jobs, best score first, up to the daily cap. Returns kits built."""
    leads = session.scalars(
        select(JobLeadRow)
        .where(JobLeadRow.status == MATCHED)
        .order_by(JobLeadRow.score.desc(), JobLeadRow.id)
        .limit(settings.daily_kit_cap)
    ).all()
    print(f"Step 3/3 tailor: {len(leads)} matched jobs (cap {settings.daily_kit_cap})", flush=True)
    built = 0
    for lead in leads:
        session.commit()  # no open transaction during the LLM call
        try:
            tailor_lead(lead, profile, resume, llm, settings.output_dir)
        except LLMUnavailable as exc:
            print(f"  Gemini unavailable ({exc}): stopping. Rerun later to continue.", flush=True)
            break
        except TailorRejected as exc:
            lead.status = TAILOR_FAILED
            lead.reason = f"{lead.reason or ''} | tailoring rejected: {exc}".strip(" |")
            session.commit()
            print(f"  tailor_failed {lead.title} at {lead.company}: {exc}", flush=True)
            continue
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the run
            session.rollback()
            lead.status = ERROR
            lead.reason = f"tailoring failed: {exc!r}"
            session.commit()
            print(f"  error {lead.title} at {lead.company}: {exc!r}", flush=True)
            continue
        lead.status = KIT_READY
        session.commit()
        built += 1
        print(f"  kit_ready {lead.title} at {lead.company}", flush=True)
    return built
```

- [ ] **Step 4: Update `apply.py`** to handle the new exception: import `TailorRejected` from `jobagent.tailor`; change the tailoring `try` block so `except LLMUnavailable as exc:` prints and returns, and `except TailorRejected as exc:` prints `could not tailor safely ({exc}): skipping this job` and `continue`s to the next lead.

- [ ] **Step 5: Run `uv run pytest -q` (all pass) and `uv run ruff format . && uv run ruff check .`.**

- [ ] **Step 6: Commit.**

```bash
git add -A src tests
git commit -m "feat: no-fabrication check and daily tailoring step"
```

---

### Task 5: Daily command, unwire apply, short transactions in ingest

**Files:**
- Modify: `src/jobagent/cli.py`, `src/jobagent/ingest/service.py`
- Create: `tests/test_cli.py`
- Modify: `tests/test_ingest_service.py` (append), `README.md`, `.env.example`

**Interfaces:**
- Consumes: `evaluate_new`, `tailor_matched`, `LLMClient`, `db_recorder`, `load_profile`, `read_resume`.
- Produces: CLI commands `ingest`, `gmail-auth`, `daily` (ingest, score, tailor), `status`, `check-services`. **No `apply` command.** `jobagent.apply` is still importable.

- [ ] **Step 1: Write failing tests.** Create `tests/test_cli.py`:

```python
import importlib

import pytest

from jobagent.cli import main


def test_apply_command_is_no_longer_available(capsys):
    with pytest.raises(SystemExit) as info:
        main(["apply"])
    assert info.value.code == 2  # argparse: invalid choice
    assert "invalid choice" in capsys.readouterr().err


def test_apply_module_is_kept_but_not_wired_into_the_cli():
    import jobagent.cli

    assert not hasattr(jobagent.cli, "apply_ready")
    assert callable(importlib.import_module("jobagent.apply").apply_ready)
```

Append to `tests/test_ingest_service.py` a regression test. First read that file's existing fixtures and fake classes (for the email source, the repos and `run_ingest` call style) and follow them. The test must: add one pending LinkedIn lead with an `external_job_id`; run `run_ingest` with a fake `jd_source` whose `fetch()` records `session.in_transaction()` and returns a `GuestJob`; use a session created with `expire_on_commit=False`; and assert the recorded value is `False`.

- [ ] **Step 2: Run, expect FAIL** (`apply` still accepted; ingest holds a transaction during `fetch`).

- [ ] **Step 3: Edit `src/jobagent/ingest/service.py`.** In `_fetch_descriptions`, immediately before the `try:` that calls `jd_source.fetch(...)`, add:

```python
        session.commit()  # never hold a transaction open during the (slow, throttled) fetch
```

- [ ] **Step 4: Rewrite `src/jobagent/cli.py`** parts:
  - Remove `import asyncio`, the `from jobagent.apply import apply_ready` import, `_cmd_apply`, the `apply` subparser and the `if args.command == "apply"` branch. Keep a comment above `main`'s parser: `# The browser-agent apply flow lives on in jobagent/apply.py but is intentionally not wired in.`
  - Replace `_cmd_daily` with:

```python
def _cmd_daily() -> int:
    """Ingest alert emails, score new jobs, then build tailored kits for the best matches."""
    settings = get_settings()
    _require_gemini_key(settings)  # fail fast, before the slow ingest
    code = _cmd_ingest()
    profile = load_profile(settings)
    resume = read_resume(profile["resume_file"])
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings, recorder=db_recorder(engine))
    with session_scope(engine) as session:
        matched = evaluate_new(session, profile, resume, llm)
    with session_scope(engine) as session:
        kits = tailor_matched(session, profile, resume, llm, settings)
    print(
        f"Done: {matched} newly matched, {kits} kits built. Gemini calls this run: {llm.calls}. "
        "See them with: uv run jobagent status"
    )
    return code
```

  - Update the `daily` help text to "ingest alert emails, score new jobs and build tailored resumes and cover letters". Add imports `LLMClient`, `db_recorder`, `evaluate_new`, `tailor_matched`.
  - Replace `_cmd_status` so it prints counts per status, then each `kit_ready` job:

```python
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
            print(f"  [{lead.score}] {lead.title} at {lead.company}: {lead.reason}")
            print(f"       files: {lead.resume_path}")
    return 0
```

    with `from jobagent.status import KIT_READY`.

- [ ] **Step 5: Docs.** In `README.md`, remove or rewrite every mention of `jobagent apply` to say the flow is: `jobagent daily` then open the files listed by `jobagent status` and apply yourself; add a short note that the browser-agent apply code is kept in `src/jobagent/apply.py` but is not wired in. Document `JOBAGENT_GEMINI_MODELS`, `JOBAGENT_LLM_BACKOFF_SECONDS`, `JOBAGENT_LLM_BUDGET_PER_RUN` and `JOBAGENT_DAILY_KIT_CAP`. In `.env.example` replace the commented `JOBAGENT_GEMINI_MODEL=gemini-flash-lite-latest` line with `# JOBAGENT_GEMINI_MODELS=gemini-2.5-flash,gemini-2.5-flash-lite` (pinned versions, no `-latest`).

- [ ] **Step 6: Run `uv run pytest -q` (all pass), `uv run ruff format . && uv run ruff check .`, and a smoke check `uv run jobagent --help` (no `apply` listed) and `uv run python -c "import jobagent.apply"`.**

- [ ] **Step 7: Commit.**

```bash
git add -A src tests README.md .env.example
git commit -m "feat: daily command scores and tailors; unwire apply; short transactions in ingest"
```

---

## Amendments (from task reviews)

- **Task 2:** `RETRYABLE_CODES` is `{429, 500, 502, 503, 504}`. Transport errors (connection reset, timeout) are treated like a 503: recorded, backed off, then fall through to the next model. The Gemini client has a request timeout (60 s). A failing call-log recorder is logged with `logger.warning(..., exc_info=True)`, not silently dropped. Settings reject non-numeric or negative backoffs and a non-positive budget at load time.
- **Task 4 (aligns the plan with spec 6.2):** the fact check must not rely only on the model's self-reported lists. `find_violations` also (a) scans the text of the tailored resume and cover letter for capitalised or tech-like tokens absent from the base resume (allowed extras: the lead's company, title and location words, the candidate's name, headings, salutations and a small list of common words; sentence-initial words in the cover letter are skipped), (b) checks whole date ranges (`[Month] YYYY - [Month] YYYY|Present|Current`) against the base, (c) normalizes punctuation before matching (`&` = `and`, thousands separators dropped, other punctuation becomes spaces, `+` and `#` kept), and (d) requires the cover letter to mention the lead's company and role. Digits inside alphanumeric names (`S3`, `EC2`) are not treated as numbers. Over-rejecting is the safe failure mode: a rejection triggers one retry with the violations listed.
- **Task 4, fix round 2 (controller decisions):** the lead's company, title and location words are allowed only in the cover letter, never as extras in the resume text (so the target job cannot be claimed as a held role); a resume that needs them must have them in the base resume. Bullet-initial or line-initial Titlecase words of 5+ letters ending in `-ed` are skipped (verbs). A separate structural-word set covers section labels and skill-category subheadings. Date ranges accept `to`, `until`, `--` and en/em dashes as separators and `present`, `current`, `now`, `ongoing`, `till date` as end words, compared in one canonical form (`present`, `current` and `now` are the same). Word lists live in `src/jobagent/wordlists.py`.
- **Final review fixes (controller decisions):** default model chain is `gemini-3.8-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite` (checked against Google's deprecations page on 2026-12-26: `gemini-2.5-flash` is retired and silently routes elsewhere; `gemini-2.5-flash-lite` only works for accounts with earlier 2.5 usage, so it is the last fallback); `apply.py`'s `gemini_model` default becomes a pinned model too. When every model returns 404 the error is not "temporary": it propagates as a configuration error and `daily` exits 1. When every model returns invalid output for a prompt, that is a per-prompt error: tailoring marks that job `error` and continues, scoring skips that batch. A model that exhausted its backoffs is skipped for the rest of the run. `status` prints job URLs and lists `tailor_failed` jobs. The README describes the new product, calls the fact check a heuristic, links the new spec and documents the upgrade order (stop cron, merge, `alembic upgrade head`, run `daily`; first run with `JOBAGENT_DAILY_KIT_CAP=2`).
- **Final review fixes, round 2:** a model that returned 404 counts as absent when classifying a failed prompt: if at least one model returned invalid output and every other model returned 404, raise `LLMInvalidOutput`; any mix involving a model that exhausted its backoffs stays `LLMUnavailable`. The README tech-stack table lists only what exists (no dashboard, Cloud Run, Playwright or LibreOffice rows).
