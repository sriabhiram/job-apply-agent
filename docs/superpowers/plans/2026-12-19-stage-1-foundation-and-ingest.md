# Stage 1: Foundation and Ingest Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A runnable `jobagent ingest` command that reads job-alert emails from Gmail, extracts and dedupes job leads into Neon PostgreSQL, and fetches LinkedIn job descriptions by job ID.

**Architecture:** A deterministic Python pipeline. `ingest` pulls emails through a small `EmailSource` interface, per-source link-based parsers turn HTML into `JobLead` objects, a repository enforces dedupe through a unique `dedupe_key` constraint, and a throttled guest-page client fills in LinkedIn JDs. State lives in Postgres, so every run is idempotent and resumable. No LLM is used in this stage.

**Tech Stack:** Python 3.12, `uv`, `pydantic` v2 + `pydantic-settings`, `SQLAlchemy` 2 + `Alembic` + `psycopg` 3 (Neon PostgreSQL), `google-api-python-client` + `google-auth-oauthlib`, `httpx` + `tenacity`, `beautifulsoup4` + `lxml`, `pytest` + `respx`, `ruff`.

**Spec:** `docs/superpowers/specs/2026-12-18-job-apply-agent-design.md` (sections 3.1 to 3.3, 4, 5, 6). Later stages (evaluate, resolve, tailor, apply, dashboard) are out of scope here.

## Global Constraints

- Python `>=3.12`; dependencies managed with `uv` (commit `uv.lock`).
- Gmail access is **read-only**: scope `https://www.googleapis.com/auth/gmail.readonly` only.
- Database is **PostgreSQL on Neon**; connect once per run and disconnect afterward. Use `postgresql+psycopg://...?sslmode=require`.
- A job is never processed twice: `job_leads.dedupe_key` has a **UNIQUE** constraint.
- LinkedIn JDs come from the public guest endpoint only. **No logged-in LinkedIn session, ever.** Requests are throttled and failures degrade gracefully.
- Secrets (Gemini key, Neon URL, Gmail token) live in environment variables or `secrets/`; none are committed. `profile.yaml` is gitignored.
- All email and web content is untrusted input. Parsers only read text and links.
- Per-item isolation: one bad email or one failed JD fetch must not stop the run.
- Code style: `ruff` (line length 100). Tests use `pytest`; no network calls in tests.

## File Structure

```
pyproject.toml, .python-version, .gitignore, .env.example, alembic.ini
migrations/env.py, migrations/script.py.mako, migrations/versions/0001_initial.py
src/jobagent/settings.py            Settings (env-driven config)
src/jobagent/models.py              JobLead (pydantic)
src/jobagent/urls.py                job-ID extraction, URL normalization, dedupe/cross keys
src/jobagent/db/tables.py           SQLAlchemy tables: job_leads, runs
src/jobagent/db/session.py          engine + transaction scope
src/jobagent/db/repo.py             LeadRepo, RunRepo
src/jobagent/ingest/parsers/base.py       link-based lead extraction
src/jobagent/ingest/parsers/sources.py    LinkedIn / Indeed / Naukri / company parsers
src/jobagent/ingest/parsers/__init__.py   parse_email(sender, html, email_id)
src/jobagent/ingest/gmail.py        EmailSource protocol, GmailClient, OAuth helpers
src/jobagent/ingest/service.py      run_ingest(...)
src/jobagent/jd/linkedin_guest.py   LinkedInGuestClient (throttled, retrying)
src/jobagent/cli.py                 `jobagent ingest`, `jobagent gmail-auth`
tests/ ...                          one test module per source module, plus fixtures/
```

---

### Task 1: Project scaffold and settings

**Files:**
- Create: `pyproject.toml`, `.python-version`, `.gitignore`, `.env.example`
- Create: `src/jobagent/__init__.py`, `tests/__init__.py` (empty)
- Create: `src/jobagent/settings.py`
- Test: `tests/test_settings.py`

**Interfaces:**
- Produces: `Settings` (pydantic-settings, env prefix `JOBAGENT_`) with fields `database_url: str`, `gmail_credentials_file: str`, `gmail_token_file: str`, `gmail_label: str = "job-alerts"`, `first_run_lookback_days: int = 3`, `linkedin_min_interval_seconds: float = 6.0`; and `get_settings() -> Settings` (cached).


- [ ] **Step 1: Create the project skeleton**

```bash
cd /Users/sabhiram/github/job-apply-agent
mkdir -p src/jobagent tests
touch src/jobagent/__init__.py tests/__init__.py
echo 3.12 > .python-version
```

- [ ] **Step 2: Add `pyproject.toml`**

Create `pyproject.toml`:

```toml
[project]
name = "jobagent"
version = "0.1.0"
description = "Daily job-alert triage and application agent"
requires-python = ">=3.12"
dependencies = [
    "pydantic>=2.7",
    "pydantic-settings>=2.3",
    "PyYAML>=6.0",
    "sqlalchemy>=2.0",
    "alembic>=1.13",
    "psycopg[binary]>=3.2",
    "httpx>=0.27",
    "tenacity>=8.3",
    "beautifulsoup4>=4.12",
    "lxml>=5.2",
    "rapidfuzz>=3.9",
    "google-api-python-client>=2.130",
    "google-auth-oauthlib>=1.2",
]

[dependency-groups]
dev = [
    "pytest>=8.2",
    "respx>=0.21",
    "ruff>=0.5",
]

[project.scripts]
jobagent = "jobagent.cli:main"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/jobagent"]

[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]

[tool.ruff]
line-length = 100
src = ["src", "tests"]

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B"]

[tool.ruff.lint.per-file-ignores]
"tests/*" = ["E501"]
```

- [ ] **Step 3: Add `.gitignore` and `.env.example`**

Create `.gitignore`:

```
.venv/
__pycache__/
*.pyc
.pytest_cache/
.ruff_cache/
.env
secrets/
profile.yaml
*.db
```

Create `.env.example`:

```bash
# Neon connection string, converted to the psycopg driver, with sslmode=require
JOBAGENT_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST/DBNAME?sslmode=require
JOBAGENT_GMAIL_CREDENTIALS_FILE=secrets/gmail_credentials.json
JOBAGENT_GMAIL_TOKEN_FILE=secrets/gmail_token.json
JOBAGENT_GMAIL_LABEL=job-alerts
```

- [ ] **Step 4: Install dependencies**

Run: `uv sync`
Expected: completes without errors and creates `uv.lock` and `.venv/`.

- [ ] **Step 5: Write the failing test**

Create `tests/test_settings.py`:

```python
from jobagent.settings import Settings


def test_settings_reads_prefixed_env(monkeypatch):
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    settings = Settings(_env_file=None)
    assert settings.database_url == "sqlite://"
    assert settings.gmail_label == "job-alerts"
    assert settings.first_run_lookback_days == 3
```

- [ ] **Step 6: Run it to verify it fails**

Run: `uv run pytest tests/test_settings.py -v`
Expected: FAIL / ERROR with `ModuleNotFoundError: No module named 'jobagent.settings'`.

- [ ] **Step 7: Implement `settings.py`**

Create `src/jobagent/settings.py`:

```python
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. All values come from JOBAGENT_* environment variables or .env."""

    model_config = SettingsConfigDict(env_prefix="JOBAGENT_", env_file=".env", extra="ignore")

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:pass@host/db?sslmode=require
    database_url: str

    gmail_credentials_file: str = "secrets/gmail_credentials.json"
    gmail_token_file: str = "secrets/gmail_token.json"
    # Gmail label that a Gmail filter applies to every job-alert email.
    gmail_label: str = "job-alerts"
    # How far back to look on the very first run (days).
    first_run_lookback_days: int = 3
    # Minimum seconds between LinkedIn guest requests.
    linkedin_min_interval_seconds: float = 6.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
```

- [ ] **Step 8: Run it to verify it passes**

Run: `uv run pytest tests/test_settings.py -v`
Expected: `1 passed`.

- [ ] **Step 9: Commit**

```bash
git add pyproject.toml uv.lock .python-version .gitignore .env.example src tests
git commit -m "feat: project scaffold and settings"
```

---

### Task 2: URL utilities and dedupe keys

**Files:**
- Create: `src/jobagent/urls.py`
- Test: `tests/test_urls.py`

**Interfaces:**
- Produces (all pure functions):
  - `linkedin_job_id(url: str) -> str | None`
  - `indeed_job_key(url: str) -> str | None`
  - `naukri_job_id(url: str) -> str | None`
  - `ats_job_id(url: str) -> str | None` (`greenhouse:<tenant>:<id>` or `lever:<tenant>:<uuid>`)
  - `normalize_url(url: str) -> str`
  - `cross_key(company, title, location) -> str | None`
  - `dedupe_key(source: str, url: str) -> str` (`linkedin:<id>`, `indeed:<jk>`, `naukri:<id>`, `ats:<...>`, else `url:<normalized>`)


- [ ] **Step 1: Write the failing tests**

Create `tests/test_urls.py`:

