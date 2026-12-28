"""GitHub connector adapter (ADR-002).

Live mode calls the code-defined GitHub REST endpoint. The target is
``owner/repo`` and is validated before any request is made; tenant input
never selects a network destination. Responses are validated into typed
records; unexpected shapes fail closed.
"""

import json
import re
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderFetchResult,
    ProviderRateLimitError,
    ProviderRecord,
    ProviderResponseError,
    ProviderTransportError,
    ProviderValidationError,
    decode_cursor,
    earlier,
    parse_provider_json,
    retry_after_seconds,
)
from arc.services.connector_providers.targets import assert_approved_provider_url

GITHUB_ISSUES_URL = "https://api.github.com/repos/{target}/issues"

_GITHUB_TARGET_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_DEFAULT_TIMEOUT = httpx.Timeout(10.0)

_OVERLAP = timedelta(minutes=5)


def validate_github_target(target: str) -> str:
    """Validate a GitHub connector target (``owner/repo``)."""
    if not target or not _GITHUB_TARGET_RE.match(target):
        raise ProviderValidationError("GitHub connector target must be 'owner/repo'")
    return target


def github_issue_source_id(repository: str, number: object) -> str:
    """Issue numbers repeat across repositories, and repository names ignore case."""
    return f"github-issue-{repository.lower()}#{number}"


class GitHubProviderAdapter:
    """httpx-based GitHub adapter; endpoints are code-defined constants."""

    provider = ConnectorProvider.GITHUB

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        """Read issues in the order they changed, each page starting where the last one ended.

        shortcut: GitHub does not list deleted or transferred issues, so they stay in ARC until
        everything is read again. Use its webhooks if that is not enough.
        """
        validate_github_target(target)
        position = decode_cursor(cursor, "since")
        since, page = position.get("since"), position.get("page", 1)
        limit = max(1, min(int(limit), 100))
        url = GITHUB_ISSUES_URL.format(target=target)
        headers = {
            "Authorization": f"Bearer {credential.token}",
            "Accept": "application/vnd.github+json",
        }
        params: Dict[str, Any] = {
            "state": "all",
            "sort": "updated",
            "direction": "asc",
            "per_page": limit,
            "page": page,
        }
        if since:
            params["since"] = since
        response = await self._request("GET", url, headers=headers, params=params)
        records = _parse_github_issues(parse_provider_json(response), target)
        if not records:
            after = {"since": since} if since else None
        elif records[-1].external_updated_at is None:
            after = None
        elif len(records) < limit:
            after = {"since": earlier(records[-1].external_updated_at, _OVERLAP)}
        else:
            # Not by page number: an issue that changes meanwhile would shift the pages.
            last = records[-1].external_updated_at
            after = {"since": last, "page": page + 1 if last == since else 1}
        return ProviderFetchResult(
            provider=self.provider,
            records=records,
            cursor=json.dumps(after) if after else None,
            has_more=after is not None and len(records) >= limit,
        )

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
                raise ProviderTransportError("GitHub request failed") from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code == 429 or (
            response.status_code == 403
            and (
                "retry-after" in response.headers
                or response.headers.get("x-ratelimit-remaining") == "0"
            )
        ):
            raise ProviderRateLimitError("GitHub rate limit exceeded", _wait_seconds(response))
        if response.status_code in (401, 403):
            raise ProviderAuthError("GitHub authentication failed")
        if response.status_code in (301, 404, 410):
            # Renamed, unknown or without issues. GitHub also hides what the token may not see.
            raise ProviderValidationError("GitHub does not show this repository")
        if response.status_code >= 500:
            raise ProviderTransportError("GitHub service unavailable")
        if response.status_code != 200:
            raise ProviderTransportError(f"GitHub returned status {response.status_code}")
        return response


def _wait_seconds(response: httpx.Response) -> Optional[float]:
    wait = retry_after_seconds(response)
    reset = response.headers.get("x-ratelimit-reset", "")
    if wait is None and reset.isdigit():
        wait = max(0.0, int(reset) - time.time())
    return wait


def _parse_github_issues(payload: Any, container: str) -> List[ProviderRecord]:
    """Validate a GitHub issues response into typed records.

    Source metadata contract (Issue #326): preserves the author
    (``user.login``), provider timestamps (``created_at``/``updated_at``),
    and container identity (the validated ``owner/repo`` target) that the
    response already carries. Deliberately dropped (no consumer yet):
    labels, assignees, state, comment counts, reactions, timeline events.
    Pull-request payloads and comments are a later scope, not this parser.
    Required-field failures still fail closed; absent optional metadata
    degrades to ``None``, never to an invented value.
    """
    if not isinstance(payload, list):
        raise ProviderResponseError("GitHub issues response must be a list")
    records: List[ProviderRecord] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ProviderResponseError("GitHub issue must be an object")
        number = item.get("number")
        title = item.get("title")
        body = item.get("body")
        html_url = item.get("html_url")
        if number is None or not isinstance(title, str) or not title:
            raise ProviderResponseError("GitHub issue is missing required fields")
        body_text = body.strip() if isinstance(body, str) else ""
        content = f"Issue #{number}: {title}\n\n{body_text}".strip()
        try:
            records.append(
                ProviderRecord(
                    source_id=github_issue_source_id(container, number),
                    legacy_source_id=f"github-issue-{number}",
                    title=title,
                    content=content,
                    url=str(html_url) if html_url else None,
                    author=_optional_str(_author_login(item.get("user"))),
                    external_created_at=_optional_str(item.get("created_at")),
                    external_updated_at=_optional_str(item.get("updated_at")),
                    container_id=container,
                )
            )
        except ValueError as exc:
            # Optional source metadata is untrusted provider data: an
            # oversized author/timestamp must fail closed as a provider
            # response error (caught by the sync boundary for audit),
            # never escape as a raw ValueError past ProviderError
            # handling into an uncontrolled 500.
            raise ProviderResponseError(f"GitHub issue has invalid source metadata: {exc}") from exc
    return records


def _author_login(user: Any) -> Optional[str]:
    """Extract the author login from a GitHub ``user`` object, if present."""
    if isinstance(user, dict):
        login = user.get("login")
        if isinstance(login, str) and login:
            return login
    return None


def _optional_str(value: Any) -> Optional[str]:
    """Pass through a present non-empty string, else ``None`` (absent)."""
    if isinstance(value, str) and value:
        return value
    return None
