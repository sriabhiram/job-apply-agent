# Job Apply Agent

A Python agent that runs once a day in the cloud. It reads your job alert emails, finds the jobs that suit your resume, tailors your resume and cover letter, and fills in the application form on the company's site. **It never submits without your approval.**

> Status: design approved, implementation not started. See the [design spec](docs/superpowers/specs/2026-12-18-job-apply-agent-design.md).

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

## Planned delivery

1. Foundation and ingest
2. Evaluate and dashboard (read-only)
3. Resolve and tailor
4. Apply and approve
5. Hardening (scheduling, run summaries, dry-run mode)

## Configuration (planned)

- `profile.yaml`: contact details, work authorization and common form answers (kept private).
- `preferences.yaml`: target titles, locations, salary floor and match threshold.
- Secrets (Gemini key, Neon URL, Gmail token, dashboard login) are set as environment variables and never committed.

## Local setup (Stage 1)

1. `uv sync`
2. Copy `.env.example` to `.env` and fill in the values (Neon URL, Gmail file paths).
3. Create the Gmail label `job-alerts` with a filter for your alert senders.
4. Put the Google OAuth desktop client JSON at `secrets/gmail_credentials.json`, then run `uv run jobagent gmail-auth` once.
5. `uv run alembic upgrade head`
6. `uv run jobagent ingest`

Run the tests with `uv run pytest`.
