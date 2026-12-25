"""Salesforce connector: REST API v68.0 (Winter '27).

SOQL is built from constants in this file. The only other text that enters a query is a record id or
a time that Salesforce itself sent, both checked against a pattern first.

Reading walks one object by (SystemModstamp, Id), oldest first, asking for what comes after the last
record seen, so there is no offset and no server-side cursor to lose. Then, on later rounds: cases
with new comments, and removals.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAction,
    ProviderActionResult,
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderFetchResult,
    ProviderOutcomeUnknown,
    ProviderRateLimitError,
    ProviderRecord,
    ProviderResponseError,
    ProviderValidationError,
    decode_cursor,
    earlier,
    parse_provider_json,
    retry_after_seconds,
)
from arc.services.connector_providers.crm_http import json_object, send
from arc.services.connector_providers.targets import assert_approved_provider_url

SALESFORCE_API = "/services/data/v68.0"

#: A record gets its time when written but is visible only when committed: overlap the rounds.
_OVERLAP = timedelta(minutes=5)
#: getDeleted reaches 15 days back; past that, only a full read finds what was removed.
_DELETION_WINDOW = timedelta(days=15)
_MAX_PAGE = 200
_MAX_COMMENTS = 100
_MAX_CONTENT_CHARS = 20_000
_ID = re.compile(r"[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?")
_LANGUAGE = re.compile(r"[a-z]{2,3}(?:_[A-Z]{2})?")

_KNOWLEDGE = "Knowledge"
_KNOWLEDGE_OBJECT = "KnowledgeArticleVersion"
#: target -> (fields wanted in reading order, field that names the record)
_TARGETS: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "Case": (
        (
            "CaseNumber",
            "Subject",
            "Status",
            "Priority",
            "Type",
            "Reason",
            "Origin",
            "AccountId",
            "ClosedDate",
            "Description",
        ),
        "Subject",
    ),
    "Account": (
        (
            "Name",
            "Type",
            "Industry",
            "Website",
            "Phone",
            "BillingCity",
            "BillingCountry",
            "NumberOfEmployees",
            "AnnualRevenue",
            "Description",
        ),
        "Name",
    ),
    "Opportunity": (
        (
            "Name",
            "StageName",
            "Type",
            "Amount",
            "Probability",
            "CloseDate",
            "AccountId",
            "Description",
        ),
        "Name",
    ),
    _KNOWLEDGE: (
        ("ArticleNumber", "Title", "UrlName", "Summary", "Language", "KnowledgeArticleId"),
        "Title",
    ),
}
_LABELS = {
    "CaseNumber": "Case number",
    "ClosedDate": "Closed",
    "BillingCity": "City",
    "BillingCountry": "Country",
    "NumberOfEmployees": "Employees",
    "AnnualRevenue": "Annual revenue",
    "StageName": "Stage",
    "CloseDate": "Close date",
    "ArticleNumber": "Article number",
    "UrlName": "URL name",
}
_COMMENTS = (
    "(SELECT CommentBody, IsPublished, CreatedDate FROM CaseComments "
    f"ORDER BY CreatedDate, Id LIMIT {_MAX_COMMENTS})"
)


def validate_salesforce_target(target: str) -> str:
    if target not in _TARGETS:
        raise ProviderValidationError(
            "Salesforce connector target must be Case, Account, Opportunity or Knowledge"
        )
    return target


class SalesforceProviderAdapter:
    provider = ConnectorProvider.SALESFORCE

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_salesforce_target(target)
        instance = _instance(credential)
        limit = max(1, min(int(limit), _MAX_PAGE))
        state = decode_cursor(cursor)
        if "start" not in state:  # a new round: remember when it started, before reading
            state = {"since": state.get("since", ""), "start": _stamp(datetime.now(UTC))}
            if state["since"] and _age(state) > _DELETION_WINDOW:
                raise ProviderCursorExpired("Salesforce no longer lists removals that old")
        phase = state.get("phase", "records")
        if phase == "comments":
            return await self._commented(credential, instance, state, limit)
        if phase == "removed":
            if target == _KNOWLEDGE:
                return await self._archived(credential, state, limit)
            return await self._deleted(credential, target, state)
        return await self._changed(credential, instance, target, state, limit)

    async def _changed(self, credential, instance, target, state, limit) -> ProviderFetchResult:
        where = ["PublishStatus = 'Online'"] if target == _KNOWLEDGE else []
        rows, more = await self._page(
            credential, target, await self._fields(credential, target), where, state, limit
        )
        records = self._records(instance, target, rows)
        if more:
            following = {**state, **_position(rows)}
        elif state["since"]:
            following = _next_phase(state, "comments" if target == "Case" else "removed")
        else:  # a first read has nothing to remove
            following = _finished(state)
        return self._result(following, records=records)

    async def _commented(self, credential, instance, state, limit) -> ProviderFetchResult:
        """A new comment does not reliably change its case, so look for the comments too."""
        try:
            rows, more = await self._select(
                credential, "SELECT Id, ParentId, SystemModstamp FROM CaseComment", [], state, limit
            )
        except _UnknownField:
            rows, more = [], False  # this user may not read comments
        records = []
        if rows:
            parents = sorted({_record_id(row.get("ParentId")) for row in rows})
            fields = await self._fields(credential, "Case")
            found, _ = await self._run_with_comments(
                credential, "Case", fields, f"WHERE Id IN ({_quoted(parents)})"
            )
            records = self._records(instance, "Case", found)
        following = {**state, **_position(rows)} if more else _next_phase(state, "removed")
        return self._result(following, records=records)

    async def _deleted(self, credential, target, state) -> ProviderFetchResult:
        end = datetime.fromisoformat(state["start"])
        # The two times must be more than a minute apart, seconds being ignored.
        start = min(datetime.fromisoformat(state["since"]), end - timedelta(minutes=2))
        response = await self._send(
            credential,
            "GET",
            f"{SALESFORCE_API}/sobjects/{target}/deleted/",
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        if _error_code(response) in ("INVALID_REPLICATION_DATE", "EXCEEDED_ID_LIMIT"):
            raise ProviderCursorExpired("Salesforce cannot list the removals of this period")
        _expect_success(response)
        payload = json_object(response)
        rows = payload.get("deletedRecords")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ProviderResponseError("Salesforce sent an invalid list of removals")
        earliest = payload.get("earliestDateAvailable")
        if earliest and _time(earliest) > start:
            raise ProviderCursorExpired("Salesforce has purged removals of this period")
        covered = payload.get("latestDateCovered")
        following = _finished(state, _time(covered) if covered else None)
        return self._result(
            following, deleted=tuple(f"{target}-{_record_id(row.get('id'))}" for row in rows)
        )

    async def _archived(self, credential, state, limit) -> ProviderFetchResult:
        """An article is withdrawn by archiving it; a new version archives the old one too."""
        rows, more = await self._select(
            credential,
            "SELECT Id, KnowledgeArticleId, Language, SystemModstamp FROM KnowledgeArticleVersion",
            ["PublishStatus = 'Archived'"],
            state,
            limit,
        )
        deleted: Tuple[str, ...] = ()
        if rows:
            gone = {_article(row) for row in rows}
            ids = sorted({article.rsplit("-", 1)[0] for article in gone})
            online = await self._query(
                credential,
                "SELECT Id, KnowledgeArticleId, Language FROM KnowledgeArticleVersion "
                f"WHERE PublishStatus = 'Online' AND KnowledgeArticleId IN ({_quoted(ids)})",
            )
            if online.get("done") is not True:
                raise ProviderResponseError("Salesforce sent only part of the published versions")
            gone -= {_article(row) for row in online["records"]}
            deleted = tuple(sorted(f"{_KNOWLEDGE}-{article}" for article in gone))
        following = {**state, **_position(rows)} if more else _finished(state)
        return self._result(following, deleted=deleted)

    def _result(self, following: Dict[str, str], **page: Any) -> ProviderFetchResult:
        return ProviderFetchResult(
            provider=self.provider,
            cursor=json.dumps(following),
            has_more="start" in following,
            **page,
        )

    async def _fields(self, credential: ProviderCredential, target: str) -> List[str]:
        """The wanted fields this user may see. Asking for another one fails the whole query."""
        sobject = _KNOWLEDGE_OBJECT if target == _KNOWLEDGE else target
        response = await self._send(
            credential, "GET", f"{SALESFORCE_API}/sobjects/{sobject}/describe"
        )
        if response.status_code == 404:
            raise ProviderValidationError(f"This Salesforce account does not offer {target}")
        _expect_success(response)
        described = json_object(response).get("fields")
        if not isinstance(described, list):
            raise ProviderResponseError("Salesforce sent an invalid description")
        visible = {field.get("name") for field in described if isinstance(field, dict)}
        fields = [name for name in _TARGETS[target][0] if name in visible]
        if "AccountId" in fields:
            fields[fields.index("AccountId")] = "Account.Name"
        return [
            "Id",
            "SystemModstamp",
            *fields,
            *(["CreatedDate"] if "CreatedDate" in visible else []),
        ]

    async def _page(self, credential, target, fields, where, state, limit):
        sobject = _KNOWLEDGE_OBJECT if target == _KNOWLEDGE else target
        clauses, tail = _keyset(where, state, limit)
        return await self._run_with_comments(
            credential, sobject, fields, f"{clauses} {tail}".strip(), limit
        )

    async def _run_with_comments(self, credential, sobject, fields, rest, limit=None):
        """One query, with the comments of a case when this user may read them."""
        columns = ", ".join(fields)
        selects = [f"{columns}, {_COMMENTS}", columns] if sobject == "Case" else [columns]
        for select in selects:
            try:
                payload = await self._query(credential, f"SELECT {select} FROM {sobject} {rest}")
            except _UnknownField:
                if select == selects[-1]:
                    raise ProviderResponseError("Salesforce refused the query") from None
                continue
            rows = payload["records"]
            more = payload.get("done") is not True or (limit is not None and len(rows) >= limit)
            if more and not rows:
                raise ProviderResponseError("Salesforce announced a page after an empty one")
            return rows, more

    async def _select(self, credential, select, where, state, limit):
        clauses, tail = _keyset(where, state, limit)
        payload = await self._query(credential, f"{select} {clauses} {tail}")
        rows = payload["records"]
        more = payload.get("done") is not True or len(rows) >= limit
        if more and not rows:
            raise ProviderResponseError("Salesforce announced a page after an empty one")
        return rows, more

    async def _query(self, credential: ProviderCredential, soql: str) -> Dict[str, Any]:
        response = await self._send(
            credential, "GET", f"{SALESFORCE_API}/query", params={"q": soql}
        )
        if _error_code(response) in ("INVALID_TYPE", "INVALID_FIELD"):
            raise _UnknownField("Salesforce does not know a queried object or field")
        _expect_success(response)
        payload = json_object(response)
        rows = payload.get("records")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ProviderResponseError("Salesforce reply has no records list")
        return payload

    def _records(self, instance, target, rows) -> List[ProviderRecord]:
        names, title_field = _TARGETS[target]
        records = []
        for row in rows:
            record_id = _record_id(row.get("Id"))
            lines = []
            for name in names:
                if name == "KnowledgeArticleId":
                    continue
                if name == "AccountId":
                    value = (row.get("Account") or {}).get("Name")
                    name = "Account"
                else:
                    value = row.get(name)
                if value is not None and str(value).strip():
                    lines.append(f"{_LABELS.get(name, name)}: {value}")
            lines += _comment_lines(row.get("CaseComments"))
            if not lines:
                continue
            sobject, source = target, f"{target}-{record_id}"
            if target == _KNOWLEDGE:
                sobject, source = "Knowledge__kav", f"{_KNOWLEDGE}-{_article(row)}"
            title = str(row.get(title_field) or "").strip() or f"{target} {record_id}"
            try:
                records.append(
                    ProviderRecord(
                        source_id=source,
                        title=title[:200],
                        content=f"{target}\n" + "\n".join(lines)[:_MAX_CONTENT_CHARS],
                        url=f"{instance}/lightning/r/{sobject}/{record_id}/view",
                        external_created_at=row.get("CreatedDate") or None,
                        external_updated_at=row.get("SystemModstamp") or None,
                        container_id=target,
                    )
                )
            except ValueError as exc:
                raise ProviderResponseError("Salesforce record has invalid metadata") from exc
        return records

    async def act(
        self, credential: ProviderCredential, action: ProviderAction
    ) -> ProviderActionResult:
        """Create one Case."""
        if action.target != "Case":
            raise ProviderValidationError("Salesforce can only create a case in the Case target")
        if not action.title:
            raise ProviderValidationError("A case needs a subject")
        instance = _instance(credential)
        response = await self._send(
            credential,
            "POST",
            f"{SALESFORCE_API}/sobjects/Case",
            creating=True,
            json={"Subject": action.title, "Description": action.body},
        )
        _expect_success(response)
        try:
            case_id = _record_id(json_object(response).get("id"))
        except ProviderResponseError as exc:
            raise ProviderOutcomeUnknown(
                "Salesforce's answer to the new case was unreadable"
            ) from exc
        return ProviderActionResult(
            provider=self.provider,
            reference=case_id,
            url=f"{instance}/lightning/r/Case/{case_id}/view",
        )

    async def _send(self, credential, method, path, **kwargs) -> httpx.Response:
        response = await send(
            self._client,
            self.provider,
            method,
            _instance(credential) + path,
            credential.token,
            **kwargs,
        )
        if response.status_code == 403:
            if _error_code(response) == "REQUEST_LIMIT_EXCEEDED":
                raise ProviderRateLimitError(
                    "Salesforce request limit exceeded", retry_after_seconds(response)
                )
            raise ProviderAuthError("Salesforce refused: the user or app lacks access")
        return response


class _UnknownField(ProviderResponseError):
    """The query names something this account or user does not have."""


def _instance(credential: ProviderCredential) -> str:
    url = (credential.instance_url or "").rstrip("/")
    assert_approved_provider_url(ConnectorProvider.SALESFORCE, url)
    if "/" in url.removeprefix("https://"):
        raise ProviderValidationError("Salesforce instance address must be a host only")
    return url


def _error_code(response: httpx.Response) -> Optional[str]:
    """Salesforce describes a refusal as [{"message": ..., "errorCode": ...}]."""
    if response.status_code < 400:
        return None
    try:
        return str(parse_provider_json(response)[0]["errorCode"])
    except (ProviderResponseError, KeyError, IndexError, TypeError):
        return None


def _expect_success(response: httpx.Response) -> None:
    if response.status_code not in (200, 201):
        raise ProviderResponseError(f"Salesforce returned status {response.status_code}")


def _record_id(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ProviderResponseError("Salesforce sent an invalid record id")
    return value


def _article(row: Dict[str, Any]) -> str:
    """Stable across versions; each language is its own text."""
    language = row.get("Language")
    if not isinstance(language, str) or not _LANGUAGE.fullmatch(language):
        raise ProviderResponseError("Salesforce article has no language")
    return f"{_record_id(row.get('KnowledgeArticleId'))}-{language}"


def _quoted(ids: List[str]) -> str:
    return ", ".join(f"'{_record_id(value)}'" for value in ids)


def _time(value: Any) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ProviderResponseError("Salesforce sent an invalid time") from exc
    if moment.tzinfo is None:
        raise ProviderResponseError("Salesforce sent a time without a zone")
    return moment.astimezone(UTC)


def _stamp(moment: datetime) -> str:
    """The form a SOQL date literal takes."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age(state: Dict[str, str]) -> timedelta:
    try:
        return datetime.fromisoformat(state["start"]) - datetime.fromisoformat(state["since"])
    except (ValueError, TypeError) as exc:
        raise ProviderCursorExpired("Salesforce cursor is not readable") from exc


