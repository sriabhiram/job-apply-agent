# Job Apply Agent: Application Kit Redesign

Date: 2026-12-22
Status: Approved design. Stages 1 and 2 implemented; 2026-12-28 revision: tailoring on demand from the dashboard, digest email optional
Supersedes: sections 1, 2, 3.5, 3.7, 3.8 and 10 of `2026-12-18-job-apply-agent-design.md`

## 1. Why the redesign

The first design had an LLM browser agent find the company application page and fill the form. Real runs showed it does not work:

1. Links in alert emails need a login on the job board (LinkedIn, Naukri, Indeed).
2. Company sites put up CAPTCHAs (including DuckDuckGo search challenges) and account walls. Workday requires an account per company.
3. A blocked run ends in manual work anyway, after 30 to 60 LLM calls per job.
4. That call volume made Gemini free-tier 503 and 429 errors frequent.
5. `jobagent apply` held one database transaction open across the browser run and the user's keyboard prompt. Neon dropped the idle connection, and the final `COMMIT` failed with `psycopg.InternalError: received 2 results from command 'COMMIT'`.

## 2. Goal

A daily cloud job reads job alert emails, fetches each job description (JD) and scores the job against the resume and preferences. In a dashboard the user reviews the matches and, for the jobs they want, has the agent prepare an **application kit**: a tailored resume and cover letter. The user applies from their own logged-in browser using the original link and the kit, then marks the job applied, later or dismissed.

The agent never fills or submits application forms.

## 3. Decisions

| Topic | Decision |
|---|---|
| Form filling | Unwired, not deleted. `apply.py` and the `browser_use` dependency stay in the codebase, but nothing calls them: the `jobagent apply` command is removed from the CLI and the daily job never runs the browser agent. Deleting them is a later decision |
| Apply assist | Dashboard "Open job" button opens the original posting in a new tab in the user's own browser, beside download buttons for the kit |
| Notification | None by default: the user opens the hosted dashboard. A daily digest email (`gmail.send` scope, DOCX attachments) is optional and built last, only if needed |
| Pipeline trigger | Split: the scheduled job only ingests, fetches JDs and scores (about one Gemini call per 10 jobs). Kits are built on demand from the dashboard's Tailor button, so Gemini is spent only on jobs the user picks. A "Run now" button starts the same scheduled job on demand |
| Review UI | Web dashboard: FastAPI, Jinja2, HTMX, behind Neon Auth with a single-email allowlist |
| Runtime | Google Cloud Run Job (daily via Cloud Scheduler, or on demand from the dashboard) plus Cloud Run Service (dashboard). Both scale to zero: nothing runs while idle, and the dashboard starts in a few seconds when opened. One Docker image. Secrets in Secret Manager |
| LLM | Gemini only, as an ordered chain of pinned model versions behind `llm.ask` |
| Database | Neon Postgres. Short transactions only |
| Files | Neon Object Storage (private bucket, presigned links) |

## 4. Architecture

```
Cloud Scheduler (daily) ─┐
Dashboard "Run now" ──────┴─► Cloud Run Job: `jobagent daily`
                               ingest → fetch JD → score → housekeeping
                                          │
                                  Neon Postgres ◄─────────────────┐
                                          ▲                       │
Cloud Run Service: dashboard (FastAPI + Neon Auth)                │
   lists, Open job, Applied/Later/Dismiss, Tailor ── tailor ─► Neon Object Storage
```

| Module | Purpose |
|---|---|
| `ingest/` (exists) | Gmail alert emails to deduped leads |
| `jd/` | One `JobDescriptionSource` interface with fetchers: `linkedin_guest` (exists), `ats` (Greenhouse, Lever, Ashby, Workday public JSON APIs), `naukri` (public job API), `email_text` (fallback using the alert email snippet) |
| `llm.py` (new) | `ask(prompt, schema, step)`: Gemini model chain, backoff, per-run budget, call log. Replaces the Gemini code in `pipeline.py` |
| `evaluate.py` | Prefilter and batched scoring, moved out of `pipeline.py` |
| `tailor.py` | Tailoring, no-fabrication check, DOCX and PDF rendering, moved out of `pipeline.py` |
| `storage.py` (exists) | Object storage for kit files |
| `notify.py` (new) | Builds and sends the digest |
| `web/` (new) | Dashboard |
| Unwired (kept) | `apply.py` and `browser_use`. Only the `jobagent apply` CLI command is removed |

**Database rule:** one short transaction per unit of work (one job fetched, one batch scored, one kit stored, one status change). No transaction is open during an LLM call, a network fetch or user input. `session_scope` stays, but callers open it per unit instead of around a whole command.

## 5. Job lifecycle

