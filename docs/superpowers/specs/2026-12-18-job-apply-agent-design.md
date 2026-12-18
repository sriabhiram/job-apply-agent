# Job Apply Agent: Design

Date: 2026-12-18
Status: Approved design, awaiting implementation plan

## 1. Goal

A Python agent that runs once a day in the cloud and:

1. Reads job alert emails (Gmail) from LinkedIn, Indeed, Naukri and company career alerts.
2. Skips jobs already seen or applied to.
3. Evaluates each job's JD against the user's resume and preferences.
4. For suitable jobs, finds the real application page on the company's site.
5. Tailors the resume and cover letter to the JD (without inventing anything).
6. Fills the company application form but **stops before Submit**.
7. Queues the application on a web dashboard. The user approves or skips. Approval submits it.

## 2. Decisions

| Topic | Decision |
|---|---|
| Mailbox | Gmail, read-only OAuth (`gmail.readonly`) |
| Alert sources | LinkedIn, Indeed, Naukri, direct company alerts |
| Autonomy | Review-first. Never submits without explicit approval |
| Runtime | Cloud: scheduled container job plus small dashboard service |
| Language | Python |
| LLM | Google Gemini, behind a thin provider interface |
| Database | PostgreSQL on Neon (free tier). Connect and disconnect per run |
| Review UI | Web dashboard (FastAPI) |
| Resume | Base DOCX in, tailored DOCX and PDF out (PDF via headless LibreOffice) |
| Fit scoring | Balanced. Hard filters: titles, location, salary floor. Then skills match |
| Hosting | Google Cloud Run: a Cloud Run Job triggered by Cloud Scheduler for the daily run, and a Cloud Run Service for the dashboard. Secrets in Secret Manager |
| Approach | Deterministic pipeline plus LLM at defined points. LLM browser agent for forms. ATS-specific adapters added later |

### 2.1 Tech stack

| Concern | Choice |
|---|---|
| Language, tooling | Python 3.12, `uv` (dependencies and lockfile), `ruff` (lint and format), `pytest` |
| Config and models | `pydantic` v2, `pydantic-settings`, `PyYAML` |
| Gmail | `google-api-python-client`, `google-auth-oauthlib` (read-only scope) |
| Email and HTML parsing | stdlib `email`, `beautifulsoup4` with `lxml` |
| HTTP | `httpx`, `tenacity` (retry, backoff, throttling) |
| LLM | `google-genai` (Gemini SDK) behind an internal `LLMClient` interface. Uses structured JSON output, function calling and Google Search grounding |
| Matching | `rapidfuzz` (fuzzy company, title and location matching) |
| Database | Neon PostgreSQL, `psycopg` 3, `SQLAlchemy` 2, `Alembic` migrations. Files stored as `bytea` |
| Resume and PDF | `python-docx` for in-place DOCX edits, headless LibreOffice for DOCX to PDF |
| Browser automation | `playwright` (Python). Custom thin agent loop: accessibility snapshot, Gemini function calls, restricted tool set (fill, click, upload, same-domain navigate). No agent framework, so the tool set stays minimal and plan-then-replay is possible |
| Dashboard | `FastAPI`, `Jinja2` with `HTMX`, `Authlib` (Google login with allowlist) |
| Test tools | `respx` (mock httpx), throwaway Postgres (`testcontainers` or a Neon branch), local static HTML forms for Playwright |
| Packaging | One Docker image (Playwright Python base image plus LibreOffice) for both the daily job and the dashboard |

The approval replay worker runs as a background task inside the dashboard service, so only two Cloud Run resources exist: one Job and one Service.

## 3. Pipeline

```
Gmail -> Ingest -> Dedupe -> Fetch JD -> Evaluate -> Resolve company URL -> Tailor -> Fill form -> Review queue -> Submit (on approval)
```

Each stage is a separate module with a narrow interface. State lives in Postgres, so any run can resume.

### 3.1 Ingest
- Reads alert emails since the last successful run via the Gmail API.
- Per-source parsers (LinkedIn, Indeed, Naukri, company) produce `JobLead(url, title, company, location?, source, email_id)`.
- LinkedIn: extract the numeric job ID from `/jobs/view/<id>` or `currentJobId=<id>`. Strip tracking parameters and redirect wrappers.

