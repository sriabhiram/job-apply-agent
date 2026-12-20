import pytest

from jobagent.urls import (
    ats_job_id,
    cross_key,
    dedupe_key,
    indeed_job_key,
    linkedin_job_id,
    naukri_job_id,
    normalize_url,
)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.linkedin.com/jobs/view/3812345678/?trackingId=abc&refId=x", "3812345678"),
        ("https://www.linkedin.com/comm/jobs/view/3812345678?trk=eml", "3812345678"),
        ("https://in.linkedin.com/jobs/view/software-engineer-at-acme-3812345678", "3812345678"),
        (
            "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=3812345678",
            "3812345678",
        ),
        (
            "https://www.linkedin.com/jobs/search/?currentJobId=3812345678&keywords=python",
            "3812345678",
        ),
        ("https://www.linkedin.com/in/someone", None),
        ("https://example.com/jobs/view/3812345678", None),
    ],
)
def test_linkedin_job_id(url, expected):
    assert linkedin_job_id(url) == expected


def test_indeed_job_key():
    assert indeed_job_key("https://in.indeed.com/viewjob?jk=abc123def456&tk=zzz") == "abc123def456"
    assert indeed_job_key("https://in.indeed.com/rc/clk?jk=abc123def456&fccid=1") == "abc123def456"
    assert indeed_job_key("https://in.indeed.com/jobs?q=python") is None
    assert indeed_job_key("https://example.com/viewjob?jk=abc") is None


def test_naukri_job_id():
    url = (
        "https://www.naukri.com/job-listings-python-developer-acme-bengaluru-3-to-6-years-"
        "120125001234?src=jobsearchDesk&sid=1"
    )
    assert naukri_job_id(url) == "120125001234"
    assert naukri_job_id("https://www.naukri.com/mnjuser/homepage") is None
    assert naukri_job_id("https://example.com/job-listings-x-120125001234") is None


def test_ats_job_id():
    assert (
        ats_job_id("https://boards.greenhouse.io/acme/jobs/4455667788")
        == "greenhouse:acme:4455667788"
    )
    assert (
        ats_job_id("https://acme.com/careers?gh_jid=4455667788") == "greenhouse:acme.com:4455667788"
    )
    assert (
        ats_job_id("https://jobs.lever.co/acme/0f1e2d3c-1111-2222-3333-444455556666/apply")
        == "lever:acme:0f1e2d3c-1111-2222-3333-444455556666"
    )
    assert ats_job_id("https://acme.com/careers/12") is None


def test_normalize_url_drops_tracking_and_sorts_rest():
    a = "https://Careers.Acme.com/jobs/12/?utm_source=x&gh_jid=9&trackingId=t#frag"
    b = "https://careers.acme.com/jobs/12?gh_jid=9"
    assert normalize_url(a) == normalize_url(b) == "https://careers.acme.com/jobs/12?gh_jid=9"


def test_cross_key_normalizes_text():
    assert cross_key("Acme, Inc.", "Senior Python  Developer", "Bengaluru") == (
        "acme inc|senior python developer|bengaluru"
    )
    assert cross_key(None, "Developer", "Pune") is None
    assert cross_key("Acme", None, "Pune") is None
    assert cross_key("Acme", "Developer", None) == "acme|developer|"


def test_dedupe_key_prefers_ids_then_url():
    assert dedupe_key("linkedin", "https://www.linkedin.com/jobs/view/3812345678/?trk=1") == (
        "linkedin:3812345678"
    )
    assert dedupe_key("indeed", "https://in.indeed.com/viewjob?jk=abc123") == "indeed:abc123"
    assert dedupe_key("naukri", "https://www.naukri.com/job-listings-x-y-120125001234") == (
        "naukri:120125001234"
    )
    assert dedupe_key("company", "https://boards.greenhouse.io/acme/jobs/55") == (
        "ats:greenhouse:acme:55"
    )
    assert dedupe_key("company", "https://acme.com/careers/12?utm_source=x") == (
        "url:https://acme.com/careers/12"
    )
