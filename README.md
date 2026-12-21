# Job Apply Agent

A Python agent that runs once a day in the cloud. It reads your job alert emails, finds the jobs that suit your resume, tailors your resume and cover letter, and fills in the application form on the company's site. **It never submits without your approval.**

> Status: **working MVP** that runs on your Mac and keeps its state in Neon. The cloud/dashboard version in the [design spec](docs/superpowers/specs/2026-12-18-job-apply-agent-design.md) is the later target.

## What it does

1. **Ingest:** reads job alert emails from Gmail (LinkedIn, Indeed, Naukri, company career alerts) and extracts the job links.
2. **Dedupe:** skips jobs already seen or applied to.
3. **Fetch JD:** for LinkedIn, gets the full job description from the public guest job page using the job ID.
4. **Evaluate:** applies your hard filters (titles, location, salary floor), then scores the skills match against your resume using Gemini.
5. **Resolve:** finds the real application page on the company's careers site or ATS. Low-confidence matches are sent to you for review.
6. **Tailor:** produces a tailored resume (DOCX and PDF) and cover letter. It only reorders and rephrases what is already in your resume, and a check rejects any invented skill or claim.
7. **Fill form:** opens the application page with Playwright, fills it in, uploads the files, takes a screenshot and **stops before Submit**.
8. **Review and submit:** you approve or skip each application on a web dashboard. Approving replays the filled form and submits it.

```
Gmail -> Ingest -> Dedupe -> Fetch JD -> Evaluate -> Resolve company URL -> Tailor -> Fill form -> Review queue -> Submit
```

## Tech stack

| Area | Choice |
|---|---|
| Language, tooling | Python 3.12, `uv`, `ruff`, `pytest` |
| Models and config | `pydantic` v2, `pydantic-settings`, `PyYAML` |
| LLM | Google Gemini via `google-genai` (behind a thin `LLMClient` interface) |
| Database | PostgreSQL on Neon (free tier), `psycopg` 3, `SQLAlchemy` 2, `Alembic`; connected once per run |
| Email | Gmail API, read-only (`google-api-python-client`) |
| HTTP and parsing | `httpx`, `tenacity`, `beautifulsoup4` + `lxml`, `rapidfuzz` |
| Resume and PDF | `python-docx`, headless LibreOffice |
| Browser automation | Playwright, with a thin custom Gemini-driven form agent |
| Dashboard | FastAPI, Jinja2 + HTMX, Authlib (Google login allowlist) |
| Hosting | Google Cloud Run: a Job (triggered daily by Cloud Scheduler) and a Service (dashboard); secrets in Secret Manager |

## Safety principles

- **Review-first:** nothing is submitted without your approval.
- **No fabrication:** tailored documents may only use facts from your base resume.
- **Unknown or sensitive questions are never guessed.** They go to you, and your answers are saved for reuse.
- **No CAPTCHA bypass:** blocked applications are flagged for you to finish by hand.
- **Untrusted input:** email and web content is treated as untrusted. The form agent has a minimal tool set and cannot submit on its own.

## Known limits

- LinkedIn "Easy Apply" jobs apply inside LinkedIn, so they are listed for manual action and not auto-filled.
- LinkedIn's guest job endpoint is unofficial and may change. Failures fall back to manual review.
- There is no official LinkedIn MCP for job search or apply, and the agent doesn't use a logged-in LinkedIn session.
- Company site resolution is strongest for Greenhouse, Lever and Ashby, and weaker for Workday and custom sites.

## MVP usage

The MVP is deliberately small: one `daily` command and one interactive `apply` command.

| Command | What it does |
|---|---|
| `uv run jobagent daily` | Reads alert emails, stores new jobs and fetches LinkedIn JDs. Drops obvious misses with a free code filter (titles, locations, avoid list, your skills), then scores the rest with Gemini **10 jobs per call**. Marks each job `ready` or `skipped`. Schedule this once a day. |
| `uv run jobagent status` | Counts per status, plus the ready jobs with their scores and reasons. |
| `uv run jobagent apply [--limit 5]` | Takes the top-scoring ready jobs. For each one it tailors a resume and cover letter (one Gemini call, only now), then opens a visible Chromium window. A Gemini browser agent (`browser-use`) finds the company's application page, fills the form and uploads your files. It stops before Submit. You review, click Submit yourself, then answer `a` (applied), `s` (skip), `f` (failed) or `q` (quit) in the terminal. |

Job states: `new` -> `ready` or `skipped` -> `applied` or `failed`. A job that is already `applied` (or already seen: unique `dedupe_key`) is never processed again.

### Setup

1. `uv sync`
2. Copy `.env.example` to `.env`. Set `GOOGLE_API_KEY` (a Gemini key from Google AI Studio). Neon variables come from `.env.local`, written by the Neon CLI.
3. Copy `profile.example.yaml` to `profile.yaml`, fill it in, and put your base resume at the `resume_file` path (a `.docx`, `.txt` or `.md`).
4. In Gmail, create a label `job-alerts` with a filter for your alert senders.
5. Put the Google OAuth desktop client JSON at `secrets/gmail_credentials.json`, then run `uv run jobagent gmail-auth` once. Set the OAuth consent screen to "In production", or the token expires after 7 days.
6. `uv run alembic upgrade head`
7. `uv run jobagent daily`, then `uv run jobagent apply`

Run it daily with cron, for example `0 8 * * * cd /path/to/job-apply-agent && uv run jobagent daily >> daily.log 2>&1`.

Neon (Postgres, Auth, Object Storage) is declared in `neon.ts`. `uv run jobagent check-services` tests all three end to end. The MVP only uses Postgres; Auth and Object Storage are for the later dashboard.

Run the tests with `uv run pytest`.

### Gemini usage (free tier)

Reading emails uses no LLM. Gemini is only used to score jobs, tailor documents and drive the browser. To stay inside the free tier (check your own limits at aistudio.google.com/rate-limit):

- The default model is `gemini-flash-lite-latest`; calls are paced (`JOBAGENT_GEMINI_MIN_INTERVAL_SECONDS`, default 5s) and retried with backoff on 429 errors.
- `daily` prints how many Gemini calls it made. With `skills` set in `profile.yaml`, a typical day is a handful of calls.
- Tailoring happens only for the jobs you actually apply to, and `apply --limit` caps how many per session. The browser agent makes roughly one call per step, so it is the biggest consumer: keep `--limit` small.
- If Gemini returns a quota error, the run stops cleanly and keeps its progress. Rerun later.

### MVP limits

- Tailored documents are plain DOCX files rendered from markdown, so your original resume formatting is not kept. Read them in `output/<id>/` before you submit.
- Only LinkedIn job descriptions are fetched. Indeed, Naukri and company alerts are stored but not scored yet.
- The browser agent is a best effort. CAPTCHAs, logins and unusual forms will need you to finish by hand.
