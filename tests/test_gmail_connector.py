"""Gmail adapter against a small mailbox made of MockTransport.

Reply and error bodies have the shapes in Google's Gmail API documentation. Nothing here
was checked against a live account.
"""

import base64

import httpx
import pytest

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderValidationError,
)
from arc.services.connector_providers.fake_google import FakeGmailProvider
from arc.services.connector_providers.gmail import GmailProviderAdapter

CREDENTIAL = ProviderCredential(ConnectorProvider.GMAIL, "token-for-tests")
LABEL = "Label_1"


def _part(mime: str, text: str, charset: str = "utf-8", **extra) -> dict:
    data = base64.urlsafe_b64encode(text.encode(charset)).decode().rstrip("=")
    header = {"name": "Content-Type", "value": f'{mime}; charset="{charset}"'}
    return {"mimeType": mime, "headers": [header], "body": {"data": data}, **extra}


def _message(number: int, payload: dict, labels=(LABEL,), subject="Billing") -> dict:
    headers = [{"name": "Subject", "value": subject}, {"name": "From", "value": "ann@example.com"}]
    return {
        "id": f"m{number}",
        "labelIds": list(labels),
        "internalDate": str(1_700_000_000_000 + number),
        "payload": {**payload, "headers": headers + payload.get("headers", [])},
    }


class Mailbox:
    def __init__(self):
        self.threads = {}
        self.history = []
        self.answers = {}
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        query = request.url.params
        if path in self.answers:
            return self.answers[path]
        if path == "labels":
            labels = [
                {"id": "INBOX", "name": "INBOX", "type": "system"},
                {"id": LABEL, "name": "Support", "type": "user"},
            ]
            return httpx.Response(200, json={"labels": labels})
        if path == f"labels/{LABEL}":
            return httpx.Response(200, json={"id": LABEL})
        if path == "profile":
            return httpx.Response(200, json={"historyId": "100"})
        if path == "threads":
            ids = [{"id": key} for key in self.threads]
            start = int(query.get("pageToken", 0))
            end = start + int(query["maxResults"])
            body = {"threads": ids[start:end]}
            if end < len(ids):
                body["nextPageToken"] = str(end)
            return httpx.Response(200, json=body)
        if path == "history":
            body = {"history": self.history, "historyId": "200"}
            return httpx.Response(200, json=body)
        thread_id = path.removeprefix("threads/")
        if thread_id not in self.threads:
            return httpx.Response(404, json={"error": {"code": 404}})
        return httpx.Response(200, json={"id": thread_id, "messages": self.threads[thread_id]})

    def adapter(self):
        return GmailProviderAdapter(httpx.AsyncClient(transport=httpx.MockTransport(self)))


async def test_one_document_per_conversation_over_two_pages():
    mailbox = Mailbox()
    html = (
        "<html><head><title>x</title><style>p{color:red}</style></head>"
        "<body><p>Total: 5&nbsp;&euro;</p><script>steal()</script></body></html>"
    )
    mailbox.threads["t1"] = [
        _message(1, _part("text/plain", "Grüße, when is the invoice due?", "iso-8859-1")),
        _message(2, _part("text/plain", "Draft reply"), labels=(LABEL, "DRAFT")),
        _message(3, _part("text/plain", "Never labelled"), labels=("INBOX",)),
    ]
    mailbox.threads["t2"] = [
        _message(
            4,
            {
                "mimeType": "multipart/mixed",
                "parts": [
                    _part("text/html", html),
                    _part("text/plain", "attached notes", filename="notes.txt"),
                ],
            },
            subject="",
        )
    ]
    adapter = mailbox.adapter()

    first = await adapter.fetch(CREDENTIAL, "support", None, 1)
    second = await adapter.fetch(CREDENTIAL, "support", first.cursor, 1)

    assert first.has_more and not second.has_more
    [thread], [other] = first.records, second.records
    assert (thread.source_id, thread.title) == ("t1", "Billing")
    assert "Grüße, when is the invoice due?" in thread.content
    assert "Draft reply" not in thread.content and "Never labelled" not in thread.content
    assert other.title == "(no subject)"
    assert "Total: 5 €" in other.content
    for hidden in ("steal", "color", "attached notes", "<p>"):
        assert hidden not in other.content


