from pathlib import Path

from jobagent.ingest.parsers import parse_email

FIXTURES = Path(__file__).parent / "fixtures"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_linkedin_alert_extracts_one_lead_per_job_with_details():
    leads = parse_email(
        "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>", _html("linkedin_alert.html"), "m1"
    )
    assert [(lead.url, lead.title, lead.company, lead.location) for lead in leads] == [
        (
            "https://www.linkedin.com/jobs/view/3812345678/",
            "Senior Python Developer",
            "Acme Corp",
            "Bengaluru, Karnataka, India",
        ),
        (
            "https://www.linkedin.com/jobs/view/3999999999/",
            "Backend Engineer",
            "Globex",
            "Hyderabad, Telangana, India",
        ),
    ]
    assert all(lead.source == "linkedin" and lead.email_id == "m1" for lead in leads)


def test_indeed_alert():
    leads = parse_email("alert@indeed.com", _html("indeed_alert.html"))
    assert [(lead.title, lead.source) for lead in leads] == [
        ("Data Engineer", "indeed"),
        ("ML Engineer", "indeed"),
    ]
    assert (leads[0].company, leads[0].location) == ("Initech", "Pune, Maharashtra")
    assert (leads[1].company, leads[1].location) == ("Umbrella", "Remote")


def test_naukri_alert_strips_tracking():
    leads = parse_email("naukrialerts@naukri.com", _html("naukri_alert.html"))
    assert len(leads) == 1
    lead = leads[0]
    assert lead.url == (
        "https://www.naukri.com/job-listings-python-developer-acme-bengaluru-3-to-6-years-120125001234"
    )
    assert (lead.title, lead.company, lead.location) == (
        "Python Developer",
        "Acme Technologies",
        "Bengaluru",
    )


def test_company_alert_finds_ats_links_and_unwraps_redirects():
    leads = parse_email("jobs@acme.com", _html("company_alert.html"))
    assert [(lead.title, lead.url) for lead in leads] == [
        ("Platform Engineer", "https://boards.greenhouse.io/acme/jobs/4455667788"),
        ("SRE", "https://jobs.lever.co/acme/0f1e2d3c-1111-2222-3333-444455556666"),
    ]
    assert all(lead.source == "company" for lead in leads)


def test_empty_html_returns_no_leads():
    assert parse_email("alerts@linkedin.com", "<html></html>") == []