```python
import pytest

from jobagent.urls import (
    ats_job_id,
    cross_key,
    dedupe_key,
    indeed_job_key,
    linkedin_job_id,
    naukri_job_id,
    normalize_url,
)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.linkedin.com/jobs/view/3812345678/?trackingId=abc&refId=x", "3812345678"),
        ("https://www.linkedin.com/comm/jobs/view/3812345678?trk=eml", "3812345678"),
        ("https://in.linkedin.com/jobs/view/software-engineer-at-acme-3812345678", "3812345678"),
        (
            "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=3812345678",
            "3812345678",
        ),
        (
            "https://www.linkedin.com/jobs/search/?currentJobId=3812345678&keywords=python",
            "3812345678",
        ),
        ("https://www.linkedin.com/in/someone", None),
        ("https://example.com/jobs/view/3812345678", None),
    ],
)
def test_linkedin_job_id(url, expected):
    assert linkedin_job_id(url) == expected


def test_indeed_job_key():
    assert indeed_job_key("https://in.indeed.com/viewjob?jk=abc123def456&tk=zzz") == "abc123def456"
    assert indeed_job_key("https://in.indeed.com/rc/clk?jk=abc123def456&fccid=1") == "abc123def456"
    assert indeed_job_key("https://in.indeed.com/jobs?q=python") is None
    assert indeed_job_key("https://example.com/viewjob?jk=abc") is None


def test_naukri_job_id():
    url = (
        "https://www.naukri.com/job-listings-python-developer-acme-bengaluru-3-to-6-years-"
        "120125001234?src=jobsearchDesk&sid=1"
    )
    assert naukri_job_id(url) == "120125001234"
    assert naukri_job_id("https://www.naukri.com/mnjuser/homepage") is None
    assert naukri_job_id("https://example.com/job-listings-x-120125001234") is None


def test_ats_job_id():
    assert (
        ats_job_id("https://boards.greenhouse.io/acme/jobs/4455667788")
        == "greenhouse:acme:4455667788"
    )
    assert (
        ats_job_id("https://acme.com/careers?gh_jid=4455667788") == "greenhouse:acme.com:4455667788"
    )
    assert (
        ats_job_id("https://jobs.lever.co/acme/0f1e2d3c-1111-2222-3333-444455556666/apply")
        == "lever:acme:0f1e2d3c-1111-2222-3333-444455556666"
    )
    assert ats_job_id("https://acme.com/careers/12") is None


def test_normalize_url_drops_tracking_and_sorts_rest():
    a = "https://Careers.Acme.com/jobs/12/?utm_source=x&gh_jid=9&trackingId=t#frag"
    b = "https://careers.acme.com/jobs/12?gh_jid=9"
    assert normalize_url(a) == normalize_url(b) == "https://careers.acme.com/jobs/12?gh_jid=9"


def test_cross_key_normalizes_text():
    assert cross_key("Acme, Inc.", "Senior Python  Developer", "Bengaluru") == (
        "acme inc|senior python developer|bengaluru"
    )
    assert cross_key(None, "Developer", "Pune") is None
    assert cross_key("Acme", None, "Pune") is None
    assert cross_key("Acme", "Developer", None) == "acme|developer|"


def test_dedupe_key_prefers_ids_then_url():
    assert dedupe_key("linkedin", "https://www.linkedin.com/jobs/view/3812345678/?trk=1") == (
        "linkedin:3812345678"
    )
    assert dedupe_key("indeed", "https://in.indeed.com/viewjob?jk=abc123") == "indeed:abc123"
    assert dedupe_key("naukri", "https://www.naukri.com/job-listings-x-y-120125001234") == (
        "naukri:120125001234"
    )
    assert dedupe_key("company", "https://boards.greenhouse.io/acme/jobs/55") == (
        "ats:greenhouse:acme:55"
    )
    assert dedupe_key("company", "https://acme.com/careers/12?utm_source=x") == (
        "url:https://acme.com/careers/12"
    )
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/test_urls.py -v`
Expected: ERROR collecting: `ModuleNotFoundError: No module named 'jobagent.urls'`.

- [ ] **Step 3: Implement `urls.py`**

Create `src/jobagent/urls.py`:

```python
"""URL helpers: job-ID extraction per source, URL normalization and dedupe keys."""

import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

_LINKEDIN_PATH_ID = re.compile(r"/jobs/view/(?:[^/?#]*?-)?(\d{6,})(?:[/?#]|$)")
_NAUKRI_PATH_ID = re.compile(r"/job-listings-[^/?#]*?-(\d{9,})(?:[/?#]|$)")
_GREENHOUSE_PATH_ID = re.compile(r"^/([^/]+)/jobs/(\d+)")
_LEVER_PATH_ID = re.compile(
    r"^/([^/]+)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)

_TRACKING_PARAMS = {
    "trackingid", "refid", "trk", "trkemail", "src", "sid", "source", "gclid", "fbclid",
    "mc_cid", "mc_eid", "midtoken", "midsig", "eid", "otptoken", "lipi", "tk", "from",
}  # fmt: skip


def _host(url: str) -> str:
    return urlparse(url).netloc.lower()


def linkedin_job_id(url: str) -> str | None:
    parsed = urlparse(url)
    if not parsed.netloc.lower().endswith("linkedin.com"):
        return None
    match = _LINKEDIN_PATH_ID.search(parsed.path)
    if match:
        return match.group(1)
    current = parse_qs(parsed.query).get("currentJobId")
    if current and current[0].isdigit():
        return current[0]
    return None


def indeed_job_key(url: str) -> str | None:
    parsed = urlparse(url)
    if "indeed." not in parsed.netloc.lower():
        return None
    query = parse_qs(parsed.query)
    for param in ("jk", "vjk"):
        if query.get(param):
            return query[param][0]
    return None


def naukri_job_id(url: str) -> str | None:
    parsed = urlparse(url)
    if not parsed.netloc.lower().endswith("naukri.com"):
        return None
    match = _NAUKRI_PATH_ID.search(parsed.path)
    return match.group(1) if match else None


def ats_job_id(url: str) -> str | None:
    """Return a stable '<ats>:<tenant>:<id>' for Greenhouse/Lever URLs, else None."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    gh_jid = parse_qs(parsed.query).get("gh_jid")
    if gh_jid and gh_jid[0].isdigit():
        return f"greenhouse:{host}:{gh_jid[0]}"
    if host.endswith("greenhouse.io"):
        match = _GREENHOUSE_PATH_ID.search(parsed.path)
        if match:
            return f"greenhouse:{match.group(1)}:{match.group(2)}"
    if host == "jobs.lever.co":
        match = _LEVER_PATH_ID.search(parsed.path)
        if match:
            return f"lever:{match.group(1)}:{match.group(2)}"
    return None


def normalize_url(url: str) -> str:
    """Lower-case host, drop fragment and tracking params, sort remaining params."""
    parsed = urlparse(url)
    kept = sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
    )
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", urlencode(kept), ""))


def _norm_text(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", text.casefold())
    return " ".join(cleaned.split())


def cross_key(company: str | None, title: str | None, location: str | None) -> str | None:
    """Cross-source similarity key. None when company or title is unknown."""
    if not company or not title:
        return None
    return f"{_norm_text(company)}|{_norm_text(title)}|{_norm_text(location or '')}"


def dedupe_key(source: str, url: str) -> str:
    """Unique identity of a posting: source job ID, then ATS job ID, then normalized URL."""
    if source == "linkedin" or "linkedin.com" in _host(url):
        job_id = linkedin_job_id(url)
        if job_id:
            return f"linkedin:{job_id}"
    if source == "indeed" or "indeed." in _host(url):
        job_key = indeed_job_key(url)
        if job_key:
            return f"indeed:{job_key}"
    if source == "naukri" or "naukri.com" in _host(url):
        job_id = naukri_job_id(url)
        if job_id:
            return f"naukri:{job_id}"
    ats_id = ats_job_id(url)
    if ats_id:
        return f"ats:{ats_id}"
    return f"url:{normalize_url(url)}"
```

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run pytest tests/test_urls.py -v`
Expected: `13 passed`.

- [ ] **Step 5: Commit**

```bash
git add src/jobagent/urls.py tests/test_urls.py
git commit -m "feat: job-id extraction, url normalization and dedupe keys"
```

---

### Task 3: Lead model, database tables and repositories

**Files:**
- Create: `src/jobagent/models.py`
- Create: `src/jobagent/db/__init__.py` (empty), `src/jobagent/db/tables.py`, `src/jobagent/db/session.py`, `src/jobagent/db/repo.py`
- Test: `tests/test_repo.py`

**Interfaces:**
- Consumes (from Task 2): `dedupe_key`, `cross_key`, `linkedin_job_id`, `indeed_job_key`, `naukri_job_id`.
- Produces:
  - `JobLead(source, url, title=None, company=None, location=None, email_id=None)` where `source` is `"linkedin" | "indeed" | "naukri" | "company"`.
  - Tables `JobLeadRow`, `RunRow`; `Base`; `utcnow()`.
  - `make_engine(url) -> Engine`; `session_scope(engine)` (context manager yielding a `Session`; commits on success, rolls back on error).
  - `LeadRepo(session)`: `add_lead(lead) -> tuple[JobLeadRow | None, "new" | "duplicate"]`, `leads_missing_jd(source="linkedin", *, max_age_days=7)`, `set_jd(lead, status, text=None)`, `fill_missing_details(lead, *, title=None, company=None)`.
  - `RunRepo(session)`: `start() -> RunRow`, `last_success_start() -> datetime | None`, `finish(run, status)`.
- Design notes: a lead whose `dedupe_key` already exists is a duplicate. A lead with a new `dedupe_key` but the same company/title/location as an earlier lead is inserted with `possible_duplicate_of` set (it is not dropped, because different teams can share a title); later stages skip flagged leads.


- [ ] **Step 1: Create the package directory and the lead model**

```bash
mkdir -p src/jobagent/db
touch src/jobagent/db/__init__.py
```

Create `src/jobagent/models.py`:

```python
from typing import Literal

