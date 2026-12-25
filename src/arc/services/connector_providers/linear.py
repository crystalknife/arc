"""Linear connector adapter (ADR-002).

Live mode calls the code-defined Linear GraphQL endpoint with a fixed
query. The target is a team key and is validated before any request is
made. Responses are validated into typed records; GraphQL error blocks
fail closed.
"""

import json
import re
from datetime import timedelta
from typing import Any, Optional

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

LINEAR_GRAPHQL_URL = "https://api.linear.app/graphql"

_LINEAR_TEAM_RE = re.compile(r"^[A-Za-z0-9-]{1,16}$")

_DEFAULT_TIMEOUT = httpx.Timeout(10.0)

_BEGINNING = "1970-01-01T00:00:00Z"
_OVERLAP = timedelta(minutes=5)

_TEAM_ISSUES_QUERY = """
query TeamIssues(
  $teamKey: String!, $first: Int!, $after: String, $since: DateTimeOrDuration!
) {
  issues(
    first: $first
    after: $after
    orderBy: updatedAt
    includeArchived: true
    filter: { team: { key: { eqIgnoreCase: $teamKey } }, updatedAt: { gte: $since } }
  ) {
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      id
      trashed
      updatedAt
      identifier
      title
      description
      url
    }
  }
}
"""


def validate_linear_target(target: str) -> str:
    """Validate a Linear connector target (team key)."""
    if not target or not _LINEAR_TEAM_RE.match(target):
        raise ProviderValidationError(
            "Linear connector target must be a team key (letters, digits, dashes)"
        )
    return target


class LinearProviderAdapter:
    """httpx-based Linear adapter; the endpoint and query are code-defined."""

    provider = ConnectorProvider.LINEAR

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        """Read issues from the last changed one back to where the last read started.

        shortcut: an issue that moves to a team ARC does not read keeps its last text until
        everything is read again. Use Linear's webhooks if that matters.
        """
        validate_linear_target(target)
        position = decode_cursor(cursor, "since")
        since = position.get("since", _BEGINNING)
        headers = {
            "Authorization": credential.token,
            "Content-Type": "application/json",
        }
        body = {
            "query": _TEAM_ISSUES_QUERY,
            "variables": {
                "teamKey": target,
                "first": max(1, min(int(limit), 100)),
                "after": position.get("after"),
                "since": since,
            },
        }
        response = await self._request("POST", LINEAR_GRAPHQL_URL, headers=headers, json=body)
        issues = _linear_issues(parse_provider_json(response))
        nodes = issues["nodes"]
        # The last change is on the first page; what changes meanwhile is read next time.
        newest = position.get("newest") or (nodes[0].get("updatedAt") if nodes else None)
        page_info = issues.get("pageInfo") or {}
        after = {"since": since}
        if page_info.get("hasNextPage"):
            after |= {"after": page_info.get("endCursor"), "newest": newest}
        elif newest:
            after["since"] = earlier(newest, _OVERLAP)
        return ProviderFetchResult(
            provider=self.provider,
            records=[_parse_linear_issue(node) for node in nodes if not node.get("trashed")],
            cursor=json.dumps(after),
            has_more=bool(page_info.get("hasNextPage")),
            deleted=tuple(_source_id(node) for node in nodes if node.get("trashed")),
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
                raise ProviderTransportError("Linear request failed") from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code == 429 or _is_rate_limited(response):
            raise ProviderRateLimitError(
                "Linear rate limit exceeded", retry_after_seconds(response)
            )
        if response.status_code in (401, 403):
            raise ProviderAuthError("Linear authentication failed")
        if response.status_code >= 500:
            raise ProviderTransportError("Linear service unavailable")
        if response.status_code != 200:
            raise ProviderTransportError(f"Linear returned status {response.status_code}")
        return response


def _is_rate_limited(response: httpx.Response) -> bool:
    """Linear names the limit in the body, and has sent it with status 400."""
    if response.status_code not in (200, 400):
        return False
    try:
        return response.json()["errors"][0]["extensions"]["code"] == "RATELIMITED"
    except (ValueError, KeyError, IndexError, TypeError):
        return False


def _linear_issues(payload: Any) -> dict:
    """Validate the envelope of a Linear GraphQL response."""
    if not isinstance(payload, dict):
        raise ProviderResponseError("Linear response must be an object")
    if payload.get("errors"):
        raise ProviderResponseError("Linear returned a GraphQL error response")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ProviderResponseError("Linear response is missing data")
    issues = data.get("issues")
    if not isinstance(issues, dict):
        raise ProviderResponseError("Linear issues must be an object")
    nodes = issues.get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
        raise ProviderResponseError("Linear issue nodes must be a list of objects")
    return issues


def _source_id(node: dict) -> str:
    """The id, because the readable key changes with the team or its name."""
    issue_id = node.get("id")
    if not isinstance(issue_id, str) or not issue_id:
        raise ProviderResponseError("Linear issue is missing its id")
    return f"linear-{issue_id}"


def _parse_linear_issue(node: dict) -> ProviderRecord:
    identifier = node.get("identifier")
    title = node.get("title")
    if not isinstance(identifier, str) or not identifier:
        raise ProviderResponseError("Linear issue is missing its identifier")
    if not isinstance(title, str) or not title:
        raise ProviderResponseError("Linear issue is missing its title")
    description = node.get("description") or ""
    url = node.get("url")
    return ProviderRecord(
        source_id=_source_id(node),
        legacy_source_id=f"linear-{identifier}",
        title=title,
        content=f"{identifier}: {title}\n\n{description}".strip(),
        url=str(url) if url else None,
    )