```
new ──fetch JD──► jd_ready ──score──► matched ──tailor──► kit_ready ──digest──► notified
 │                   │                  │                                         │
 ▼                   ▼                  ▼                                         ▼
no_jd             skipped        tailor_failed                     applied | dismissed | later
```

Implementation note: the JD stage keeps using the existing `jd_status` column (`pending`, `fetched`, `failed`, `unavailable`) instead of `jd_ready` and `no_jd` values on `status`. `status` holds: `new`, `matched`, `skipped`, `tailoring` (dashboard Tailor in progress), `tailor_failed`, `kit_ready`, `notified`, `applied`, `dismissed`, `later`, `expired`, `error`.

Other statuses: `error` (unexpected per-job exception, with reason) and `expired` (`notified`, `later` or `no_jd` for 21 days with no action).

Each step selects only jobs in its input status. A run that stops early resumes on the next run.

### 5.1 Steps of `jobagent daily`

1. **Ingest:** unchanged. New leads get status `new`.
2. **Fetch JD:** route by source and URL.
   - LinkedIn: guest endpoint (existing, throttled).
   - Greenhouse, Lever, Ashby, Workday URLs: their public job JSON endpoint for the posting ID in the URL.
   - Naukri: public job API by job ID; on failure, `email_text`.
   - Indeed and unknown sites: `email_text`.
   - Success sets `jd_ready`. No usable JD sets `no_jd`. Three consecutive transient failures from one source stop that source for the run; its jobs stay `new`.
3. **Score:** existing free prefilter, then batched Gemini scoring (10 jobs per call). Sets `matched` (score at or above `min_score`) or `skipped`, with score and reason.
4. **Tailor:** for `matched` jobs, highest score first, up to `daily_kit_cap` (default 10; `0` turns this step off, which is the cloud setting, where kits are built on demand from the dashboard). One Gemini call per job, then the no-fabrication check (section 6.2). Renders resume and cover letter as DOCX and PDF (headless LibreOffice), uploads to `kits/<lead_id>/`, sets `kit_ready`.
5. **Digest** (optional, stage 5): if there are `kit_ready` jobs or new `no_jd` jobs that pass the title and location prefilter, send one email (section 7.1) and set `notified` and `notified_at`. No email when there is nothing new.
6. **Housekeeping:** mark stale jobs `expired`. Write the `runs` row.

### 5.1.1 Local kit folders: naming, apply links, archiving and cleanup (stage 1)

Until kits move to object storage, each kit is a folder under `output_dir`. These rules keep that folder browsable and bounded.

- **Name:** `<company>_<role>_<lead id>`, for example `Acme_Senior-Python-Developer_249`. Company and role are reduced to letters and digits joined by hyphens (accents dropped, 40 and 60 characters at most); the id keeps names unique.
- **Contents:** `resume.docx` (the base resume reworded in place, same layout and sections), `cover_letter.docx`, and two shortcuts to the posting: `apply_link.url` (Windows, Linux) and `apply_link.webloc` (Mac).
- **`jobagent applied <id> [<id> ...]`:** the user runs it after applying. It sets `applied` and `applied_at`, zips the kit folder to `<output_dir>/archive/<folder name>.zip`, deletes the folder, and clears `resume_path` and `cover_letter_path`. Archives are kept permanently. A job with no kit folder is still marked applied. An unknown id, or a job already applied, is reported and skipped.
- **Cleanup:** the last step of `daily`, also runnable as `jobagent cleanup`. A kit is stale when the job is `kit_ready`, `notified` or `later` and its `resume.docx` is older than `kit_max_age_days` (default 14), or is already missing. The folder is deleted, the job becomes `expired`, and both paths are cleared. `applied` jobs and `output_dir/archive` are never touched.
- **Safety:** only a folder that is a direct child of `output_dir` (and not `archive`) is ever zipped or deleted. A folder that cannot be removed is reported and its job left unchanged; the other jobs continue. Folders in `output_dir` that no job points to are left alone and counted in the output.
- **`jobagent status`** shows each job's id, which `applied` takes.

### 5.2 Migration of existing data

- Current `ready` leads become `matched`.
- Leads with files in `output/<id>/` have them uploaded, and become `kit_ready`.
- `applied`, `skipped`, `failed` keep their meaning (`failed` becomes `error`).

### 5.3 Data model changes

- `job_leads`: new statuses above; add `notified_at`, `acted_at`, `user_note`, `kit_prefix` (object storage prefix), `jd_source` (which fetcher produced the JD). Drop `resume_path` and `cover_letter_path` after migration.
- `llm_calls` (new): id, step, model, status (`ok`, `retry`, `unavailable`, `invalid`), duration_ms, created_at.
- `runs`: add per-step counts (`jds_fetched`, `scored`, `matched`, `kits_built`, `digest_sent`) and `llm_calls_used`.