async def test_history_rereads_touched_conversations_and_drops_the_rest():
    mailbox = Mailbox()
    mailbox.threads = {
        "t1": [_message(1, _part("text/plain", "First question about billing."))],
        "t2": [_message(2, _part("text/plain", "Label will be removed."))],
        "t3": [_message(3, _part("text/plain", "Will be deleted for good."))],
    }
    cursor = (await mailbox.adapter().fetch(CREDENTIAL, "Support")).cursor
    mailbox.threads["t1"].append(_message(4, _part("text/plain", "A reply arrives.")))
    mailbox.threads["t2"][0]["labelIds"] = ["INBOX"]
    del mailbox.threads["t3"]
    mailbox.history = [
        {"messagesAdded": [{"message": {"threadId": "t1", "labelIds": [LABEL]}}]},
        {"messagesAdded": [{"message": {"threadId": "elsewhere", "labelIds": ["INBOX"]}}]},
        {"labelsRemoved": [{"message": {"threadId": "t2"}, "labelIds": [LABEL]}]},
        {"messagesDeleted": [{"message": {"threadId": "t3"}}]},
    ]

    result = await mailbox.adapter().fetch(CREDENTIAL, "Support", cursor)

    assert [r.source_id for r in result.records] == ["t1"]
    assert "A reply arrives." in result.records[0].content
    assert result.deleted == ("t2", "t3")
    assert '"history": "200"' in result.cursor
    assert not any("elsewhere" in r.url.path for r in mailbox.requests)


async def test_an_expired_history_id_reads_from_the_beginning():
    mailbox = Mailbox()
    cursor = (await mailbox.adapter().fetch(CREDENTIAL, "Support")).cursor
    mailbox.answers["history"] = httpx.Response(404, json={"error": {"code": 404}})
    with pytest.raises(ProviderCursorExpired):
        await mailbox.adapter().fetch(CREDENTIAL, "Support", cursor)


@pytest.mark.parametrize("target", ["INBOX", "No such label"])
async def test_never_the_whole_mailbox(target):
    with pytest.raises(ProviderValidationError):
        await Mailbox().adapter().fetch(CREDENTIAL, target)


def _error(status: int, reason: str) -> httpx.Response:
    entry = {"domain": "usageLimits", "reason": reason, "message": reason}
    return httpx.Response(
        status, json={"error": {"errors": [entry], "code": status}}, headers={"Retry-After": "7"}
    )


@pytest.mark.parametrize(
    "response, error",
    [
        (_error(429, "rateLimitExceeded"), ProviderRateLimitError),
        (_error(403, "rateLimitExceeded"), ProviderRateLimitError),
        (_error(403, "domainPolicy"), ProviderAuthError),
        (httpx.Response(200, json={"labels": "all"}), ProviderResponseError),
    ],
)
async def test_refusals_and_malformed_answers(response, error):
    mailbox = Mailbox()
    mailbox.answers["labels"] = response
    with pytest.raises(error) as raised:
        await mailbox.adapter().fetch(CREDENTIAL, "Support")
    assert type(raised.value) is error
    if error is ProviderRateLimitError:
        assert raised.value.retry_after == 7


async def test_fake_has_a_second_page_a_change_and_a_deletion():
    fake = FakeGmailProvider()
    first = await fake.fetch(CREDENTIAL, "Support")
    second = await fake.fetch(CREDENTIAL, "Support", first.cursor)
    third = await fake.fetch(CREDENTIAL, "Support", second.cursor)
    assert first.has_more and len(first.records) + len(second.records) == 3
    assert [r.source_id for r in third.records] == ["fake-thread-1"]
    assert third.deleted == ("fake-thread-2",)
