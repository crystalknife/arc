"""Slack connector adapter (ADR-002, ADR-013).

Live mode calls the code-defined Slack Web API: the channel list is
resolved by name (never by tenant-supplied URLs) and messages are fetched
from the channel history. Responses carry Slack's ``ok`` flag and are
validated; unexpected shapes fail closed.

The adapter has a read side (``fetch``) and an act side (``act``, posting
a message). They are the same class because they speak the same API, but
they are never the same credential: ``act`` is called with an ``ACT``-
scoped credential, which at Slack means a token carrying ``chat:write``
rather than the history scopes ``fetch`` needs.
"""

import json
import re
from typing import Any, Dict, Optional

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAction,
    ProviderActionResult,
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderFetchResult,
    ProviderRateLimitError,
    ProviderRecord,
    ProviderResponseError,
    ProviderTransportError,
    ProviderValidationError,
    decode_cursor,
    parse_provider_json,
    retry_after_seconds,
)
from arc.services.connector_providers.targets import assert_approved_provider_url

SLACK_CONVERSATIONS_LIST_URL = "https://slack.com/api/conversations.list"
SLACK_CONVERSATIONS_HISTORY_URL = "https://slack.com/api/conversations.history"
SLACK_CHAT_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"

#: Slack truncates beyond roughly 4000 characters and starts splitting
#: messages. Refuse rather than post something the caller did not write.
SLACK_MAX_MESSAGE_CHARS = 3000

_SLACK_CHANNEL_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{0,79}$")

# shortcut: channel lookup stops after 20 pages (~4000 channels), raise it if a workspace is bigger
_CHANNEL_PAGE_SIZE = 200
_MAX_CHANNEL_PAGES = 20

_DEFAULT_TIMEOUT = httpx.Timeout(10.0)

_AUTH_ERRORS = {
    "invalid_auth",
    "account_inactive",
    "token_revoked",
    "token_expired",
    "not_authed",
}
_TARGET_ERRORS = {"channel_not_found", "not_in_channel"}

# Messages are mostly corrected within a day, and Slack does not report later changes.
_OVERLAP_SECONDS = 86_400


def validate_slack_target(target: str) -> str:
    """Validate a Slack connector target (channel name)."""
    if not target or not _SLACK_CHANNEL_RE.match(target):
        raise ProviderValidationError(
            "Slack connector target must be a channel name "
            "(lowercase letters, digits, dashes, underscores)"
        )
    return target


class SlackProviderAdapter:
    """httpx-based Slack adapter; endpoints are code-defined constants."""

    provider = ConnectorProvider.SLACK

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        """Read messages from the newest back to where the last read started.

        shortcut: the history does not say what was deleted, or edited after a day, so ARC keeps
        the old text until everything is read again. Use Slack's Events API if that matters.
        """
        validate_slack_target(target)
        position = decode_cursor(cursor, "channel")
        channel_id = position.get("channel") or await self._resolve_channel_id(credential, target)
        headers = {"Authorization": f"Bearer {credential.token}"}
        params: Dict[str, Any] = {"channel": channel_id, "limit": max(1, min(int(limit), 100))}
        if position.get("oldest"):
            params["oldest"] = position["oldest"]
        if position.get("next"):
            params["cursor"] = position["next"]
        response = await self._request(
            "GET", SLACK_CONVERSATIONS_HISTORY_URL, headers=headers, params=params
        )
        payload = parse_provider_json(response)
        _assert_slack_ok(payload)
        messages = payload.get("messages", [])
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ProviderResponseError("Slack messages must be a list of objects")
        records = [
            _parse_slack_message(message, target)
            for message in messages
            # Image and file posts carry no text: there is nothing to ingest.
            if message.get("text")
        ]
        # The newest message is on the first page; what arrives meanwhile is read next time.
        newest = position.get("newest") or (messages[0].get("ts") if messages else None)
        metadata = payload.get("response_metadata")
        next_page = metadata.get("next_cursor") if isinstance(metadata, dict) else None
        after = {"channel": channel_id, "oldest": position.get("oldest")}
        if next_page:
            after |= {"next": next_page, "newest": newest}
        elif newest:
            after["oldest"] = _before(newest)
        return ProviderFetchResult(
            provider=self.provider,
            records=records,
            cursor=json.dumps(after),
            has_more=bool(next_page),
        )

    async def act(
        self,
        credential: ProviderCredential,
        action: ProviderAction,
    ) -> ProviderActionResult:
        """Post one message to a channel (ADR-013).

        The channel is resolved by name exactly as ``fetch`` resolves it,
        so the destination is a tenant-configured name the workspace
        already knows -- never a tenant-supplied URL or channel ID.

        ``credential`` must be the tenant's ``ACT``-scoped Slack token.
        Resolution happens in ExternalActionService; this adapter simply
        uses what it is given and never reads the credential store.
        """
        validate_slack_target(action.target)
        if len(action.body) > SLACK_MAX_MESSAGE_CHARS:
            raise ProviderValidationError(
                f"Slack message exceeds {SLACK_MAX_MESSAGE_CHARS} characters"
            )
        channel_id = await self._resolve_channel_id(credential, action.target)
        response = await self._request(
            "POST",
            SLACK_CHAT_POST_MESSAGE_URL,
            headers={
                "Authorization": f"Bearer {credential.token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json={"channel": channel_id, "text": action.body},
        )
        payload = parse_provider_json(response)
        _assert_slack_ok(payload)
        ts = payload.get("ts")
        if not isinstance(ts, str) or not ts:
            raise ProviderResponseError("Slack post response is missing the message timestamp")
        return ProviderActionResult(
            provider=self.provider,
            reference=ts,
            url=None,
        )

    async def _resolve_channel_id(self, credential: ProviderCredential, target: str) -> str:
        headers = {"Authorization": f"Bearer {credential.token}"}
        params: Dict[str, Any] = {"limit": _CHANNEL_PAGE_SIZE}
        for _ in range(_MAX_CHANNEL_PAGES):
            response = await self._request(
                "GET", SLACK_CONVERSATIONS_LIST_URL, headers=headers, params=params
            )
            payload = parse_provider_json(response)
            _assert_slack_ok(payload)
            channels = payload.get("channels", [])
            if not isinstance(channels, list):
                raise ProviderResponseError("Slack channels response must be a list")
            for channel in channels:
                if isinstance(channel, dict) and channel.get("name") == target:
                    channel_id = channel.get("id")
                    if isinstance(channel_id, str) and channel_id:
                        return channel_id
            metadata = payload.get("response_metadata")
            cursor = metadata.get("next_cursor") if isinstance(metadata, dict) else None
            if not cursor:
                break
            params = {**params, "cursor": cursor}
        raise ProviderValidationError(f"Slack channel '{target}' was not found")

    async def _request(self, method: str, url: str, **kwargs):
        assert_approved_provider_url(self.provider, url)
        owns_client = self._client is None
        client = (
            self._client
            if self._client is not None
            else httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT, follow_redirects=False)
        )
        try:
            try:
                response = await client.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                raise ProviderTransportError("Slack request failed") from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code == 429:
            raise ProviderRateLimitError("Slack rate limit exceeded", retry_after_seconds(response))
        if response.status_code in (401, 403):
            raise ProviderAuthError("Slack authentication failed")
        if response.status_code >= 500:
            raise ProviderTransportError("Slack service unavailable")
        if response.status_code != 200:
            raise ProviderTransportError(f"Slack returned status {response.status_code}")
        return response