### 3.2 Dedupe
- `dedupe_key` = ATS/LinkedIn job ID when known, else normalized `company + title + location`.
- A unique constraint on `dedupe_key` in `job_leads` guarantees a job is never processed twice.
- A secondary cross-source check (company + title + location) catches the same job arriving from several boards.
- Anything with an application in `approved` or `submitted` is never re-queued.

### 3.3 Fetch JD
- LinkedIn: the public guest endpoint `https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/<id>` (no login). It returns the JD, seniority, employment type and sometimes salary. It does **not** expose the employer's apply URL.
- Requests are throttled (a few per minute), with retry and backoff. This endpoint is unofficial, so failures degrade to `needs_review`.
- Other sources: fetch the JD from the direct URL, or use the email text if the page is unavailable.

### 3.4 Evaluate
- Gemini returns structured JSON (validated with Pydantic): required skills, nice-to-haves, seniority, location or remote policy, salary, company.
- **Layer 1, hard filters (code):** titles, location, salary floor from `preferences.yaml`.
- **Layer 2, LLM skills match:** score plus short reasons against the parsed resume. A minimum skills-match threshold (configurable, default "balanced") decides `apply`, `skip` or `needs_review`.
- Every decision and reason is stored for audit.

### 3.5 Resolve company URL (only for `apply` jobs)
LinkedIn job IDs cannot be used on a company site, since the company's ATS has its own IDs. The resolver finds the real posting:
1. Greenhouse, Lever and Ashby: use their public per-company job-board APIs. Match by title, location and JD similarity.
2. Otherwise: Gemini with web search finds the company careers page and posting. Verify by comparing JD text against the LinkedIn JD.
3. Each match gets a confidence score. Low confidence becomes `needs_review` with the LinkedIn link, so the user can finish manually.
4. Sources with direct URLs (many Naukri, Indeed and company alerts) skip this stage.
5. LinkedIn "Easy Apply" jobs have no company page. They are listed as "Easy Apply, manual" with their score and are not auto-filled.

Optional logged-in LinkedIn session to read the real apply link: **out of scope** (account-restriction risk).

### 3.6 Tailor
- Parse the base DOCX into structured sections (summary, experience bullets, skills).
- Gemini may only select, reorder and rephrase existing content toward JD keywords. A verification pass checks that every skill, employer, title, date and claim exists in the base resume, and rejects output that fails.
- Generate the cover letter from the verified facts, using a template for tone and length, with company and role filled in.
- Edit the DOCX in place (`python-docx`) to preserve formatting, then render the PDF.

### 3.7 Fill form (stops before Submit)
- Playwright opens the real application page. Gemini maps form fields (from the accessibility tree) to `profile.yaml`.
- Uploads the tailored files, fills free-text answers from verified facts only, takes a screenshot.
- **Unknown or sensitive questions** (demographic/EEO, salary outside config, anything not answerable from the profile) are never guessed. They are flagged on the dashboard, and the user's answer is saved to the profile.
- **Blockers** (CAPTCHA, required account creation, email verification): the application becomes `needs_review` with a link. No CAPTCHA bypass.
- Saves a **fill plan** (field-to-value mapping, files, page URL) plus the screenshot.
- Form-filling tool set is minimal: fill, click, upload, navigate on the same domain. It has no email or data-access tools.

### 3.8 Review queue and submit
- Dashboard lists pending applications with JD, score and reasons, tailored files and the screenshot. Actions: Approve, Skip, Edit answers.
- Approve queues a worker that **replays the fill plan** in a fresh browser session. It re-validates the form first. If the page changed or a new required field appeared, the application returns to `needs_review` and nothing is submitted.
- Submit and the `submitted` status update happen in one transaction. The confirmation text or URL is stored.

## 4. Data model (PostgreSQL / Neon)