## 6. LLM reliability

### 6.1 Gemini chain (`llm.py`)

- `JOBAGENT_GEMINI_MODELS`: comma-separated pinned model versions, for example a Flash version then a Flash-Lite version. No `-latest` aliases. Each model has its own free-tier quota.
- Per call: try a model with backoff of about 5, 15 and 30 seconds on 429 or 503, then move to the next model. When all models fail, raise `LLMUnavailable`. The calling step stops for this run; its jobs keep their status.
- Structured JSON output validated against Pydantic schemas. Invalid output is retried once on the same model, then on the next model.
- Per-run budget `llm_budget_per_run` (default 60) and minimum spacing between calls (existing `gemini_min_interval_seconds`). Exceeding the budget behaves like `LLMUnavailable`.
- Every attempt is logged in `llm_calls`.

### 6.2 No-fabrication check

After tailoring, code extracts employers, job titles, date ranges and skill keywords from the tailored resume and checks that each appears in the base resume (case-insensitive, normalized whitespace and punctuation). On violations, retry once with the violations listed in the prompt. A second failure sets `tailor_failed` with the violations as the reason. The cover letter is generated from the verified resume, and its company and role must match the job.

## 7. User interface

### 7.1 Digest email

- From and to the user's own address (taken from `profile.yaml`, never from email content).
- Subject: `Job kits ready: <n> new matches (<date>)`.
- One card per `kit_ready` job: title, company, location, score, one-line reason, top three matched skills, links "View in dashboard" and "Original posting".
- Resume and cover letter PDFs attached for up to 5 jobs (Gmail size limit). Beyond 5, the email links to the dashboard.
- "Check manually" section for qualifying `no_jd` jobs, with original links.
- Footer: run counts, and notices such as "6 jobs waiting on Gemini" or "LinkedIn JD fetch blocked".

### 7.2 Dashboard

**First version (stage 3).** Runs on the user's machine as `jobagent web` (FastAPI, Jinja2, HTMX), with the same code deployed to Cloud Run in stage 4. It has:

- **Job lists** by tab, sorted by score: Ready (`matched`, `kit_ready`, `notified`), Later, Applied, Dismissed. Each row shows title, company, location, score, reason and matched skills, and an "Open job" link to the original posting (new tab). Matched skills are new data: the scorer's `Verdict` gains `matched_skills: list[str]` (skills from the candidate's resume that the job asks for), stored in a new `job_leads.matched_skills` JSON column. Jobs scored before this change show no skills.
- **Tailor:** a `matched` job has a Tailor button. It runs `tailor_lead` for that job inside the request (20 to 40 seconds, with a spinner), then the row shows download links for the resume and cover letter (DOCX). A `kit_ready` job shows the download links directly; a `tailor_failed` job shows the reason and a Try again button. Dashboard tailoring has its own Gemini limit, `web_tailor_daily_budget` (default 20 calls a day, counted from `llm_calls`). A job already being tailored cannot be tailored again until that finishes (the status is set to `tailoring` in its own short transaction before the Gemini call; a `tailoring` row older than 10 minutes counts as abandoned and goes back to `matched`).
- **Buttons:** Applied (with an optional note; archives the kit as in section 5.1.1), Later (Back to Ready in the Later tab), Dismiss (deletes the kit, which cleanup would never reach), and "Run now". Locally, "Run now" starts `jobagent daily` as a background process, writes its output to `run_log_dir` (default `logs/`), and the page shows the last lines of that log every 3 seconds; it is refused while that process is alive and younger than 2 hours. In the cloud (stage 4) it starts the Cloud Run Job and progress comes from the `runs` table.
- **Safety:** every POST must carry the `HX-Request: true` header (cross-site forms cannot set it), and only `http`/`https` job URLs are rendered as links.
- **Login:** none locally: the dashboard binds to `127.0.0.1`. Neon Auth with the single-email allowlist (section 8) is added in stage 4, when the dashboard is hosted.
- **Not in the first version:** Regenerate with a note, the Runs page, the detail page with the full JD, filters.

The full list of features:

- **List:** tabs Ready (`kit_ready`, `notified`, `no_jd`), Later, Applied, Dismissed. Sorted by score; filter by source and company. `later` jobs are pinned to the top of Ready.
- **Detail:** full JD, score and reasons, "Open job" (original URL, new tab), downloads for resume and cover letter in DOCX and PDF (presigned links, 15-minute expiry), actions Applied (with optional note), Later, Dismiss.
- **Regenerate kit:** re-tailor with the user's note as an extra instruction. Same no-fabrication check. Counts against the LLM budget of the dashboard service (separate default of 20 per day).
- **Runs:** recent runs with per-step counts, errors and LLM calls by model.
- Profile and preferences are read-only in the dashboard; they are edited in `profile.yaml` (stored in Secret Manager in the cloud).