def _before(ts: str) -> str:
    try:
        return f"{max(0.0, float(ts) - _OVERLAP_SECONDS):.6f}"
    except ValueError as exc:
        raise ProviderResponseError("Slack message has an invalid timestamp") from exc


def _assert_slack_ok(payload: Any) -> None:
    """Validate Slack's ``ok`` envelope; map common error strings."""
    if not isinstance(payload, dict):
        raise ProviderResponseError("Slack response must be an object")
    if payload.get("ok") is True:
        return
    error = payload.get("error")
    if error in _AUTH_ERRORS:
        raise ProviderAuthError("Slack authentication failed")
    if error == "ratelimited":
        raise ProviderRateLimitError("Slack rate limit exceeded")
    if error == "invalid_cursor":
        raise ProviderCursorExpired("Slack no longer knows this page")
    if error in _TARGET_ERRORS:
        raise ProviderValidationError("Slack does not show this channel to ARC")
    raise ProviderResponseError(f"Slack returned an error response: {error}")


def _parse_slack_message(message: Dict[str, Any], channel: str) -> ProviderRecord:
    """Validate one Slack message into a typed record.

    Source metadata contract (Issue #326): preserves the author
    (``user`` handle), creation timestamp (``ts``), thread parent
    (``thread_ts`` when it names a different message — i.e. this message
    is a reply), and container identity (the validated channel name) that
    the history response already carries. Deliberately dropped (no
    consumer yet): thread-reply bodies (replies are not fetched in this
    scope), reactions, attachments/files, edited timestamps, permalinks.
    Required-field failures still fail closed; absent optional metadata
    degrades to ``None``, never to an invented value.
    """
    text = message.get("text")
    ts = message.get("ts")
    if not isinstance(text, str) or not text or not isinstance(ts, str) or not ts:
        raise ProviderResponseError("Slack message is missing required fields")
    user = message.get("user")
    thread_ts = message.get("thread_ts")
    try:
        return ProviderRecord(
            source_id=f"slack-{channel}-{ts}",
            title=f"Slack message in #{channel}",
            content=f"Slack message in #{channel}:\n\n{text}".strip(),
            author=user if isinstance(user, str) and user else None,
            external_created_at=ts,
            parent_source_id=(
                f"slack-{channel}-{thread_ts}"
                if isinstance(thread_ts, str) and thread_ts and thread_ts != ts
                else None
            ),
            container_id=channel,
        )
    except ValueError as exc:
        # Optional source metadata is untrusted provider data: an
        # oversized author/timestamp must fail closed as a provider
        # response error (caught by the sync boundary for audit), never
        # escape as a raw ValueError past ProviderError handling into
        # an uncontrolled 500.
        raise ProviderResponseError(f"Slack message has invalid source metadata: {exc}") from exc
