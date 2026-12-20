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