from pydantic import BaseModel

Source = Literal["linkedin", "indeed", "naukri", "company"]


class JobLead(BaseModel):
    """A job found in an alert email, before any evaluation."""

    source: Source
    url: str
    title: str | None = None
    company: str | None = None
    location: str | None = None
    email_id: str | None = None
```

- [ ] **Step 2: Write the failing tests**

Create `tests/test_repo.py`:

```python
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from jobagent.db.repo import LeadRepo, RunRepo
from jobagent.db.tables import Base
from jobagent.models import JobLead


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _lead(**kw):
    base = dict(
        source="linkedin",
        url="https://www.linkedin.com/jobs/view/3812345678/?trackingId=a",
        title="Python Developer",
        company="Acme",
        location="Bengaluru",
    )
    return JobLead(**{**base, **kw})


def test_add_lead_new_then_duplicate_same_job_different_tracking(session):
    repo = LeadRepo(session)
    row, outcome = repo.add_lead(_lead())
    assert outcome == "new" and row.external_job_id == "3812345678"
    row2, outcome2 = repo.add_lead(
        _lead(url="https://www.linkedin.com/comm/jobs/view/3812345678?trk=x")
    )
    assert outcome2 == "duplicate" and row2 is None


def test_same_company_title_location_other_source_is_flagged_not_dropped(session):
    repo = LeadRepo(session)
    first, _ = repo.add_lead(_lead())
    second, outcome = repo.add_lead(
        _lead(source="indeed", url="https://in.indeed.com/viewjob?jk=abc123")
    )
    session.flush()
    assert outcome == "new"
    assert second.possible_duplicate_of == first.id


def test_leads_missing_jd_skips_flagged_duplicates(session):
    repo = LeadRepo(session)
    first, _ = repo.add_lead(_lead())
    repo.add_lead(_lead(url="https://www.linkedin.com/jobs/view/3999999999/"))  # same cross key
    session.flush()
    pending = repo.leads_missing_jd("linkedin")
    assert [r.id for r in pending] == [first.id]


def test_set_jd_marks_fetched(session):
    repo = LeadRepo(session)
    row, _ = repo.add_lead(_lead())
    repo.set_jd(row, "fetched", "Great job")
    assert row.jd_status == "fetched" and row.jd_text == "Great job" and row.jd_fetched_at


def test_run_repo_last_success_start(session):
    runs = RunRepo(session)
    assert runs.last_success_start() is None
    failed = runs.start()
    runs.finish(failed, "failed")
    ok = runs.start()
    runs.finish(ok, "succeeded")
    session.flush()
    assert runs.last_success_start() is not None


def test_leads_missing_jd_ignores_leads_older_than_cap(session):
    repo = LeadRepo(session)
    old, _ = repo.add_lead(_lead())
    old.first_seen = old.first_seen - timedelta(days=8)
    fresh, _ = repo.add_lead(
        _lead(url="https://www.linkedin.com/jobs/view/3999999999/", title="Other")
    )
    session.flush()
    assert [r.id for r in repo.leads_missing_jd("linkedin", max_age_days=7)] == [fresh.id]


def test_fill_missing_details_sets_fields_and_cross_key(session):
    repo = LeadRepo(session)
    row, _ = repo.add_lead(_lead(title=None, company=None, location="Pune"))
    assert row.cross_key is None
    repo.fill_missing_details(row, title="Data Engineer", company="Initech")
    assert (row.title, row.company) == ("Data Engineer", "Initech")
    assert row.cross_key == "initech|data engineer|pune"
    repo.fill_missing_details(row, title="Ignored", company="Ignored")
    assert (row.title, row.company) == ("Data Engineer", "Initech")
