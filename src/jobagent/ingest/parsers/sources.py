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
