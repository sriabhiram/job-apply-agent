from typing import Literal

from pydantic import BaseModel

Source = Literal["linkedin", "indeed", "naukri", "company"]


class JobLead(BaseModel):
    """A job found in an alert email, before any evaluation."""

    source: Source
    url: str
    title: str | None = None
    company: str | None = None
    location: str | None = None
    email_id: str | None = None
