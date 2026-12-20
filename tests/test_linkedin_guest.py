from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from jobagent.jd.linkedin_guest import FetchError, LinkedInGuestClient, parse_guest_html

HTML = (Path(__file__).parent / "fixtures" / "linkedin_guest_job.html").read_text()
URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/3812345678"


def _client(**kw):
    return LinkedInGuestClient(
        httpx.Client(), min_interval=0, retry_wait=wait_none(), sleep=lambda _s: None, **kw
    )


def test_parse_guest_html():
    job = parse_guest_html(HTML)
    assert job is not None
    assert "We are hiring a Senior Python Developer." in job.description
    assert "5+ years of Python" in job.description
    assert job.title == "Senior Python Developer"
    assert job.company == "Acme Corp"
    assert job.criteria == {"Seniority level": "Mid-Senior level", "Employment type": "Full-time"}


def test_parse_guest_html_without_description_is_none():
    assert parse_guest_html("<html><body>Sign in</body></html>") is None


@respx.mock
def test_fetch_success():
    respx.get(URL).respond(200, text=HTML)
    job = _client().fetch("3812345678")
    assert job and job.title == "Senior Python Developer"


@respx.mock
def test_fetch_gone_returns_none():
    respx.get(URL).respond(404)
    assert _client().fetch("3812345678") is None


@respx.mock
def test_fetch_retries_then_succeeds():
    route = respx.get(URL).mock(side_effect=[httpx.Response(429), httpx.Response(200, text=HTML)])
    assert _client().fetch("3812345678") is not None
    assert route.call_count == 2


@respx.mock
def test_fetch_gives_up_after_three_attempts():
    route = respx.get(URL).respond(429)
    with pytest.raises(FetchError):
        _client().fetch("3812345678")
    assert route.call_count == 3


@respx.mock
def test_throttle_sleeps_between_requests():
    respx.get(URL).respond(200, text=HTML)
    sleeps: list[float] = []
    now = [100.0]
    client = LinkedInGuestClient(
        httpx.Client(),
        min_interval=6.0,
        retry_wait=wait_none(),
        sleep=sleeps.append,
        clock=lambda: now[0],
    )
    client.fetch("3812345678")
    now[0] += 2.0
    client.fetch("3812345678")
    assert sleeps == [pytest.approx(4.0)]
