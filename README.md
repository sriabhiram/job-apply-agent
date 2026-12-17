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
| Language | Python |
| LLM | Google Gemini (behind a thin provider interface) |
| Database | PostgreSQL on Neon (free tier), connected once per run |
| Browser automation | Playwright, with a Gemini-driven form agent |
| Dashboard | FastAPI web app |
| Email | Gmail API, read-only |
| Hosting | Scheduled container job in the cloud, plus the dashboard service |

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
