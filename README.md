# Job Apply Agent

A Python agent that you run once a day. It reads your job alert emails, fetches the job descriptions, scores each job against your resume, and builds a tailored resume and cover letter for each matched job. **You apply yourself:** the agent never fills or submits application forms.

> Status: **working MVP** that runs on your Mac and keeps its state in Neon. The digest email, dashboard login and cloud deployment in the [design spec](docs/superpowers/specs/2026-12-22-application-kit-redesign-design.md) are later stages.

## What it does

1. **Ingest:** reads job alert emails from Gmail (LinkedIn, Indeed, Naukri, company career alerts) and extracts the job links.
2. **Dedupe:** skips jobs already seen.
3. **Fetch JD:** for LinkedIn, gets the full job description from the public guest job page using the job ID. Other sources are not fetched yet.
4. **Score:** drops obvious misses with a free code filter, then scores the rest against your resume using Gemini.
5. **Tailor:** builds a tailored resume and cover letter (DOCX) for each matched job, best score first, up to the daily cap.
6. **Fact check:** compares the documents with your base resume and rejects them if it finds something new. It is a heuristic safety net: it catches most invented employers, titles, capitalised tools, numbers and dates; it cannot prove a document is truthful: read every document before you send it.

```
Gmail -> Ingest -> Dedupe -> Fetch JD -> Score -> Tailor + fact check -> you review and apply
```

## Tech stack

| Area | Choice |
|---|---|
| Language, tooling | Python 3.12, `uv`, `ruff`, `pytest` |
| Models and config | `pydantic` v2, `pydantic-settings`, `PyYAML` |
| LLM | Google Gemini via `google-genai` (behind a thin `LLMClient` interface) |
| Database | PostgreSQL on Neon (free tier), `psycopg` 3, `SQLAlchemy` 2, `Alembic` |
| Email | Gmail API, read-only (`google-api-python-client`) |
| HTTP and parsing | `httpx`, `tenacity`, `beautifulsoup4` + `lxml`, `rapidfuzz` |
| Resume output | `python-docx` (DOCX only) |
| Dashboard | FastAPI, Jinja2, HTMX (served locally by `uvicorn`) |

## Safety principles

- **You apply:** the agent never fills or submits application forms.
- **Check the documents:** the model is told to use only facts from your base resume, and the fact check is a heuristic. Read every document before you send it.
- **Untrusted input:** email and web content is treated as untrusted, and the Gemini calls have no tools.

## Known limits

- LinkedIn's guest job endpoint is unofficial and may change. Jobs whose description cannot be fetched are not scored.

## MVP usage

The MVP is deliberately small: run `uv run jobagent daily`, open the files listed by `uv run jobagent status`, and apply yourself.

| Command | What it does |
|---|---|
| `uv run jobagent daily` | Reads alert emails, stores new jobs and fetches LinkedIn JDs. Drops obvious misses with a free code filter (titles, locations, avoid list, your skills), then scores the rest with Gemini **10 jobs per call**. Then builds a tailored resume and cover letter for the best matches. Finally deletes stale kits (see `cleanup`). Schedule this once a day. |
| `uv run jobagent status` | Counts per status, plus each `kit_ready` job with its id, score, reason, job URL and resume path (the cover letter is in the same folder), and each `tailor_failed` or `error` job with its URL and reason. |
| `uv run jobagent applied <id> [<id> ...]` | Run this after you apply (ids from `status`). Marks the job `applied`, zips its kit folder to `output/archive/<folder>.zip` (kept for good) and deletes the folder. |
| `uv run jobagent cleanup` | Deletes kit folders whose `resume.docx` is older than `JOBAGENT_KIT_MAX_AGE_DAYS` and marks those jobs `expired`. `daily` runs it for you. Applied jobs and `output/archive/` are never touched. |
| `uv run jobagent web` | Opens the dashboard at http://127.0.0.1:8000 (this machine only). Tabs Ready, Later, Applied and Dismissed; each job has its score, reason, matched skills and an Open job link. **Tailor** builds the resume and cover letter for one job (about 30 seconds; at most `JOBAGENT_WEB_TAILOR_DAILY_BUDGET` Gemini calls a day), then shows download links. **Applied** does what the `applied` command does; **Later** parks a job and **Dismiss** drops it and deletes its kit. **Run now** starts `jobagent daily` in the background and shows its output. |