```

- [ ] **Step 3: Run them to verify they fail**

Run: `uv run pytest tests/test_repo.py -v`
Expected: ERROR collecting: `ModuleNotFoundError: No module named 'jobagent.db.repo'`.

- [ ] **Step 4: Implement the tables**

Create `src/jobagent/db/tables.py`:

```python
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class JobLeadRow(Base):
    __tablename__ = "job_leads"
    __table_args__ = (UniqueConstraint("dedupe_key", name="uq_job_leads_dedupe_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    email_id: Mapped[str | None] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    external_job_id: Mapped[str | None] = mapped_column(String(100))
    company: Mapped[str | None] = mapped_column(String(300))
    title: Mapped[str | None] = mapped_column(String(300))
    location: Mapped[str | None] = mapped_column(String(300))
    dedupe_key: Mapped[str] = mapped_column(String(600))
    cross_key: Mapped[str | None] = mapped_column(String(700), index=True)
    possible_duplicate_of: Mapped[int | None] = mapped_column(ForeignKey("job_leads.id"))
    # pending | fetched | failed | unavailable
    jd_status: Mapped[str] = mapped_column(String(20), default="pending")
    jd_text: Mapped[str | None] = mapped_column(Text)
    jd_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RunRow(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # running | succeeded | failed
    status: Mapped[str] = mapped_column(String(20), default="running")
    emails_scanned: Mapped[int] = mapped_column(Integer, default=0)
    leads_found: Mapped[int] = mapped_column(Integer, default=0)
    leads_new: Mapped[int] = mapped_column(Integer, default=0)
    leads_duplicate: Mapped[int] = mapped_column(Integer, default=0)
    jds_fetched: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list] = mapped_column(JSON, default=list)
```

- [ ] **Step 5: Implement the session helpers**

Create `src/jobagent/db/session.py`:

```python
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_engine(url: str) -> Engine:
    # pool_pre_ping: Neon scales to zero and may drop idle connections.
    return create_engine(url, pool_pre_ping=True)


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """One transaction per `with` block. Commits on success, rolls back on error."""
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
```

- [ ] **Step 6: Implement the repositories**

Create `src/jobagent/db/repo.py`:

```python
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobagent.db.tables import JobLeadRow, RunRow, utcnow
from jobagent.models import JobLead
from jobagent.urls import (
    cross_key,
    dedupe_key,
    indeed_job_key,
    linkedin_job_id,
    naukri_job_id,
)

AddOutcome = Literal["new", "duplicate"]


def _external_id(lead: JobLead) -> str | None:
    return linkedin_job_id(lead.url) or indeed_job_key(lead.url) or naukri_job_id(lead.url)


class LeadRepo:
    def __init__(self, session: Session):
        self.session = session

    def add_lead(self, lead: JobLead) -> tuple[JobLeadRow | None, AddOutcome]:
        """Insert a lead unless its dedupe_key already exists.

        A different posting with the same company/title/location is still inserted, but is
        flagged through possible_duplicate_of so later stages can skip it.
        """
        key = dedupe_key(lead.source, lead.url)
        if self.session.scalar(select(JobLeadRow.id).where(JobLeadRow.dedupe_key == key)):
            return None, "duplicate"

        cross = cross_key(lead.company, lead.title, lead.location)
        possible_dup = None
        if cross:
            possible_dup = self.session.scalar(
                select(JobLeadRow.id).where(JobLeadRow.cross_key == cross).order_by(JobLeadRow.id)
            )

        row = JobLeadRow(
            source=lead.source,
            email_id=lead.email_id,
            url=lead.url,
            external_job_id=_external_id(lead),
            company=lead.company,
            title=lead.title,
            location=lead.location,
            dedupe_key=key,
            cross_key=cross,
            possible_duplicate_of=possible_dup,
        )
        try:
            with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError:
            return None, "duplicate"
        return row, "new"

    def leads_missing_jd(
        self, source: str = "linkedin", *, max_age_days: int = 7
    ) -> list[JobLeadRow]:
        """Leads whose JD is still pending. Old leads stop being retried after max_age_days."""
        cutoff = utcnow() - timedelta(days=max_age_days)
        return list(
            self.session.scalars(
                select(JobLeadRow)
                .where(JobLeadRow.source == source, JobLeadRow.jd_status == "pending")
                .where(JobLeadRow.possible_duplicate_of.is_(None))
                .where(JobLeadRow.first_seen >= cutoff)
                .order_by(JobLeadRow.id)
            )
        )

    def set_jd(self, lead: JobLeadRow, status: str, text: str | None = None) -> None:
        lead.jd_status = status
        lead.jd_text = text
        lead.jd_fetched_at = utcnow()

    def fill_missing_details(
        self, lead: JobLeadRow, *, title: str | None = None, company: str | None = None
    ) -> None:
        """Use details from the JD page when the alert email did not include them."""
        lead.title = lead.title or title
        lead.company = lead.company or company
        lead.cross_key = lead.cross_key or cross_key(lead.company, lead.title, lead.location)


class RunRepo:
    def __init__(self, session: Session):
        self.session = session

    def start(self) -> RunRow:
        run = RunRow()
        self.session.add(run)
        self.session.flush()
        return run

    def last_success_start(self) -> datetime | None:
        value = self.session.scalar(
            select(RunRow.started_at)
            .where(RunRow.status == "succeeded")
            .order_by(RunRow.started_at.desc())
            .limit(1)
        )
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value

    def finish(self, run: RunRow, status: str) -> None:
        run.status = status
        run.finished_at = utcnow()
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `uv run pytest tests/test_repo.py -v`
Expected: `7 passed`.

- [ ] **Step 8: Commit**

```bash
git add src/jobagent/models.py src/jobagent/db tests/test_repo.py
git commit -m "feat: lead model, tables and repositories with dedupe"
```

---

### Task 4: Alembic migration for Neon

**Files:**
- Create: `alembic.ini`, `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001_initial.py`
- Test: `tests/test_migrations.py`

**Interfaces:**
- Consumes (from Task 3): `Base.metadata`. From Task 1: `Settings().database_url` (used only when `sqlalchemy.url` is not set in the Alembic config).
- Produces: `alembic upgrade head` creates `job_leads` (with `uq_job_leads_dedupe_key` and `ix_job_leads_cross_key`) and `runs`. The test guarantees the migration never drifts from the models.


- [ ] **Step 1: Write the failing test**

Create `tests/test_migrations.py`:

```python
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine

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
```

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/test_migrations.py -v`
Expected: FAIL with `alembic.util.exc.CommandError: No 'script_location' key found in configuration.`

- [ ] **Step 3: Add the Alembic configuration**

Create `alembic.ini`:

```ini
[alembic]
script_location = %(here)s/migrations
# The URL comes from JOBAGENT_DATABASE_URL (see migrations/env.py). Leave empty.
sqlalchemy.url =

[loggers]
keys = root

[handlers]
keys = console

[formatters]
keys = generic

[logger_root]
level = WARNING
handlers = console

[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
formatter = generic

[formatter_generic]
format = %(levelname)-5.5s [%(name)s] %(message)s
```

Create `migrations/env.py`:

```python
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from jobagent.db.tables import Base
from jobagent.settings import Settings

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _url() -> str:
    return config.get_main_option("sqlalchemy.url") or Settings().database_url


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
```

Create `migrations/script.py.mako`:

```mako
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}
"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = ${repr(branch_labels)}
depends_on = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
```

- [ ] **Step 4: Add the initial migration**

Create `migrations/versions/0001_initial.py`:

```python
"""initial: job_leads and runs

Revision ID: 0001
Revises:
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_leads",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("email_id", sa.String(64)),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("external_job_id", sa.String(100)),
        sa.Column("company", sa.String(300)),
        sa.Column("title", sa.String(300)),
        sa.Column("location", sa.String(300)),
        sa.Column("dedupe_key", sa.String(600), nullable=False),
        sa.Column("cross_key", sa.String(700)),
        sa.Column("possible_duplicate_of", sa.Integer(), sa.ForeignKey("job_leads.id")),
        sa.Column("jd_status", sa.String(20), nullable=False),
        sa.Column("jd_text", sa.Text()),
        sa.Column("jd_fetched_at", sa.DateTime(timezone=True)),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dedupe_key", name="uq_job_leads_dedupe_key"),
    )
    op.create_index("ix_job_leads_cross_key", "job_leads", ["cross_key"])
    op.create_table(
        "runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("emails_scanned", sa.Integer(), nullable=False),
        sa.Column("leads_found", sa.Integer(), nullable=False),
        sa.Column("leads_new", sa.Integer(), nullable=False),
        sa.Column("leads_duplicate", sa.Integer(), nullable=False),
        sa.Column("jds_fetched", sa.Integer(), nullable=False),
        sa.Column("errors", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("runs")
    op.drop_index("ix_job_leads_cross_key", table_name="job_leads")
    op.drop_table("job_leads")
```

- [ ] **Step 5: Run the test to verify it passes**

Run: `uv run pytest tests/test_migrations.py -v`
Expected: `1 passed` (the migrated SQLite schema matches the models).

- [ ] **Step 6: Commit**

```bash
git add alembic.ini migrations tests/test_migrations.py
git commit -m "feat: initial alembic migration"
```

---

### Task 5: Alert email parsers

**Files:**
- Create: `src/jobagent/ingest/__init__.py` (empty), `src/jobagent/ingest/parsers/__init__.py`, `src/jobagent/ingest/parsers/base.py`, `src/jobagent/ingest/parsers/sources.py`
- Create fixtures: `tests/fixtures/linkedin_alert.html`, `indeed_alert.html`, `naukri_alert.html`, `company_alert.html`
- Test: `tests/test_parsers.py`

**Interfaces:**
- Consumes: `JobLead` (Task 3); `linkedin_job_id`, `indeed_job_key`, `naukri_job_id`, `ats_job_id`, `normalize_url` (Task 2).
- Produces: `parse_email(sender: str, html: str, email_id: str | None = None) -> list[JobLead]`. The sender's domain picks the parser (`linkedin.com`, `indeed.*`, `naukri.com`, otherwise the generic company parser). LinkedIn leads get the canonical URL `https://www.linkedin.com/jobs/view/<id>/`.
- Approach: link-based. One lead per distinct job ID among the email's links. Title comes from the link text, and company and location come from the text around the link. Links are unwrapped from click trackers (`?url=...`). Tracking parameters are removed.
- **Caveat:** the fixtures are synthetic. Step 7 adds a real alert email per source, so the parsers are checked against your actual layout.


- [ ] **Step 1: Create the package directories**

```bash
mkdir -p src/jobagent/ingest/parsers tests/fixtures
touch src/jobagent/ingest/__init__.py
```

- [ ] **Step 2: Add the fixtures**

Create `tests/fixtures/linkedin_alert.html`:

```html
<html><body>
<table>
  <tr><td><h2>5 new jobs for "python developer"</h2></td></tr>
  <tr>
    <td>
      <a href="https://www.linkedin.com/comm/jobs/view/3812345678?trackingId=abc&amp;refId=x&amp;trk=eml">
        <img src="logo.png" alt="">
      </a>
    </td>
    <td>
      <a href="https://www.linkedin.com/comm/jobs/view/3812345678?trackingId=abc&amp;refId=x&amp;trk=eml">Senior Python Developer</a>
      <p>Acme Corp · Bengaluru, Karnataka, India</p>
      <a href="https://www.linkedin.com/comm/jobs/view/3812345678?trackingId=abc&amp;trk=eml">View job</a>
    </td>
  </tr>
  <tr>
    <td>
      <a href="https://www.linkedin.com/comm/jobs/view/3999999999?trackingId=def&amp;trk=eml">Backend Engineer</a>
      <p>Globex</p>
      <p>Hyderabad, Telangana, India</p>
    </td>
  </tr>
  <tr><td><a href="https://www.linkedin.com/comm/jobs/search?keywords=python">See all jobs</a></td></tr>
  <tr><td><a href="https://www.linkedin.com/e/v2?e=unsub">Unsubscribe</a></td></tr>
</table>
</body></html>
```

Create `tests/fixtures/indeed_alert.html`:

```html
<html><body>
<div>
  <div class="job">
    <a href="https://in.indeed.com/rc/clk/dl?jk=abc123def456&amp;from=ja&amp;tk=zzz">Data Engineer</a>
    <div>Initech</div>
    <div>Pune, Maharashtra</div>
  </div>
  <div class="job">
    <a href="https://in.indeed.com/viewjob?jk=fff000aaa111&amp;tk=yyy">ML Engineer</a>
    <div>Umbrella</div>
    <div>Remote</div>
  </div>
  <a href="https://in.indeed.com/jobs?q=python">More jobs</a>
</div>
</body></html>
```

Create `tests/fixtures/naukri_alert.html`:

```html
<html><body>
<table>
  <tr>
    <td>
      <a href="https://www.naukri.com/job-listings-python-developer-acme-bengaluru-3-to-6-years-120125001234?src=jobAlert&amp;sid=1">Python Developer</a>
      <div>Acme Technologies</div>
      <div>Bengaluru</div>
    </td>
  </tr>
  <tr><td><a href="https://www.naukri.com/mnjuser/homepage">Go to profile</a></td></tr>
</table>
</body></html>
```

Create `tests/fixtures/company_alert.html`:

```html
<html><body>
<p>New roles at Acme:</p>
<ul>
  <li><a href="https://boards.greenhouse.io/acme/jobs/4455667788?utm_source=email">Platform Engineer</a></li>
  <li><a href="https://click.acme-mail.com/track?u=https%3A%2F%2Fjobs.lever.co%2Facme%2F0f1e2d3c-1111-2222-3333-444455556666&amp;x=1">SRE</a></li>
  <li><a href="https://acme.com/about">About us</a></li>
  <li><a href="https://acme.com/careers/preferences?token=1">Email preferences</a></li>
  <li><a href="mailto:hr@acme.com">Contact</a></li>
</ul>
</body></html>
```

- [ ] **Step 3: Write the failing tests**

Create `tests/test_parsers.py`:

```python
from pathlib import Path

from jobagent.ingest.parsers import parse_email

FIXTURES = Path(__file__).parent / "fixtures"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_linkedin_alert_extracts_one_lead_per_job_with_details():
    leads = parse_email(
        "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>", _html("linkedin_alert.html"), "m1"
    )
    assert [(lead.url, lead.title, lead.company, lead.location) for lead in leads] == [
        (
            "https://www.linkedin.com/jobs/view/3812345678/",
            "Senior Python Developer",
            "Acme Corp",
            "Bengaluru, Karnataka, India",
        ),
        (
            "https://www.linkedin.com/jobs/view/3999999999/",
            "Backend Engineer",
            "Globex",
            "Hyderabad, Telangana, India",
        ),
    ]
    assert all(lead.source == "linkedin" and lead.email_id == "m1" for lead in leads)


def test_indeed_alert():
    leads = parse_email("alert@indeed.com", _html("indeed_alert.html"))
    assert [(lead.title, lead.source) for lead in leads] == [
        ("Data Engineer", "indeed"),
        ("ML Engineer", "indeed"),
    ]
    assert (leads[0].company, leads[0].location) == ("Initech", "Pune, Maharashtra")
    assert (leads[1].company, leads[1].location) == ("Umbrella", "Remote")


def test_naukri_alert_strips_tracking():
    leads = parse_email("naukrialerts@naukri.com", _html("naukri_alert.html"))
    assert len(leads) == 1
    lead = leads[0]
    assert lead.url == (
        "https://www.naukri.com/job-listings-python-developer-acme-bengaluru-3-to-6-years-120125001234"
    )
    assert (lead.title, lead.company, lead.location) == (
        "Python Developer",
        "Acme Technologies",
        "Bengaluru",
    )


def test_company_alert_finds_ats_links_and_unwraps_redirects():
    leads = parse_email("jobs@acme.com", _html("company_alert.html"))
    assert [(lead.title, lead.url) for lead in leads] == [
        ("Platform Engineer", "https://boards.greenhouse.io/acme/jobs/4455667788"),
        ("SRE", "https://jobs.lever.co/acme/0f1e2d3c-1111-2222-3333-444455556666"),
    ]
    assert all(lead.source == "company" for lead in leads)


def test_empty_html_returns_no_leads():
    assert parse_email("alerts@linkedin.com", "<html></html>") == []
```

- [ ] **Step 4: Run them to verify they fail**

Run: `uv run pytest tests/test_parsers.py -v`
Expected: ERROR collecting: `ModuleNotFoundError: No module named 'jobagent.ingest.parsers'`.

- [ ] **Step 5: Implement the parsers**

Create `src/jobagent/ingest/parsers/base.py`:

```python
"""Shared helpers for turning an alert email's HTML into JobLead objects."""

from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup, Tag

from jobagent.models import JobLead, Source

# Link texts that are buttons, not job titles.
BUTTON_TEXTS = {
    "", "view job", "view jobs", "apply", "apply now", "see job", "see all jobs",
    "view all jobs", "view details", "easy apply",
}  # fmt: skip
_REDIRECT_PARAMS = ("url", "u", "redirect", "target", "dest")


def unwrap_redirect(href: str) -> str:
    """If href is a click-tracker that carries the real URL in a query param, return that."""
    query = parse_qs(urlparse(href).query)
    for param in _REDIRECT_PARAMS:
        for value in query.get(param, []):
            decoded = unquote(value)
            if decoded.startswith("http"):
                return decoded
    return href


def _details(
    anchor: Tag, title: str, job_id_of: Callable[[str], str | None]
) -> tuple[str | None, str | None]:
    """Best-effort company and location from the text around a job link."""
    node: Tag | None = anchor
    for _ in range(5):
        node = node.parent if node is not None else None
        if node is None:
            break
        ids = {job_id_of(unwrap_redirect(a["href"])) for a in node.find_all("a", href=True)}
        if len(ids - {None}) > 1:
            break  # climbed into a container that holds several jobs
        lines = [
            line
            for line in node.get_text("\n", strip=True).split("\n")
            if line and line != title and line.lower() not in BUTTON_TEXTS
        ]
        if not lines:
            continue
        if " · " in lines[0]:
            company, _, location = lines[0].partition(" · ")
            return company.strip() or None, location.strip() or None
        company = lines[0]
        location = lines[1].lstrip("· ").strip() if len(lines) > 1 else None
        return company, location or None
    return None, None


def extract_leads(
    html: str,
    *,
    source: Source,
    email_id: str | None,
    job_id_of: Callable[[str], str | None],
    canonical_url: Callable[[str, str], str],
) -> list[JobLead]:
    """Find one lead per distinct job ID among the email's links.

    job_id_of(url) returns a job ID or None (None means "not a job link").
    canonical_url(job_id, original_url) returns the URL to store.
    """
    soup = BeautifulSoup(html, "lxml")
    found: dict[str, JobLead] = {}
    for anchor in soup.find_all("a", href=True):
        url = unwrap_redirect(anchor["href"])
        job_id = job_id_of(url)
        if not job_id:
            continue
        text = " ".join(anchor.get_text(" ", strip=True).split())
        is_title = text.lower() not in BUTTON_TEXTS
        existing = found.get(job_id)
        if existing is not None and (existing.title or not is_title):
            continue
        title = text if is_title else None
        company, location = _details(anchor, text, job_id_of) if is_title else (None, None)
        found[job_id] = JobLead(
            source=source,
            url=canonical_url(job_id, url),
            title=title,
            company=company,
            location=location,
            email_id=email_id,
        )
    return list(found.values())
```

Create `src/jobagent/ingest/parsers/sources.py`:

```python
from urllib.parse import urlparse

from jobagent.ingest.parsers.base import extract_leads
from jobagent.models import JobLead
from jobagent.urls import (
    ats_job_id,
    indeed_job_key,
    linkedin_job_id,
    naukri_job_id,
    normalize_url,
)

_NOT_JOB_PATH_HINTS = ("unsubscribe", "preferences", "optout", "opt-out", "privacy", "settings")
_JOB_PATH_HINTS = ("/job", "/career", "/position", "/opening", "/vacanc")


def parse_linkedin(html: str, email_id: str | None = None) -> list[JobLead]:
    return extract_leads(
        html,
        source="linkedin",
        email_id=email_id,
        job_id_of=linkedin_job_id,
        canonical_url=lambda job_id, _url: f"https://www.linkedin.com/jobs/view/{job_id}/",
    )


def parse_indeed(html: str, email_id: str | None = None) -> list[JobLead]:
    return extract_leads(
        html,
        source="indeed",
        email_id=email_id,
        job_id_of=indeed_job_key,
        canonical_url=lambda _job_id, url: url,
    )


def parse_naukri(html: str, email_id: str | None = None) -> list[JobLead]:
    return extract_leads(
        html,
        source="naukri",
        email_id=email_id,
        job_id_of=naukri_job_id,
        canonical_url=lambda _job_id, url: normalize_url(url),
    )


def _company_job_id(url: str) -> str | None:
    """Treat a link as a job link if it is a known ATS URL or its path looks like a job page."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return None
    lowered = url.lower()
    if any(hint in lowered for hint in _NOT_JOB_PATH_HINTS):
        return None
    ats_id = ats_job_id(url)
    if ats_id:
        return ats_id
    if any(hint in parsed.path.lower() for hint in _JOB_PATH_HINTS) and len(parsed.path) > 8:
        return normalize_url(url)
    return None


def parse_company(html: str, email_id: str | None = None) -> list[JobLead]:
    return extract_leads(
        html,
        source="company",
        email_id=email_id,
        job_id_of=_company_job_id,
        canonical_url=lambda _job_id, url: normalize_url(url),
    )
```

Create `src/jobagent/ingest/parsers/__init__.py`:

```python
from jobagent.ingest.parsers.sources import (
    parse_company,
    parse_indeed,
    parse_linkedin,
    parse_naukri,
)
from jobagent.models import JobLead


def parse_email(sender: str, html: str, email_id: str | None = None) -> list[JobLead]:
    """Pick a parser from the sender's domain. Unknown senders use the generic company parser."""
    domain = sender.lower().rsplit("@", 1)[-1].rstrip("> ")
    if domain.endswith("linkedin.com"):
        return parse_linkedin(html, email_id)
    if "indeed." in domain:
        return parse_indeed(html, email_id)
    if domain.endswith("naukri.com"):
        return parse_naukri(html, email_id)
    return parse_company(html, email_id)
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `uv run pytest tests/test_parsers.py -v`
Expected: `5 passed`.

- [ ] **Step 7: Check against your real alert emails**

In Gmail, open one real alert from each source, choose **Show original**, and save the HTML part to `tests/fixtures/real_<source>_alert.html` (remove personal data). Then run a quick check:

```bash
uv run python - <<'EOF'
from pathlib import Path
from jobagent.ingest.parsers import parse_email
for name, sender in [('linkedin', 'x@linkedin.com'), ('indeed', 'x@indeed.com'), ('naukri', 'x@naukri.com')]:
    path = Path(f'tests/fixtures/real_{name}_alert.html')
    if path.exists():
        for lead in parse_email(sender, path.read_text()):
            print(name, lead.title, '|', lead.company, '|', lead.location, '|', lead.url)
EOF
```

Expected: each real email prints one line per job with a sensible title, company, location and URL. If a source prints nothing, or the company and location are wrong, adjust `_details` in `base.py` or the link rules in `sources.py`. Then add a regression test that asserts the corrected values for the real fixture (the same shape as `test_linkedin_alert_extracts_one_lead_per_job_with_details`).

- [ ] **Step 8: Commit**

```bash
git add src/jobagent/ingest tests/fixtures tests/test_parsers.py
git commit -m "feat: alert email parsers for linkedin, indeed, naukri and company"
```

---

### Task 6: LinkedIn guest job-description client

**Files:**
- Create: `src/jobagent/jd/__init__.py` (empty), `src/jobagent/jd/linkedin_guest.py`
- Create fixture: `tests/fixtures/linkedin_guest_job.html`
- Test: `tests/test_linkedin_guest.py`

**Interfaces:**
- Produces:
  - `GuestJob(description: str, title: str | None, company: str | None, criteria: dict[str, str])`
  - `FetchError(Exception)`: transient failure; retry on a later run.
  - `parse_guest_html(html: str) -> GuestJob | None`
  - `LinkedInGuestClient(http=None, *, min_interval=6.0, retry_wait=None, sleep=time.sleep, clock=time.monotonic)` with `fetch(job_id: str) -> GuestJob | None`. It returns `None` when the posting is gone (404/410) or has no description. It raises `FetchError` after 3 attempts on 429/999/5xx/network errors. Requests are spaced at least `min_interval` seconds apart.
- Endpoint: `https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/<job_id>` (public, no login, unofficial). The description is in `.show-more-less-html__markup`.


- [ ] **Step 1: Create the package and fixture**

```bash
mkdir -p src/jobagent/jd
touch src/jobagent/jd/__init__.py
```

Create `tests/fixtures/linkedin_guest_job.html`:

```html
<html><body>
<section class="top-card-layout">
  <h2 class="top-card-layout__title">Senior Python Developer</h2>
  <a class="topcard__org-name-link" href="https://www.linkedin.com/company/acme">Acme Corp</a>
</section>
<div class="show-more-less-html__markup">
  <p>We are hiring a Senior Python Developer.</p>
  <ul><li>5+ years of Python</li><li>Experience with PostgreSQL</li></ul>
</div>
<ul class="description__job-criteria-list">
  <li class="description__job-criteria-item">
    <h3 class="description__job-criteria-subheader">Seniority level</h3>
    <span class="description__job-criteria-text description__job-criteria-text--criteria">Mid-Senior level</span>
  </li>
  <li class="description__job-criteria-item">
    <h3 class="description__job-criteria-subheader">Employment type</h3>
    <span class="description__job-criteria-text description__job-criteria-text--criteria">Full-time</span>
  </li>
</ul>
</body></html>
```

- [ ] **Step 2: Write the failing tests**

Create `tests/test_linkedin_guest.py`:

```python
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from jobagent.jd.linkedin_guest import FetchError, LinkedInGuestClient, parse_guest_html

HTML = (Path(__file__).parent / "fixtures" / "linkedin_guest_job.html").read_text()
URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/3812345678"


def _client(**kw):
    return LinkedInGuestClient(
        httpx.Client(), min_interval=0, retry_wait=wait_none(), sleep=lambda _s: None, **kw
    )


def test_parse_guest_html():
    job = parse_guest_html(HTML)
    assert job is not None
    assert "We are hiring a Senior Python Developer." in job.description
    assert "5+ years of Python" in job.description
    assert job.title == "Senior Python Developer"
    assert job.company == "Acme Corp"
    assert job.criteria == {"Seniority level": "Mid-Senior level", "Employment type": "Full-time"}


def test_parse_guest_html_without_description_is_none():
    assert parse_guest_html("<html><body>Sign in</body></html>") is None


@respx.mock
def test_fetch_success():
    respx.get(URL).respond(200, text=HTML)
    job = _client().fetch("3812345678")
    assert job and job.title == "Senior Python Developer"


@respx.mock
def test_fetch_gone_returns_none():
    respx.get(URL).respond(404)
    assert _client().fetch("3812345678") is None


@respx.mock
def test_fetch_retries_then_succeeds():
    route = respx.get(URL).mock(side_effect=[httpx.Response(429), httpx.Response(200, text=HTML)])
    assert _client().fetch("3812345678") is not None
    assert route.call_count == 2


@respx.mock
def test_fetch_gives_up_after_three_attempts():
    route = respx.get(URL).respond(429)
    with pytest.raises(FetchError):
        _client().fetch("3812345678")
    assert route.call_count == 3


@respx.mock
def test_throttle_sleeps_between_requests():
    respx.get(URL).respond(200, text=HTML)
    sleeps: list[float] = []
    now = [100.0]
    client = LinkedInGuestClient(
        httpx.Client(),
        min_interval=6.0,
        retry_wait=wait_none(),
        sleep=sleeps.append,
        clock=lambda: now[0],
    )
    client.fetch("3812345678")
    now[0] += 2.0
    client.fetch("3812345678")
    assert sleeps == [pytest.approx(4.0)]
```

- [ ] **Step 3: Run them to verify they fail**

Run: `uv run pytest tests/test_linkedin_guest.py -v`
Expected: ERROR collecting: `ModuleNotFoundError: No module named 'jobagent.jd.linkedin_guest'`.

- [ ] **Step 4: Implement the client**

Create `src/jobagent/jd/linkedin_guest.py`:

```python
"""Fetch a public LinkedIn job description by job ID, without logging in.

This uses LinkedIn's unauthenticated guest endpoint. It is unofficial and may change, so every
failure degrades gracefully: `None` means the posting is gone, `FetchError` means "try again later".
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from bs4 import BeautifulSoup
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)
from tenacity.wait import wait_base

GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
_HEADERS = {"User-Agent": "Mozilla/5.0 (personal job-alert triage script)"}


class FetchError(Exception):
    """Transient failure (rate limit, network, 5xx). The caller should retry on a later run."""


@dataclass
class GuestJob:
    description: str
    title: str | None = None
    company: str | None = None
    criteria: dict[str, str] = field(default_factory=dict)


def _text(node) -> str | None:
    if node is None:
        return None
    value = " ".join(node.get_text(" ", strip=True).split())
    return value or None


def parse_guest_html(html: str) -> GuestJob | None:
    """Return None when the page has no job description."""
    soup = BeautifulSoup(html, "lxml")
    body = soup.select_one(".show-more-less-html__markup")
    if body is None:
        return None
    description = body.get_text("\n", strip=True)
    if not description:
        return None
    criteria: dict[str, str] = {}
    for item in soup.select(".description__job-criteria-item"):
        key = _text(item.select_one(".description__job-criteria-subheader"))
        value = _text(item.select_one(".description__job-criteria-text"))
        if key and value:
            criteria[key] = value
    return GuestJob(
        description=description,
        title=_text(soup.select_one(".top-card-layout__title")),
        company=_text(soup.select_one(".topcard__org-name-link, .top-card-layout__card a")),
        criteria=criteria,
    )


class LinkedInGuestClient:
    def __init__(
        self,
        http: httpx.Client | None = None,
        *,
        min_interval: float = 6.0,
        retry_wait: wait_base | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._http = http or httpx.Client(timeout=20.0, headers=_HEADERS, follow_redirects=True)
        self._min_interval = min_interval
        self._retry_wait = retry_wait or wait_exponential(multiplier=2, max=30)
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    def _throttle(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _get(self, job_id: str) -> httpx.Response:
        self._throttle()
        try:
            response = self._http.get(GUEST_URL.format(job_id=job_id))
        except httpx.TransportError as exc:
            raise FetchError(f"network error: {exc}") from exc
        if response.status_code in (429, 999) or response.status_code >= 500:
            raise FetchError(f"LinkedIn returned {response.status_code}")
        return response

    def fetch(self, job_id: str) -> GuestJob | None:
        """GuestJob on success; None if the posting is gone or has no description."""
        retrying = Retrying(
            retry=retry_if_exception_type(FetchError),
            stop=stop_after_attempt(3),
            wait=self._retry_wait,
            reraise=True,
        )
        response = retrying(self._get, job_id)
        if response.status_code in (404, 410):
            return None
        if response.status_code != 200:
            raise FetchError(f"unexpected status {response.status_code}")
        return parse_guest_html(response.text)
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_linkedin_guest.py -v`
Expected: `7 passed`.

- [ ] **Step 6: Check one real posting (manual, one request)**

Pick one real job ID from a LinkedIn alert and run:

```bash
uv run python -c "from jobagent.jd.linkedin_guest import LinkedInGuestClient as C; j = C().fetch('<JOB_ID>'); print(j.title, '|', j.company, '|', j.criteria); print(j.description[:300])"
```

Expected: the title, company, criteria and the first 300 characters of the JD. If it prints `None` for a live posting, the page markup has changed. Save the response HTML, update the selectors in `parse_guest_html`, and add it as a new fixture with a test.

- [ ] **Step 7: Commit**

```bash
git add src/jobagent/jd tests/fixtures/linkedin_guest_job.html tests/test_linkedin_guest.py
git commit -m "feat: throttled linkedin guest jd client"
```

---

### Task 7: Gmail client

**Files:**
- Create: `src/jobagent/ingest/gmail.py`
- Test: `tests/test_gmail.py`

**Interfaces:**
- Produces:
  - `EmailMessage(id: str, sender: str, subject: str, html: str)`
  - `EmailSource` (Protocol): `fetch(query: str) -> list[EmailMessage]`
  - `GmailClient(service)` implementing `EmailSource`. It paginates `messages.list`, then fetches each message in full and keeps the first `text/html` part, including nested multiparts. Messages with no HTML part are skipped.
  - `authorize(credentials_file, token_file) -> Credentials` (one-time interactive OAuth, local machine only) and `build_client(token_file) -> GmailClient` (refreshes the token; tolerates a read-only token file).
  - Scope is `gmail.readonly` only.


- [ ] **Step 1: Write the failing test**

Create `tests/test_gmail.py`:

```python
import base64

from jobagent.ingest.gmail import GmailClient


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class _Exec:
    def __init__(self, value):
        self._value = value

    def execute(self):
        return self._value


class FakeMessages:
    def __init__(self):
        self.list_calls = []
        self.pages = {
            None: {"messages": [{"id": "m1"}], "nextPageToken": "p2"},
            "p2": {"messages": [{"id": "m2"}, {"id": "m3"}]},
        }
        self.bodies = {
            "m1": {
                "payload": {
                    "headers": [
                        {"name": "From", "value": "a@linkedin.com"},
                        {"name": "Subject", "value": "S1"},
                    ],
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": _b64("plain")}},
                        {"mimeType": "text/html", "body": {"data": _b64("<p>hello</p>")}},
                    ],
                }
            },
            "m2": {
                "payload": {
                    "headers": [{"name": "from", "value": "b@indeed.com"}],
                    "mimeType": "multipart/mixed",
                    "parts": [
                        {
                            "mimeType": "multipart/alternative",
                            "parts": [
                                {"mimeType": "text/html", "body": {"data": _b64("<b>nested</b>")}}
                            ],
                        }
                    ],
                }
            },
            "m3": {"payload": {"mimeType": "text/plain", "body": {"data": _b64("no html")}}},
        }

    def list(self, userId, q, pageToken=None):
        self.list_calls.append((q, pageToken))
        return _Exec(self.pages[pageToken])

    def get(self, userId, id, format):
        return _Exec(self.bodies[id])


class FakeService:
    def __init__(self):
        self.msgs = FakeMessages()

    def users(self):
        return self

    def messages(self):
        return self.msgs


def test_fetch_paginates_and_extracts_html():
    service = FakeService()
    emails = GmailClient(service).fetch("label:job-alerts after:1")
    assert service.msgs.list_calls == [
        ("label:job-alerts after:1", None),
        ("label:job-alerts after:1", "p2"),
    ]
    assert [(e.id, e.sender, e.html) for e in emails] == [
        ("m1", "a@linkedin.com", "<p>hello</p>"),
        ("m2", "b@indeed.com", "<b>nested</b>"),
    ]
    assert emails[0].subject == "S1"
```

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/test_gmail.py -v`
Expected: ERROR collecting: `ModuleNotFoundError: No module named 'jobagent.ingest.gmail'`.

- [ ] **Step 3: Implement the client**

Create `src/jobagent/ingest/gmail.py`:

```python
"""Read-only Gmail access: list alert emails matching a query and return their HTML bodies."""

import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


@dataclass
class EmailMessage:
    id: str
    sender: str
    subject: str
    html: str


class EmailSource(Protocol):
    def fetch(self, query: str) -> list[EmailMessage]: ...


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _find_html(part: dict[str, Any]) -> str | None:
    if part.get("mimeType") == "text/html" and part.get("body", {}).get("data"):
        return _decode(part["body"]["data"])
    for child in part.get("parts", []) or []:
        found = _find_html(child)
        if found:
            return found
    return None


def _header(message: dict[str, Any], name: str) -> str:
    for header in message.get("payload", {}).get("headers", []):
        if header["name"].lower() == name.lower():
            return header["value"]
    return ""


class GmailClient:
    def __init__(self, service: Any):
        self._service = service

    def fetch(self, query: str) -> list[EmailMessage]:
        messages = self._service.users().messages()
        ids: list[str] = []
        token: str | None = None
        while True:
            page = messages.list(userId="me", q=query, pageToken=token).execute()
            ids += [m["id"] for m in page.get("messages", [])]
            token = page.get("nextPageToken")
            if not token:
                break
        result = []
        for message_id in ids:
            message = messages.get(userId="me", id=message_id, format="full").execute()
            html = _find_html(message.get("payload", {}))
            if html:
                result.append(
                    EmailMessage(
                        id=message_id,
                        sender=_header(message, "From"),
                        subject=_header(message, "Subject"),
                        html=html,
                    )
                )
        return result


def authorize(credentials_file: str, token_file: str) -> Credentials:
    """One-time interactive OAuth flow. Run this on your own machine, not in the cloud."""
    flow = InstalledAppFlow.from_client_secrets_file(credentials_file, SCOPES)
    creds = flow.run_local_server(port=0)
    Path(token_file).parent.mkdir(parents=True, exist_ok=True)
    Path(token_file).write_text(creds.to_json())
    return creds


def build_client(token_file: str) -> GmailClient:
    """Create a client from a saved token file, refreshing the access token when needed."""
    creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        try:
            Path(token_file).write_text(creds.to_json())
        except OSError:
            pass  # read-only mount (e.g. a Cloud Run secret volume): refresh again next run
    return GmailClient(build("gmail", "v1", credentials=creds, cache_discovery=False))
```

- [ ] **Step 4: Run it to verify it passes**

Run: `uv run pytest tests/test_gmail.py -v`
Expected: `1 passed`.

- [ ] **Step 5: Commit**

```bash
git add src/jobagent/ingest/gmail.py tests/test_gmail.py
git commit -m "feat: read-only gmail client"
```

---

### Task 8: Ingest service, CLI and first real run

**Files:**
- Create: `src/jobagent/ingest/service.py`, `src/jobagent/cli.py`
- Test: `tests/test_ingest_service.py`
- Modify: `README.md` (add a "Local setup" section)

**Interfaces:**
- Consumes: `EmailSource`, `EmailMessage` (Task 7); `parse_email` (Task 5); `LeadRepo`, `RunRepo`, `RunRow` (Task 3); `LinkedInGuestClient`, `GuestJob`, `FetchError` (Task 6); `Settings` (Task 1); `session_scope`, `make_engine` (Task 3).
- Produces:
  - `build_query(label: str, since: datetime) -> str` (`label:<label> after:<epoch>`)
  - `run_ingest(session, emails, jd_source, *, label, first_run_lookback_days, now=None) -> RunRow`. It scans from the last successful run minus a 1-day overlap (or `now - lookback`), parses each email, adds leads (counting new vs duplicate), commits, then fetches missing LinkedIn JDs. After 3 consecutive fetch failures it stops the JD stage. Failed fetches stay `pending` and are retried for 7 days. It always records the run (`succeeded` or `failed`) and its error list.
  - CLI: `jobagent ingest` (exit code 0 on success, 1 on failure) and `jobagent gmail-auth`.


- [ ] **Step 1: Write the failing tests**

Create `tests/test_ingest_service.py`:

```python
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from jobagent.db.repo import RunRepo
from jobagent.db.tables import Base, JobLeadRow
from jobagent.ingest.gmail import EmailMessage
from jobagent.ingest.service import build_query, run_ingest
from jobagent.jd.linkedin_guest import FetchError, GuestJob

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class FakeEmails:
    def __init__(self, emails):
        self.emails = emails
        self.queries = []

    def fetch(self, query):
        self.queries.append(query)
        return self.emails


class FakeJD:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def fetch(self, job_id):
        self.calls.append(job_id)
        result = self.behaviour(job_id)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _emails():
    return [
        EmailMessage(
            "m1", "alerts@linkedin.com", "s", (FIXTURES / "linkedin_alert.html").read_text()
        ),
        EmailMessage("m2", "alert@indeed.com", "s", (FIXTURES / "indeed_alert.html").read_text()),
        EmailMessage(
            "m3", "alerts@linkedin.com", "s", (FIXTURES / "linkedin_alert.html").read_text()
        ),
    ]


def _ingest(session, emails, jd, **kw):
    return run_ingest(
        session, emails, jd, label="job-alerts", first_run_lookback_days=3, now=NOW, **kw
    )


def test_build_query():
    assert build_query("job-alerts", NOW) == f"label:job-alerts after:{int(NOW.timestamp())}"


def test_first_run_counts_dedupes_and_fetches_jds(session):
    emails = FakeEmails(_emails())
    jd = FakeJD(lambda _id: GuestJob(description="JD text", title="T", company="C"))
    run = _ingest(session, emails, jd)

    assert run.status == "succeeded"
    assert run.emails_scanned == 3
    assert run.leads_found == 6  # 2 + 2 + 2 (the same LinkedIn email arrived twice)
    assert run.leads_new == 4
    assert run.leads_duplicate == 2
    assert run.jds_fetched == 2
    assert emails.queries == [build_query("job-alerts", NOW - timedelta(days=3))]
    linkedin = session.scalars(select(JobLeadRow).where(JobLeadRow.source == "linkedin")).all()
    assert {r.jd_status for r in linkedin} == {"fetched"}
    assert {r.jd_text for r in linkedin} == {"JD text"}
    indeed = session.scalars(select(JobLeadRow).where(JobLeadRow.source == "indeed")).all()
    assert {r.jd_status for r in indeed} == {"pending"}  # JD fetch is LinkedIn-only in Stage 1


def test_second_run_scans_from_last_success_minus_overlap_and_adds_nothing(session):
    jd = FakeJD(lambda _id: GuestJob(description="JD"))
    _ingest(session, FakeEmails(_emails()), jd)
    last_start = RunRepo(session).last_success_start()
    assert last_start is not None

    second_emails = FakeEmails(_emails())
    run = run_ingest(
        session,
        second_emails,
        jd,
        label="job-alerts",
        first_run_lookback_days=3,
        now=NOW + timedelta(days=1),
    )
    assert run.leads_new == 0 and run.leads_duplicate == 6
    assert second_emails.queries == [build_query("job-alerts", last_start - timedelta(days=1))]


def test_gone_posting_marked_unavailable(session):
    run = _ingest(session, FakeEmails(_emails()), FakeJD(lambda _id: None))
    assert run.status == "succeeded" and run.jds_fetched == 0
    statuses = {
        r.jd_status
        for r in session.scalars(select(JobLeadRow).where(JobLeadRow.source == "linkedin"))
    }
    assert statuses == {"unavailable"}


def test_fetch_errors_leave_jd_pending_and_stop_after_three(session):
    emails = [
        EmailMessage(
            "m1",
            "alerts@linkedin.com",
            "s",
            "".join(
                f'<a href="https://www.linkedin.com/jobs/view/{i}">Job {i}</a>'
                for i in range(1000001, 1000006)
            ),
        )
    ]
    jd = FakeJD(lambda _id: FetchError("429"))
    run = _ingest(session, FakeEmails(emails), jd)
    assert run.status == "succeeded"
    assert len(jd.calls) == 3
    assert any("stopping JD stage" in e for e in run.errors)
    pending = session.scalars(select(JobLeadRow).where(JobLeadRow.jd_status == "pending")).all()
    assert len(pending) == 5  # all still retryable on the next run


def test_bad_email_does_not_stop_the_run(session, monkeypatch):
    import jobagent.ingest.service as service

    real = service.parse_email

    def flaky(sender, html, email_id=None):
        if email_id == "m1":
            raise ValueError("boom")
        return real(sender, html, email_id)

    monkeypatch.setattr(service, "parse_email", flaky)
    run = _ingest(session, FakeEmails(_emails()), FakeJD(lambda _id: None))
    assert run.status == "succeeded"
    assert any("parse failed for email m1" in e for e in run.errors)
    assert run.leads_new == 4


def test_email_source_failure_marks_run_failed(session):
    class Broken:
        def fetch(self, query):
            raise RuntimeError("gmail down")

    run = _ingest(session, Broken(), FakeJD(lambda _id: None))
    assert run.status == "failed"
    assert "gmail down" in run.errors[0]
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/test_ingest_service.py -v`
Expected: ERROR collecting: `ModuleNotFoundError: No module named 'jobagent.ingest.service'`.

- [ ] **Step 3: Implement the service**

Create `src/jobagent/ingest/service.py`:

```python
"""Daily ingest: alert emails -> leads (deduped) -> LinkedIn job descriptions."""

from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy.orm import Session

from jobagent.db.repo import LeadRepo, RunRepo
from jobagent.db.tables import RunRow
from jobagent.ingest.gmail import EmailSource
from jobagent.ingest.parsers import parse_email
from jobagent.jd.linkedin_guest import FetchError, GuestJob

# Re-scan a day of overlap so late-arriving emails are not missed. Dedupe makes this safe.
OVERLAP = timedelta(days=1)
# Stop fetching JDs after this many consecutive failures (likely rate-limited).
MAX_CONSECUTIVE_FETCH_FAILURES = 3


class JobDescriptionSource(Protocol):
    def fetch(self, job_id: str) -> GuestJob | None: ...


def build_query(label: str, since: datetime) -> str:
    return f"label:{label} after:{int(since.timestamp())}"


def run_ingest(
    session: Session,
    emails: EmailSource,
    jd_source: JobDescriptionSource,
    *,
    label: str,
    first_run_lookback_days: int,
    now: datetime | None = None,
) -> RunRow:
    now = now or datetime.now(UTC)
    runs = RunRepo(session)
    leads = LeadRepo(session)

    last = runs.last_success_start()
    since = (last - OVERLAP) if last else now - timedelta(days=first_run_lookback_days)
    run = runs.start()
    errors: list[str] = []
    try:
        _ingest_emails(session, run, leads, emails, build_query(label, since), errors)
        session.commit()  # keep new leads even if the JD stage fails
        _fetch_descriptions(session, run, leads, jd_source, errors)
        runs.finish(run, "succeeded")
    except Exception as exc:  # noqa: BLE001 - a run must always be recorded
        session.rollback()
        errors.append(f"run aborted: {exc!r}")
        runs.finish(run, "failed")
    run.errors = errors
    session.commit()
    return run


def _ingest_emails(
    session: Session,
    run: RunRow,
    leads: LeadRepo,
    emails: EmailSource,
    query: str,
    errors: list[str],
) -> None:
    for email in emails.fetch(query):
        run.emails_scanned += 1
        try:
            found = parse_email(email.sender, email.html, email.id)
        except Exception as exc:  # noqa: BLE001 - one bad email must not stop the run
            errors.append(f"parse failed for email {email.id}: {exc!r}")
            continue
        for lead in found:
            run.leads_found += 1
            _, outcome = leads.add_lead(lead)
            if outcome == "new":
                run.leads_new += 1
            else:
                run.leads_duplicate += 1


def _fetch_descriptions(
    session: Session,
    run: RunRow,
    leads: LeadRepo,
    jd_source: JobDescriptionSource,
    errors: list[str],
) -> None:
    failures = 0
    for lead in leads.leads_missing_jd("linkedin"):
        if not lead.external_job_id:
            leads.set_jd(lead, "unavailable")
            continue
        try:
            job = jd_source.fetch(lead.external_job_id)
        except FetchError as exc:
            failures += 1
            errors.append(f"JD fetch failed for {lead.external_job_id}: {exc}")
            if failures >= MAX_CONSECUTIVE_FETCH_FAILURES:
                errors.append("too many consecutive JD fetch failures; stopping JD stage")
                break
            continue
        failures = 0
        if job is None:
            leads.set_jd(lead, "unavailable")
        else:
            leads.set_jd(lead, "fetched", job.description)
            leads.fill_missing_details(lead, title=job.title, company=job.company)
            run.jds_fetched += 1
        session.commit()
```

- [ ] **Step 4: Implement the CLI**

Create `src/jobagent/cli.py`:

```python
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
```

- [ ] **Step 5: Run the full suite and the linter**

Run: `uv run pytest -v && uv run ruff check . && uv run ruff format --check .`
Expected: `42 passed`, `All checks passed!`, and no files needing reformatting.

- [ ] **Step 6: One-time external setup (manual)**

1. **Neon:** create a free project, copy the connection string, and put it in `.env` as
   `JOBAGENT_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST/DBNAME?sslmode=require`
   (note the `+psycopg` driver prefix and `sslmode=require`).
2. **Gmail label:** in Gmail, create a filter for your alert senders (LinkedIn, Indeed, Naukri and the company alert senders) that applies the label `job-alerts`. Optionally apply it to existing mail so the first run has data.
3. **Google Cloud OAuth:** create a project, enable the Gmail API, configure the OAuth consent screen, and create an **OAuth client ID of type "Desktop app"**. Download the JSON to `secrets/gmail_credentials.json`.
   - **Important:** while the consent screen is in *Testing* status, Google expires the refresh token after 7 days. Set the publishing status to **In production** (unverified personal use is fine; you will see a warning screen once), or the daily job will start failing after a week.
4. Authorize Gmail once, on your own machine:

```bash
uv run jobagent gmail-auth
```

   Expected: a browser consent screen, then `Saved Gmail token to secrets/gmail_token.json`.

- [ ] **Step 7: Migrate the database**

```bash
uv run alembic upgrade head
```

Expected: `Running upgrade  -> 0001, initial: job_leads and runs`. In the Neon SQL editor, `\dt` (or the table list) shows `job_leads`, `runs` and `alembic_version`.

- [ ] **Step 8: First real run**

```bash
uv run jobagent ingest
```

Expected: a line like `run 1 succeeded: emails=12 found=47 new=41 duplicate=6 jds=35 errors=0`. Verify in Neon:

```sql
SELECT source, jd_status, count(*) FROM job_leads GROUP BY 1, 2 ORDER BY 1, 2;
SELECT title, company, left(jd_text, 80) FROM job_leads WHERE jd_status = 'fetched' LIMIT 5;
```

Then run `uv run jobagent ingest` a **second time** and confirm `new=0` (idempotent) and no new rows. Any `errors` lines (for example a blocked JD fetch) are printed to stderr. A few are expected. Those leads stay `pending` and are retried the next day.

- [ ] **Step 9: Document local setup in the README**

Append to `README.md`:

```markdown
## Local setup (Stage 1)

1. `uv sync`
2. Copy `.env.example` to `.env` and fill in the values (Neon URL, Gmail file paths).
3. Create the Gmail label `job-alerts` with a filter for your alert senders.
4. Put the Google OAuth desktop client JSON at `secrets/gmail_credentials.json`, then run `uv run jobagent gmail-auth` once.
5. `uv run alembic upgrade head`
6. `uv run jobagent ingest`

Run the tests with `uv run pytest`.
```

- [ ] **Step 10: Commit**

```bash
git add src/jobagent/ingest/service.py src/jobagent/cli.py tests/test_ingest_service.py README.md
git commit -m "feat: ingest service and cli"
```

---

## Stage 1 definition of done

- `uv run pytest` shows 42 passing tests; `uv run ruff check .` is clean.
- `uv run jobagent ingest` completes against real Gmail and Neon, creates leads, fetches LinkedIn JDs, and a second run adds no duplicates.
- Real alert emails from each source have been checked and, where needed, covered by new fixtures and tests.

## Spec coverage (self-review)

| Spec requirement | Task |
|---|---|
| 3.1 Ingest: Gmail read-only, per-source parsers, LinkedIn job-ID extraction, tracking stripped | 2, 5, 7, 8 |
| 3.2 Dedupe: unique `dedupe_key`, cross-source `possible_duplicate_of` flag | 2, 3 |
| 3.3 Fetch JD: LinkedIn guest endpoint, throttle, retry/backoff, degrade to retry-later | 6, 8 |
| 4 Data model: `job_leads`, `runs` (Stage 1 subset), Neon connect-per-run | 3, 4, 8 |
| 5 Config: env-driven secrets, `.env.example`, gitignored secrets | 1 |
| 6 Idempotent, resumable run; per-item isolation; run summary | 8 |
| Gmail OAuth refresh-token expiry risk | 8 (Step 6) |

Deferred to later stages: `evaluations`, `resolutions`, `applications`, `profile_answers` tables; Indeed, Naukri and company JD fetching (only LinkedIn JDs are fetched here); Dockerfile and Cloud Run deployment; dashboard.
