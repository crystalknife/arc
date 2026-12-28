"""What the Drive and Gmail adapters share: one bounded GET and Google's way of saying no."""

import json
import re
from dataclasses import dataclass
from typing import Any, FrozenSet, Optional

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTransportError,
    ProviderValidationError,
    retry_after_seconds,
)
from arc.services.connector_providers.targets import assert_approved_provider_url

_TIMEOUT = httpx.Timeout(20.0)
_MAX_JSON_BYTES = 20 * 1024 * 1024
_MAX_ERROR_BYTES = 100_000

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,200}")

# Google says "slow down" with 429, and also with 403 and one of these reasons.
_RATE_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "dailyLimitExceeded",
        "sharingRateLimitExceeded",
        "RATE_LIMIT_EXCEEDED",
    }
)


@dataclass(frozen=True)
class GoogleReply:
    status: int
    #: None: larger than the caller was willing to read.
    body: Optional[bytes]
    #: Error reasons, and the names of the request fields Google objects to.
    reasons: FrozenSet[str] = frozenset()
    locations: FrozenSet[str] = frozenset()


async def google_get(
    provider: ConnectorProvider,
    client: Optional[httpx.AsyncClient],
    credential: ProviderCredential,
    url: str,
    params: Any = None,
    max_bytes: int = _MAX_JSON_BYTES,
) -> GoogleReply:
    """GET that raises for what concerns the whole read, and returns what concerns one address."""
    assert_approved_provider_url(provider, url)
    own = client is None
    http = client or httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
    try:
        headers = {"Authorization": f"Bearer {credential.token}"}
        async with http.stream("GET", url, params=params, headers=headers) as response:
            status = response.status_code
            limit = max_bytes if status == 200 else _MAX_ERROR_BYTES
            body: Optional[bytearray] = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    body = None
                    break
    except httpx.HTTPError as exc:
        raise ProviderTransportError("Google request failed") from exc
    finally:
        if own:
            await http.aclose()

    if status == 200:
        return GoogleReply(status, None if body is None else bytes(body))
    reasons, locations = _error_fields(body)
    if status == 429 or (status == 403 and reasons & _RATE_REASONS):
        raise ProviderRateLimitError("Google rate limit exceeded", retry_after_seconds(response))
    if status == 401:
        raise ProviderAuthError("Google authentication failed")
    if status >= 500:
        raise ProviderTransportError("Google service unavailable")
    return GoogleReply(status, b"", reasons, locations)


def _error_fields(body: Optional[bytearray]) -> tuple:
    try:
        error = json.loads(bytes(body or b""))["error"]
        entries = [*error.get("errors", []), *error.get("details", [])]
        return (
            frozenset(str(e["reason"]) for e in entries if "reason" in e),
            frozenset(str(e["location"]) for e in entries if "location" in e),
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return frozenset(), frozenset()


def check_reply(reply: GoogleReply) -> bytes:
    """The body of a good reply, else the matching provider error."""
    if reply.status == 403:
        raise ProviderAuthError("Google does not allow this access")
    if reply.status == 404:
        raise ProviderValidationError("Google does not show this source to ARC")
    if reply.status != 200:
        raise ProviderResponseError(f"Google returned status {reply.status}")
    if reply.body is None:
        raise ProviderResponseError("Google sent a reply that is too large")
    return reply.body


def json_object(reply: GoogleReply) -> dict:
    try:
        value = json.loads(check_reply(reply))
    except ValueError as exc:
        raise ProviderResponseError("Google returned a non-JSON response") from exc
    if not isinstance(value, dict):
        raise ProviderResponseError("Google response must be an object")
    return value


def objects(payload: dict, key: str) -> list:
    """A list of objects. Google leaves the field out when there are none."""
    value = payload.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ProviderResponseError(f"Google {key} must be a list of objects")
    return value


def google_id(value: Any) -> str:
    """An id from Google, safe to put into an address or a search."""
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ProviderResponseError("Google sent an invalid id")
    return value


def optional_text(value: Any, max_chars: int) -> Optional[str]:
    return value[:max_chars] if isinstance(value, str) and value else None
