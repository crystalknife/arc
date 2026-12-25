"""One HTTP request for the HubSpot and Salesforce adapters.

Fixed hosts, no redirects, a timeout, a size bound, and the failures every caller treats alike.
"""

from typing import Any, Optional

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderOutcomeUnknown,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTransportError,
    parse_provider_json,
)
from arc.services.connector_providers.targets import assert_approved_provider_url

_TIMEOUT = httpx.Timeout(20.0)
_MAX_RESPONSE_BYTES = 10_000_000


async def send(
    client: Optional[httpx.AsyncClient],
    provider: ConnectorProvider,
    method: str,
    url: str,
    token: str,
    *,
    creating: bool = False,
    **kwargs: Any,
) -> httpx.Response:
    """Send one request. Other 4xx replies are returned for the caller to read.

    ``creating``: a request whose lost answer leaves open whether something was made.
    """
    assert_approved_provider_url(provider, url)
    name = provider.value
    lost = ProviderOutcomeUnknown if creating else ProviderTransportError
    owned = client or httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
    try:
        response = await owned.request(
            method,
            url,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
            **kwargs,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise ProviderTransportError(f"{name} could not be reached") from exc
    except httpx.HTTPError as exc:
        raise lost(f"{name} did not answer") from exc
    finally:
        if client is None:
            await owned.aclose()
    if response.status_code == 401:
        raise ProviderAuthError(f"{name} authentication failed")
    if response.status_code == 429:
        raise ProviderRateLimitError(f"{name} rate limit exceeded", retry_after(response))
    if response.status_code >= 500:
        raise lost(f"{name} is unavailable")
    if 300 <= response.status_code < 400:
        raise ProviderTransportError(f"{name} answered with a redirect")
    if len(response.content) > _MAX_RESPONSE_BYTES:
        raise lost(f"{name} sent too large a reply")
    return response


def retry_after(response: httpx.Response) -> Optional[float]:
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return None
    return seconds if 0 <= seconds <= 86_400 else None


def json_object(response: httpx.Response) -> dict:
    payload = parse_provider_json(response)
    if not isinstance(payload, dict):
        raise ProviderResponseError("Provider reply must be an object")
    return payload
