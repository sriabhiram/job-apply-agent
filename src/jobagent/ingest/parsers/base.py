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
