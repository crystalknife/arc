"""Gmail connector: the conversations under one label of one mailbox.

One document per conversation, because a reply is hard to understand without what it answers.
It stays correct from the history: whatever touches a message names its conversation, and that
conversation is read again as a whole. When no message in it carries the label any more, its
document goes. Only messages that carry the label are included.

Attachments are not read. Mail is written by strangers: it is stored as data and followed by nobody.

shortcut: a long text body that Gmail returns only as an attachment id is left out.
"""

import base64
import binascii
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderCredential,
    ProviderCursorExpired,
    ProviderFetchResult,
    ProviderRecord,
    ProviderResponseError,
    ProviderValidationError,
    decode_cursor,
)
from arc.services.connector_providers.google_api import (
    GoogleReply,
    google_get,
    google_id,
    json_object,
    objects,
)

GMAIL_URL = "https://gmail.googleapis.com/gmail/v1/users/me"

#: Each conversation is one request, so a page stays small enough for one short request.
THREADS_PER_PAGE = 20
HISTORY_PER_PAGE = 20
MAX_CONTENT_CHARS = 200_000
_MAX_PART_DEPTH = 20
#: A message here is not part of what the label holds.
_HIDDEN = {"TRASH", "SPAM", "DRAFT"}


def validate_gmail_target(target: str) -> str:
    """A label name or id."""
    if not target or len(target) > 225 or not target.isprintable():
        raise ProviderValidationError("Gmail connector target must be the name of a label")
    return target


class GmailProviderAdapter:
    """httpx-based Gmail adapter; endpoints are code-defined constants."""

    provider = ConnectorProvider.GMAIL

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_gmail_target(target)
        position = decode_cursor(cursor, "label", "history")
        if cursor is None:
            label = await self._label_id(credential, target)
            # Taken before listing, so mail that arrives meanwhile is in the history.
            history = json_object(await self._get(credential, "profile")).get("historyId")
            position = {"label": label, "history": _history_id(history), "list": ""}
        else:
            # Without this a deleted label would look like a label where nothing happens.
            json_object(await self._get(credential, f"labels/{google_id(position['label'])}"))
        if "list" in position:
            return await self._list(credential, position, max(1, min(limit, THREADS_PER_PAGE)))
        return await self._history(credential, position, max(1, min(limit, HISTORY_PER_PAGE)))

    async def _list(
        self, credential: ProviderCredential, position: Dict[str, str], size: int
    ) -> ProviderFetchResult:
        params: Dict[str, Any] = {"labelIds": position["label"], "maxResults": size}
        if position["list"]:
            params["pageToken"] = position["list"]
        payload = json_object(await self._get(credential, "threads", params))
        records = []
        for thread in objects(payload, "threads"):
            record = await self._thread(credential, position["label"], google_id(thread.get("id")))
            if record:
                records.append(record)
        after = {"label": position["label"], "history": position["history"]}
        if payload.get("nextPageToken"):
            after["list"] = str(payload["nextPageToken"])
        return ProviderFetchResult(
            provider=self.provider,
            records=records,
            cursor=json.dumps(after),
            has_more="list" in after,
        )

    async def _history(
        self, credential: ProviderCredential, position: Dict[str, str], size: int
    ) -> ProviderFetchResult:
        label = position["label"]
        params: Dict[str, Any] = {"startHistoryId": position["history"], "maxResults": size}
        if position.get("page"):
            params["pageToken"] = position["page"]
        # No labelId filter: it could hide the very change that takes the label away.
        reply = await self._get(credential, "history", params)
        if reply.status == 404:
            raise ProviderCursorExpired("Gmail no longer has this history")
        payload = json_object(reply)

        records, deleted = [], []
        for thread_id in _touched(objects(payload, "history"), label):
            record = await self._thread(credential, label, thread_id)
            if record:
                records.append(record)
            else:
                deleted.append(thread_id)
        after = {"label": label, "history": position["history"]}
        more = payload.get("nextPageToken")
        if more:
            after["page"] = str(more)
        else:
            after["history"] = _history_id(payload.get("historyId"))
        return ProviderFetchResult(
            provider=self.provider,
            records=records,
            cursor=json.dumps(after),
            has_more=bool(more),
            deleted=tuple(deleted),
        )

    async def _label_id(self, credential: ProviderCredential, target: str) -> str:
        payload = json_object(await self._get(credential, "labels"))
        for label in objects(payload, "labels"):
            name = str(label.get("name", ""))
            if label.get("id") == target or name.casefold() == target.casefold():
                # INBOX and the other system labels would bring in the whole mailbox.
                if label.get("type") != "user":
                    raise ProviderValidationError(
                        "Choose a label you created, not a Gmail system label"
                    )
                return google_id(label.get("id"))
        raise ProviderValidationError("The mailbox has no label with this name")

    async def _thread(
        self, credential: ProviderCredential, label: str, thread_id: str
    ) -> Optional[ProviderRecord]:
        """One conversation as a record, or None when the label holds nothing of it."""
        reply = await self._get(credential, f"threads/{thread_id}", {"format": "full"})
        # Gone, or too large to read: either way there is no document for it.
        if reply.status == 404 or (reply.status == 200 and reply.body is None):
            return None
        messages = [
            message
            for message in objects(json_object(reply), "messages")
            if label in _labels(message) and not _HIDDEN & _labels(message)
        ]
        if not messages:
            return None
        headers = [_headers(message.get("payload")) for message in messages]
        subject = headers[0].get("subject", "").strip()[:500] or "(no subject)"
        parts = [f"Email conversation: {subject}"]
        for message, header in zip(messages, headers):
            lines = [
                f"{name}: {header[name.lower()]}"
                for name in ("From", "To", "Cc", "Date")
                if header.get(name.lower())
            ]
            parts.append("\n".join(lines) + "\n\n" + _body(message.get("payload")))
        try:
            return ProviderRecord(
                source_id=thread_id,
                title=subject,
                content="\n\n".join(parts)[:MAX_CONTENT_CHARS].strip(),
                author=headers[0].get("from", "")[:255] or None,
                external_created_at=_time(messages[0]),
                external_updated_at=_time(messages[-1]),
                container_id=label,
            )
        except ValueError as exc:
            raise ProviderResponseError("Gmail sent invalid message details") from exc

    async def _get(
        self, credential: ProviderCredential, path: str, params: Optional[dict] = None
    ) -> GoogleReply:
        url = f"{GMAIL_URL}/{path}"
        return await google_get(self.provider, self._client, credential, url, params)