Job states: `new` -> `matched` or `skipped`, then `matched` -> `tailoring` (while the kit is built) -> `kit_ready` or `tailor_failed` (the fact check rejected the documents). From there you mark a job `applied`, `later` or `dismissed`; a kit left alone too long makes the job `expired`. A job that hits an unexpected error, or gets only invalid model output, while tailoring is marked `error`. A job already seen (unique `dedupe_key`) is never added again.

The browser-agent apply code is kept in `src/jobagent/apply.py` but is not wired into the CLI; it is the only user of the `browser-use` dependency.

### Setup

1. `uv sync`
2. Copy `.env.example` to `.env`. Set `GOOGLE_API_KEY` (a Gemini key from Google AI Studio). Neon variables come from `.env.local`, written by the Neon CLI.
3. Copy `profile.example.yaml` to `profile.yaml`, fill it in, and put your base resume at the `resume_file` path (a `.docx`, `.txt` or `.md`).
4. In Gmail, create a label `job-alerts` with a filter for your alert senders.
5. Put the Google OAuth desktop client JSON at `secrets/gmail_credentials.json`, then run `uv run jobagent gmail-auth` once. Set the OAuth consent screen to "In production", or the token expires after 7 days.
6. `uv run alembic upgrade head`
7. `uv run jobagent daily`, then `uv run jobagent status`

**First run:** set `JOBAGENT_DAILY_KIT_CAP=2`, read both kits in full, and check `uv run jobagent status`.

Run it daily with cron, for example `0 8 * * * cd /path/to/job-apply-agent && uv run jobagent daily >> daily.log 2>&1`.

Neon (Postgres, Auth, Object Storage) is declared in `neon.ts`. `uv run jobagent check-services` tests all three end to end. The MVP only uses Postgres; Auth and Object Storage are for the later dashboard login and cloud deployment.

Run the tests with `uv run pytest`.

### Upgrading

In this order:

1. Stop any scheduler or cron job that runs the agent.
2. Merge.
3. `uv run alembic upgrade head` (try it on a Neon branch first).
4. `uv run jobagent daily`

### Gemini usage (free tier)

Reading emails uses no LLM. Gemini is only used to score jobs and tailor documents. To stay inside the free tier (check your own limits at aistudio.google.com/rate-limit), these settings in `.env` apply:

| Variable | Default | Meaning |
|---|---|---|
| `JOBAGENT_GEMINI_MODELS` | `gemini-3.8-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite` | Pinned models, tried in order when one is overloaded or retired. `-latest` aliases are rejected. `gemini-2.5-flash-lite` only works for accounts with earlier 2.5 usage, so it is last. |
| `JOBAGENT_LLM_BACKOFF_SECONDS` | `5,15,30` | Waits between retries of the same model after a 429 or 5xx error or a timeout. |
| `JOBAGENT_LLM_BUDGET_PER_RUN` | `60` | Hard cap on Gemini attempts per run. Every attempt counts. |
| `JOBAGENT_DAILY_KIT_CAP` | `10` | Most resume and cover letter kits built per daily run. `0` builds none, so kits are built only with the dashboard's Tailor button. |
| `JOBAGENT_KIT_MAX_AGE_DAYS` | `14` | Days a kit folder is kept before `cleanup` deletes it and expires the job. |
| `JOBAGENT_WEB_TAILOR_DAILY_BUDGET` | `20` | Gemini calls per day (UTC) for the dashboard's Tailor button. |
| `JOBAGENT_RUN_LOG_DIR` | `logs` | Where the dashboard writes the output of runs it starts. |

- Calls are also paced (`JOBAGENT_GEMINI_MIN_INTERVAL_SECONDS`, default 5s).
- `daily` prints how many Gemini calls it made. With `skills` set in `profile.yaml`, scoring is a handful of calls; each kit adds one or two.
- A model that used up its retries is skipped for the rest of the run. If Gemini stays unavailable or the budget is spent, the step stops and keeps its progress. Rerun later.
- If none of the configured models exists, `daily` exits with an error: check `JOBAGENT_GEMINI_MODELS`.
- A bad API key or a rejected request ends the run with a one-line `Gemini error` message.

### MVP limits

- A `.docx` base resume is reworded in place, so its layout, styling and every section are kept; only the wording of the summary, skills lines and bullets changes. A `.txt` or `.md` base resume is rewritten as plain DOCX. Each kit is a folder `output/<company>_<role>_<id>/` with `resume.docx`, `cover_letter.docx` and `apply_link.url` / `apply_link.webloc` (a shortcut to the job posting). Read the documents before you send them.
- Only LinkedIn job descriptions are fetched. Indeed, Naukri and company alerts are stored but not scored yet.