- `job_leads`: id, source, email_id, url, external_job_id, company, title, location, `dedupe_key` (UNIQUE), `cross_key` (indexed, normalized company, title and location), `possible_duplicate_of` (FK to `job_leads`, set when another source already has the same cross key), `jd_status` (`pending`, `fetched`, `failed`, `unavailable`), `jd_text`, `jd_fetched_at`, first_seen.
- `evaluations`: lead_id, extracted JD (JSON), score, reasons, decision (`apply`, `skip`, `needs_review`), created_at.
- `resolutions`: lead_id, company_url, ats_type, confidence, method.
- `applications`: lead_id, status (`queued`, `filled`, `approved`, `submitted`, `skipped`, `failed`, `needs_review`), fill_plan (JSON), resume_file, cover_letter_file, screenshot (files as `bytea` in Postgres), confirmation, timestamps.
- `runs`: id, started, finished, counts, errors.
- `profile_answers`: question key, answer. Learned answers for reuse.

Connection model: the daily job and dashboard connect on demand (pooled connection string, `sslmode=require`) and disconnect afterward. Neon scales to zero when idle.

## 5. Configuration

- `profile.yaml`: contact details, work authorization, notice period, links, common form answers. Gitignored or encrypted.
- `preferences.yaml`: target titles and seniority, locations (remote/relocation), salary floor, minimum skills-match threshold, strictness (`balanced`).
- Secrets via environment: Gemini API key, Neon connection string, Gmail OAuth token, dashboard credentials. Never committed.

## 6. Scheduling and operations

- One container image runs both the daily job and the dashboard, on Google Cloud Run: a Cloud Run Job (triggered daily by Cloud Scheduler) and a Cloud Run Service (dashboard and approval replay worker). Secrets come from Secret Manager.
- The daily run is idempotent and resumable. State is in Postgres and the unique `dedupe_key` prevents duplicates.
- Per-job isolation: one failure marks that job `failed` with a reason and the run continues. Retry with backoff for Gemini, Gmail and the LinkedIn guest endpoint.
- Each run produces a summary (found, skipped, queued, needs review, failed) on the dashboard, optionally by email.
- **Dry-run mode** runs everything without queueing submissions, to be used for the first few days.

## 7. Security

- Gmail is read-only.
- The dashboard sits behind authentication (single-user password or Google OAuth allowlist), since it exposes personal data and can trigger submissions.
- Email and web content is untrusted input (prompt injection). The form-filling agent has a restricted tool set, is domain-scoped, and cannot submit without a human approval.
- The tailoring verifier prevents fabricated skills or experience.

## 8. Testing

- **Unit:** job-ID and URL extraction, dedupe keys, hard filters, the no-fabrication verifier, fill-plan serialization.
- **Parser tests:** saved sample alert emails for each source, and saved LinkedIn guest-page HTML.
- **LLM tests:** recorded fixtures plus a small golden set of JDs and expected scores.
- **Form-fill tests:** local static copies of Greenhouse, Lever and generic forms. Never test against live applications.
- **Dry-run mode** for end-to-end validation.

## 9. Known limits and risks

- LinkedIn's guest JD endpoint is unofficial and may change or throttle. Failures degrade to `needs_review`.
- No official LinkedIn MCP exists for job search or apply. LinkedIn's official connector only posts jobs for employers. Community LinkedIn MCPs use a logged-in session and risk account restrictions, so they are not used.
- Cloud IPs increase the chance of bot detection and CAPTCHAs on career sites. These cases fall back to `needs_review`.
- Easy Apply jobs are not auto-applied.
- Resolver coverage is best for Greenhouse, Lever and Ashby, and weaker for Workday and custom sites, so some jobs will need one manual click.

## 10. Staged delivery

1. **Foundation and ingest:** project scaffold, Neon schema, Gmail ingest and parsers, dedupe, LinkedIn guest JD fetch.
2. **Evaluate:** JD extraction, scoring, dashboard list view (read-only).
3. **Resolve and tailor:** company URL resolver, resume and cover letter generation with the verifier.
4. **Apply and approve:** fill-plan generation, replay-on-approve, and the generic LLM form agent. Scripted Greenhouse and Lever adapters are added afterward, for whichever ATS platforms appear most often in real runs.
5. **Hardening:** scheduling, run summaries, dry-run mode, error handling.
