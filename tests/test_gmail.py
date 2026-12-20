import base64

from jobagent.ingest.gmail import GmailClient


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class _Exec:
    def __init__(self, value):
        self._value = value

    def execute(self):
        return self._value


class FakeMessages:
    def __init__(self):
        self.list_calls = []
        self.pages = {
            None: {"messages": [{"id": "m1"}], "nextPageToken": "p2"},
            "p2": {"messages": [{"id": "m2"}, {"id": "m3"}]},
        }
        self.bodies = {
            "m1": {
                "payload": {
                    "headers": [
                        {"name": "From", "value": "a@linkedin.com"},
                        {"name": "Subject", "value": "S1"},
                    ],
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": _b64("plain")}},
                        {"mimeType": "text/html", "body": {"data": _b64("<p>hello</p>")}},
                    ],
                }
            },
            "m2": {
                "payload": {
                    "headers": [{"name": "from", "value": "b@indeed.com"}],
                    "mimeType": "multipart/mixed",
                    "parts": [
                        {
                            "mimeType": "multipart/alternative",
                            "parts": [
                                {"mimeType": "text/html", "body": {"data": _b64("<b>nested</b>")}}
                            ],
                        }
                    ],
                }
            },
            "m3": {"payload": {"mimeType": "text/plain", "body": {"data": _b64("no html")}}},
        }

    def list(self, userId, q, pageToken=None):
        self.list_calls.append((q, pageToken))
        return _Exec(self.pages[pageToken])

    def get(self, userId, id, format):
        return _Exec(self.bodies[id])


class FakeService:
    def __init__(self):
        self.msgs = FakeMessages()

    def users(self):
        return self

    def messages(self):
        return self.msgs


def test_fetch_paginates_and_extracts_html():
    service = FakeService()
    emails = GmailClient(service).fetch("label:job-alerts after:1")
    assert service.msgs.list_calls == [
        ("label:job-alerts after:1", None),
        ("label:job-alerts after:1", "p2"),
    ]
    assert [(e.id, e.sender, e.html) for e in emails] == [
        ("m1", "a@linkedin.com", "<p>hello</p>"),
        ("m2", "b@indeed.com", "<b>nested</b>"),
    ]
    assert emails[0].subject == "S1"