def _keyset(where: List[str], state: Dict[str, str], limit: int) -> Tuple[str, str]:
    """WHERE and ORDER BY for "what comes after the last record seen"."""
    where = list(where)
    if "at" in state:
        # Both values came from Salesforce and are rebuilt or checked here.
        at, last = _stamp(_time(state["at"])), _record_id(state.get("id"))
        where.append(f"(SystemModstamp > {at} OR (SystemModstamp = {at} AND Id > '{last}'))")
    elif state["since"]:
        where.append(f"SystemModstamp >= {_stamp(_time(state['since']))}")
    clause = "WHERE " + " AND ".join(where) if where else ""
    return clause, f"ORDER BY SystemModstamp, Id LIMIT {limit}"


def _position(rows: List[Dict[str, Any]]) -> Dict[str, str]:
    last = rows[-1]
    return {"at": _stamp(_time(last.get("SystemModstamp"))), "id": _record_id(last.get("Id"))}


def _next_phase(state: Dict[str, str], phase: str) -> Dict[str, str]:
    return {"since": state["since"], "start": state["start"], "phase": phase}


def _finished(state: Dict[str, str], covered: Optional[datetime] = None) -> Dict[str, str]:
    """The cursor of the next round, never past what the list of removals reached."""
    since = earlier(state["start"], _OVERLAP)
    if covered and covered < datetime.fromisoformat(since):
        since = _stamp(covered)
    return {"since": since}


def _comment_lines(comments: Any) -> List[str]:
    """shortcut: the first 100 comments of a case. Page the rest if cases grow longer."""
    if not comments:
        return []
    rows = comments.get("records") if isinstance(comments, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ProviderResponseError("Salesforce sent invalid case comments")
    return [
        f"{'Public' if row.get('IsPublished') else 'Internal'} comment "
        f"({str(row.get('CreatedDate') or '')[:10]}): {row['CommentBody']}"
        for row in rows
        if row.get("CommentBody")
    ]
