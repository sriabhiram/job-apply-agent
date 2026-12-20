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
