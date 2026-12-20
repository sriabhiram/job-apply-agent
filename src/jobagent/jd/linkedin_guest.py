"""Fetch a public LinkedIn job description by job ID, without logging in.

This uses LinkedIn's unauthenticated guest endpoint. It is unofficial and may change, so every
failure degrades gracefully: `None` means the posting is gone, `FetchError` means "try again later".
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from bs4 import BeautifulSoup
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)
from tenacity.wait import wait_base

GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
_HEADERS = {"User-Agent": "Mozilla/5.0 (personal job-alert triage script)"}


class FetchError(Exception):
    """Transient failure (rate limit, network, 5xx). The caller should retry on a later run."""


@dataclass
class GuestJob:
    description: str
    title: str | None = None
    company: str | None = None
    criteria: dict[str, str] = field(default_factory=dict)


def _text(node) -> str | None:
    if node is None:
        return None
    value = " ".join(node.get_text(" ", strip=True).split())
    return value or None


def parse_guest_html(html: str) -> GuestJob | None:
    """Return None when the page has no job description."""
    soup = BeautifulSoup(html, "lxml")
    body = soup.select_one(".show-more-less-html__markup")
    if body is None:
        return None
    description = body.get_text("\n", strip=True)
    if not description:
        return None
    criteria: dict[str, str] = {}
    for item in soup.select(".description__job-criteria-item"):
        key = _text(item.select_one(".description__job-criteria-subheader"))
        value = _text(item.select_one(".description__job-criteria-text"))
        if key and value:
            criteria[key] = value
    return GuestJob(
        description=description,
        title=_text(soup.select_one(".top-card-layout__title")),
        company=_text(soup.select_one(".topcard__org-name-link, .top-card-layout__card a")),
        criteria=criteria,
    )


class LinkedInGuestClient:
    def __init__(
        self,
        http: httpx.Client | None = None,
        *,
        min_interval: float = 6.0,
        retry_wait: wait_base | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._http = http or httpx.Client(timeout=20.0, headers=_HEADERS, follow_redirects=True)
        self._min_interval = min_interval
        self._retry_wait = retry_wait or wait_exponential(multiplier=2, max=30)
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    def _throttle(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _get(self, job_id: str) -> httpx.Response:
        self._throttle()
        try:
            response = self._http.get(GUEST_URL.format(job_id=job_id))
        except httpx.TransportError as exc:
            raise FetchError(f"network error: {exc}") from exc
        if response.status_code in (429, 999) or response.status_code >= 500:
            raise FetchError(f"LinkedIn returned {response.status_code}")
        return response

    def fetch(self, job_id: str) -> GuestJob | None:
        """GuestJob on success; None if the posting is gone or has no description."""
        retrying = Retrying(
            retry=retry_if_exception_type(FetchError),
            stop=stop_after_attempt(3),
            wait=self._retry_wait,
            reraise=True,
        )
        response = retrying(self._get, job_id)
        if response.status_code in (404, 410):
            return None
        if response.status_code != 200:
            raise FetchError(f"unexpected status {response.status_code}")
        return parse_guest_html(response.text)