## 8. Security

- Dashboard behind Neon Auth; the server rejects any user whose email is not the single allowlisted address.
- Gmail scopes: `gmail.readonly`; `gmail.send` only if the optional digest is built. The app sends only to the user's own address.
- The dashboard's Tailor and Run now buttons spend Gemini quota, so they sit behind the same login; in the cloud the dashboard has no unauthenticated routes except the login page.
- Google OAuth consent screen must be **published** (unverified is fine for one personal account). In Testing status, refresh tokens expire after 7 days and the cloud job would break weekly. The token is stored in Secret Manager.
- Email and JD text are untrusted. They enter prompts only as quoted data. The LLM has no tools.
- Object storage bucket is private; downloads use presigned links with 15-minute expiry.
- Secrets: Secret Manager in the cloud; gitignored `app.env` and `.env.local` locally.

## 9. Error handling

| Step | Failure | Result |
|---|---|---|
| Gmail read or send | Auth or network error | Run marked failed; state is unchanged; retried next run |
| JD fetch | 429, 999, 5xx, network | Source stopped for this run after 3 consecutive failures; jobs stay `new` |
| Score or tailor | `LLMUnavailable` or budget reached | Step stops; jobs keep status; digest footer reports the count |
| Any step, one job | Unexpected exception | That job set to `error` with reason; run continues |
| Dashboard Tailor | `LLMUnavailable`, budget reached or fact check rejected | Row shows the reason; job goes back to `matched` (or `tailor_failed` after the fact check); Try again later |
| Dashboard Run now | A run already in progress | Refused with a message; the running job's progress is shown |
| Digest (optional) | Send fails | Jobs stay `kit_ready` and are included in the next digest |

## 10. Testing

- **Unit:** lifecycle transitions, fetcher routing, Gemini chain with simulated 503, 429 and invalid JSON, run budget, no-fabrication check, digest rendering (HTML snapshot).
- **Fetchers:** recorded Greenhouse, Lever, Ashby, Workday and Naukri responses replayed with `respx`.
- **Database:** regression test that simulates a dropped connection during a slow step and checks that earlier committed units survive.
- **Dashboard:** FastAPI TestClient for the auth allowlist, tabs, status actions, Tailor (success, rejected, Gemini unavailable, already tailoring, budget reached), Run now (started, refused while running) and downloads.
- **Dry run:** `jobagent daily --dry-run` runs every step but sends no email and changes no statuses.

## 11. Known limits

- The LinkedIn guest endpoint is unofficial and blocks datacenter IPs more often than residential ones. Blocked jobs fall back to `no_jd` and appear under "Check manually".
- The Naukri job API is unofficial and may change; the fallback is the email text.
- The Gemini free tier can be unavailable for hours. Jobs wait and are processed on a later run; nothing is lost.
- Applying stays manual by design.

## 12. Staged delivery

1. **Stabilize** (done): short transactions, `llm.py` with the Gemini chain, split `pipeline.py` into `evaluate.py` and `tailor.py`, unwire `jobagent apply` (keep `apply.py` and `browser_use`), new statuses and migration.
2. **Kits** (done for local files): no-fabrication check, `.docx` base resume kept in layout, kit folders named `<company>_<role>_<id>` with apply links, `applied` and `cleanup` commands (section 5.1.1). Still open: object storage upload, PDF rendering (dropped for now: DOCX only).
3. **Dashboard** (next; plan `docs/superpowers/plans/2026-12-28-dashboard.md`): section 7.2 first version, running locally: lists, Open job, matched skills, Tailor, downloads, Applied/Later/Dismiss, Run now.
4. **Cloud:** Neon Auth login for the dashboard, a kit storage layer with a local-folder and an object-storage version (so `applied`, `cleanup`, the dashboard downloads and tailoring work in both places), the JD fallback from the alert email text (LinkedIn blocks datacenter addresses), Docker image, Cloud Run Job (`jobagent daily` with `daily_kit_cap=0`) and Service (dashboard, with permission to start the Job for "Run now"), Cloud Scheduler (daily, 07:00 Asia/Kolkata), Secret Manager, a budget alert, a deploy script.
5. **Digest email** (optional, last; build only if the hosted dashboard is not enough): `gmail.send`, one HTML email per day with a card per job, dry-run mode. Section 7.1 applies, except PDFs become DOCX and the attachment limit becomes 10 jobs.
6. **Later dashboard additions:** Regenerate with a note, Runs page, detail page, filters. JD coverage (ATS and Naukri fetchers).
