"""Read-only Gmail access: list alert emails matching a query and return their HTML bodies."""

import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# gmail.send is added back when the digest email lands (needs a fresh `jobagent gmail-auth`).
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


@dataclass
class EmailMessage:
    id: str
    sender: str
    subject: str
    html: str


class EmailSource(Protocol):
    def fetch(self, query: str) -> list[EmailMessage]: ...


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _find_html(part: dict[str, Any]) -> str | None:
    if part.get("mimeType") == "text/html" and part.get("body", {}).get("data"):
        return _decode(part["body"]["data"])
    for child in part.get("parts", []) or []:
        found = _find_html(child)
        if found:
            return found
    return None


def _header(message: dict[str, Any], name: str) -> str:
    for header in message.get("payload", {}).get("headers", []):
        if header["name"].lower() == name.lower():
            return header["value"]
    return ""


class GmailClient:
    def __init__(self, service: Any):
        self._service = service

    def fetch(self, query: str) -> list[EmailMessage]:
        messages = self._service.users().messages()
        ids: list[str] = []
        token: str | None = None
        while True:
            page = messages.list(userId="me", q=query, pageToken=token).execute()
            ids += [m["id"] for m in page.get("messages", [])]
            token = page.get("nextPageToken")
            if not token:
                break
        print(f"Gmail: reading {len(ids)} alert emails", flush=True)
        result = []
        for number, message_id in enumerate(ids, 1):
            if number % 10 == 0:
                print(f"  read {number}/{len(ids)} emails", flush=True)
            message = messages.get(userId="me", id=message_id, format="full").execute()
            html = _find_html(message.get("payload", {}))
            if html:
                result.append(
                    EmailMessage(
                        id=message_id,
                        sender=_header(message, "From"),
                        subject=_header(message, "Subject"),
                        html=html,
                    )
                )
        return result


def authorize(credentials_file: str, token_file: str) -> Credentials:
    """One-time interactive OAuth flow. Run this on your own machine, not in the cloud."""
    flow = InstalledAppFlow.from_client_secrets_file(credentials_file, SCOPES)
    creds = flow.run_local_server(port=0)
    Path(token_file).parent.mkdir(parents=True, exist_ok=True)
    Path(token_file).write_text(creds.to_json())
    return creds


def build_client(token_file: str) -> GmailClient:
    """Create a client from a saved token file, refreshing the access token when needed."""
    creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        try:
            Path(token_file).write_text(creds.to_json())
        except OSError:
            pass  # read-only mount (e.g. a Cloud Run secret volume): refresh again next run
    return GmailClient(build("gmail", "v1", credentials=creds, cache_discovery=False))