def _history_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,30}", value):
        raise ProviderResponseError("Gmail sent an invalid history id")
    return value


def _labels(message: dict) -> set:
    labels = message.get("labelIds")
    return {str(label) for label in labels} if isinstance(labels, list) else set()


def _touched(history: list, label: str) -> List[str]:
    """The conversations that may look different now, each once."""
    found: Dict[str, None] = {}
    for entry in history:
        for kind in ("messagesAdded", "messagesDeleted", "labelsAdded", "labelsRemoved"):
            for change in objects(entry, kind):
                message = change.get("message")
                if not isinstance(message, dict):
                    raise ProviderResponseError("Gmail sent an invalid history entry")
                if kind == "messagesAdded":
                    # New mail elsewhere is skipped, when Gmail says where it is.
                    if "labelIds" in message and label not in _labels(message):
                        continue
                elif kind != "messagesDeleted":
                    if not ({label} | _HIDDEN) & _labels(change):
                        continue
                found[google_id(message.get("threadId"))] = None
    return list(found)


def _headers(payload: Any) -> Dict[str, str]:
    headers = payload.get("headers") if isinstance(payload, dict) else None
    return {
        str(h.get("name", "")).lower(): str(h.get("value", ""))[:2000]
        for h in (headers if isinstance(headers, list) else [])
        if isinstance(h, dict)
    }


def _time(message: dict) -> Optional[str]:
    try:
        moment = datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _body(payload: Any) -> str:
    """The plain text of a message, else its HTML as text."""
    found: Dict[str, List[str]] = {"text/plain": [], "text/html": []}

    def walk(part: Any, depth: int) -> None:
        if not isinstance(part, dict) or depth > _MAX_PART_DEPTH or part.get("filename"):
            return  # a part with a file name is an attachment
        mime = str(part.get("mimeType", "")).lower()
        body = part.get("body")
        if mime in found and isinstance(body, dict) and body.get("data"):
            found[mime].append(_decode(body["data"], _headers(part).get("content-type", "")))
        children = part.get("parts")
        if mime.startswith("multipart/") and isinstance(children, list):
            for child in children:
                walk(child, depth + 1)

    walk(payload, 0)
    if found["text/plain"]:
        return "\n".join(found["text/plain"]).strip()
    return "\n".join(_html_to_text(html) for html in found["text/html"]).strip()


def _decode(data: Any, content_type: str) -> str:
    """Gmail's base64url, often without padding, in the charset the part declares."""
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (TypeError, ValueError, binascii.Error) as exc:
        raise ProviderResponseError("Gmail sent an unreadable message body") from exc
    declared = re.search(r'charset\s*=\s*"?([\w.:-]+)', content_type, re.IGNORECASE)
    try:
        return raw.decode(declared[1] if declared else "utf-8", "replace")
    except (LookupError, ValueError):
        return raw.decode("utf-8", "replace")


class _Text(HTMLParser):
    _SKIP = {"script", "style", "title", "template"}
    _BLOCK = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "blockquote", "table"}

    def __init__(self):
        super().__init__()
        self.parts: List[str] = []
        self._skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")
        elif tag == "td":
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skipping:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)
