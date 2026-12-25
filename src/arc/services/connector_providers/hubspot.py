"""HubSpot connector: CRM API, date-based version 2026-09.

Reading walks the search API by last modification time, oldest first. It never pages by offset:
each request starts again at the last time seen, so a record that changes during the read cannot
shift another one past a page, and the 10,000 results limit of one query is never reached. When a
whole page shares one time, that time is read by record id before going on. Archived records are
missing from search, so they come from the list endpoint afterwards.
"""

import html
import json
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAction,
    ProviderActionResult,
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderError,
    ProviderFetchResult,
    ProviderOutcomeUnknown,
    ProviderRateLimitError,
    ProviderRecord,
    ProviderResponseError,
    ProviderValidationError,
)
from arc.services.connector_providers.crm_http import json_object, retry_after, send

HUBSPOT_API = "https://api.hubapi.com"
HUBSPOT_VERSION = "2026-09"

#: Search results lag behind writes, and clocks differ: each round starts this far back.
_OVERLAP_MS = 5 * 60 * 1000
_MAX_PAGE = 100
_MAX_CONTENT_CHARS = 20_000
_UI_HOST = re.compile(r"app[a-z0-9-]*\.hubspot\.com")

#: target -> (label, record type id for links, property -> label)
_TARGETS: Dict[str, tuple] = {
    "tickets": (
        "Ticket",
        "0-5",
        {
            "subject": "Subject",
            "hs_pipeline": "Pipeline",
            "hs_pipeline_stage": "Status",
            "hs_ticket_priority": "Priority",
            "hs_ticket_category": "Category",
            "content": "Description",
        },
    ),
    "deals": (
        "Deal",
        "0-3",
        {
            "dealname": "Name",
            "pipeline": "Pipeline",
            "dealstage": "Stage",
            "amount": "Amount",
            "closedate": "Close date",
            "dealtype": "Type",
            "description": "Description",
        },
    ),
    "companies": (
        "Company",
        "0-2",
        {
            "name": "Name",
            "domain": "Domain",
            "industry": "Industry",
            "lifecyclestage": "Lifecycle stage",
            "city": "City",
            "state": "State",
            "country": "Country",
            "phone": "Phone",
            "numberofemployees": "Employees",
            "annualrevenue": "Annual revenue",
            "description": "Description",
        },
    ),
    "notes": ("Note", None, {"hs_note_body": "Text", "hs_timestamp": "Date"}),
}
_STAGE_FIELDS = {"tickets": ("hs_pipeline", "hs_pipeline_stage"), "deals": ("pipeline", "dealstage")}


def validate_hubspot_target(target: str) -> str:
    if target not in _TARGETS:
        raise ProviderValidationError(
            "HubSpot connector target must be tickets, deals, companies or notes"
        )
    return target


class HubSpotProviderAdapter:
    """Works with an OAuth access token and with a private app token alike."""

    provider = ConnectorProvider.HUBSPOT

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_hubspot_target(target)
        limit = max(1, min(int(limit), _MAX_PAGE))
        state = _read_cursor(cursor)
        if "s" not in state:  # a new round: remember when it started, before reading
            state = {"t": state["t"], "s": int(time.time() * 1000), "f": state["t"]}
        if "a" in state:
            return await self._archived(credential, target, state)

        since = state["t"]
        after_id = state.get("id")
        if after_id is None:
            filters = [_filter("GTE", "hs_lastmodifieddate", since)]
            sort = "hs_lastmodifieddate"
        else:  # inside one shared time
            filters = [
                _filter("EQ", "hs_lastmodifieddate", since),
                _filter("GT", "hs_object_id", after_id),
            ]
            sort = "hs_object_id"
        payload = await self._call(
            credential,
            "POST",
            f"/crm/objects/{HUBSPOT_VERSION}/{target}/search",
            json={
                "filterGroups": [{"filters": filters}],
                "sorts": [{"propertyName": sort, "direction": "ASCENDING"}],
                "properties": [*_TARGETS[target][2], "createdate", "hs_lastmodifieddate"],
                "limit": limit,
            },
        )
        rows = _rows(payload)
        more = bool(payload.get("paging"))
        records = await self._records(credential, target, rows)

        following = dict(state)
        if more:
            if not rows:
                raise ProviderResponseError("HubSpot announced a page after an empty one")
            if after_id is not None:
                following["id"] = rows[-1]["id"]
            else:
                last = _modified_ms(rows[-1])
                if last > since:
                    following["t"] = last
                else:
                    following["id"] = "0"
        elif after_id is not None:
            following["t"] = since + 1
            del following["id"]
            more = True
        elif state["f"]:  # a first read has nothing to remove
            following["a"] = ""
            more = True
        else:
            following = _finished(state)
        return ProviderFetchResult(
            provider=self.provider, records=records, cursor=json.dumps(following), has_more=more
        )

    async def _archived(
        self, credential: ProviderCredential, target: str, state: Dict[str, Any]
    ) -> ProviderFetchResult:
        params = {"archived": "true", "limit": _MAX_PAGE}
        if state["a"]:
            params["after"] = state["a"]
        payload = await self._call(
            credential, "GET", f"/crm/objects/{HUBSPOT_VERSION}/{target}", params=params
        )
        deleted = tuple(
            f"{target}-{row['id']}"
            for row in _rows(payload)
            if _ms(row.get("archivedAt")) >= state["f"]
        )
        paging = payload.get("paging")
        after = None
        if paging:
            try:
                after = str(paging["next"]["after"])
            except (KeyError, TypeError) as exc:
                raise ProviderResponseError("HubSpot sent an invalid page marker") from exc
            if not 0 < len(after) <= 200 or after == state["a"]:
                raise ProviderResponseError("HubSpot sent an invalid page marker")
        following = {**state, "a": after} if after else _finished(state)
        return ProviderFetchResult(
            provider=self.provider,
            cursor=json.dumps(following),
            has_more=bool(after),
            deleted=deleted,
        )

    async def act(
        self, credential: ProviderCredential, action: ProviderAction
    ) -> ProviderActionResult:
        """Create one ticket in the first stage of the first ticket pipeline."""
        if action.target != "tickets":
            raise ProviderValidationError("HubSpot can only create a ticket in the tickets target")
        if not action.title:
            raise ProviderValidationError("A ticket needs a title")
        pipelines = _rows(
            await self._call(credential, "GET", f"/crm/pipelines/{HUBSPOT_VERSION}/tickets")
        )
        try:
            pipeline = min(pipelines, key=lambda p: p.get("displayOrder", 0))
            stage = min(pipeline["stages"], key=lambda s: s.get("displayOrder", 0))
            stage_id = str(stage["id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderResponseError("HubSpot has no usable ticket pipeline") from exc
        response = await send(
            self._client,
            self.provider,
            "POST",
            f"{HUBSPOT_API}/crm/objects/{HUBSPOT_VERSION}/tickets",
            credential.token,
            creating=True,
            json={
                "properties": {
                    "subject": action.title,
                    "content": action.body,
                    "hs_pipeline": pipeline["id"],
                    "hs_pipeline_stage": stage_id,
                }
            },
        )
        _expect_success(response)
        try:
            created = json_object(response)
            ticket_id = _record_id(created.get("id"))
        except ProviderResponseError as exc:
            raise ProviderOutcomeUnknown("HubSpot's answer to the new ticket was unreadable") from exc
        url = _ui_url(created.get("url")) or await self._link(credential, "0-5", ticket_id)
        return ProviderActionResult(provider=self.provider, reference=ticket_id, url=url)

    async def _records(
        self, credential: ProviderCredential, target: str, rows: List[Dict[str, Any]]
    ) -> List[ProviderRecord]:
        if not rows:
            return []
        label, type_id, fields = _TARGETS[target]
        names: Dict[str, str] = {}
        companies: Dict[str, str] = {}
        if target in _STAGE_FIELDS:
            names = await self._pipeline_names(credential, target)
            companies = await self._companies(credential, target, [row["id"] for row in rows])
        base = None
        if type_id and not all(_ui_url(row.get("url")) for row in rows):
            base = await self._ui_base(credential)

        records = []
        for row in rows:
            properties = row["properties"]
            lines = []
            title = ""
            for key, field_label in fields.items():
                value = properties.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                if key == "hs_note_body":
                    value = _plain(value)
                elif target in _STAGE_FIELDS and key in _STAGE_FIELDS[target]:
                    value = names.get(f"{key == _STAGE_FIELDS[target][1]}:{value}", value)
                if key in ("subject", "dealname", "name", "hs_note_body"):
                    title = value.strip().splitlines()[0] if value.strip() else ""
                lines.append(f"{field_label}: {value}")
            if not lines:
                continue
            if row["id"] in companies:
                lines.insert(1, f"Company: {companies[row['id']]}")
            url = _ui_url(row.get("url"))
            if url is None and base and type_id:
                url = f"{base}/record/{type_id}/{row['id']}"
            try:
                records.append(
                    ProviderRecord(
                        source_id=f"{target}-{row['id']}",
                        title=(title or f"{label} {row['id']}")[:200],
                        content=f"{label}\n" + "\n".join(lines)[:_MAX_CONTENT_CHARS],
                        url=url,
                        external_created_at=properties.get("createdate") or None,
                        external_updated_at=properties.get("hs_lastmodifieddate") or None,
                        container_id=target,
                    )
                )
            except ValueError as exc:
                raise ProviderResponseError("HubSpot record has invalid metadata") from exc
        return records

    async def _pipeline_names(self, credential: ProviderCredential, target: str) -> Dict[str, str]:
        """Labels keyed "False:<pipeline id>" and "True:<stage id>"."""
        payload = await self._call(credential, "GET", f"/crm/pipelines/{HUBSPOT_VERSION}/{target}")
        names = {}
        try:
            for pipeline in _rows(payload, require_properties=False):
                names[f"False:{pipeline['id']}"] = str(pipeline["label"])
                for stage in pipeline["stages"]:
                    names[f"True:{stage['id']}"] = str(stage["label"])
        except (KeyError, TypeError) as exc:
            raise ProviderResponseError("HubSpot sent invalid pipelines") from exc
        return names

    async def _companies(
        self, credential: ProviderCredential, target: str, ids: List[str]
    ) -> Dict[str, str]:
        """Record id -> company name. A token without the company scope gets none."""
        try:
            links = await self._call(
                credential,
                "POST",
                f"/crm/associations/{HUBSPOT_VERSION}/{target}/companies/batch/read",
                json={"inputs": [{"id": record_id} for record_id in ids]},
            )
            company_of = {}
            for link in links.get("results", []):
                to = link["to"]
                primary = [
                    t
                    for t in to
                    if any(a.get("label") == "Primary" for a in t.get("associationTypes", []))
                ]
                if to:
                    company = (primary or to)[0]["toObjectId"]
                    company_of[str(link["from"]["id"])] = _record_id(str(company))
            if not company_of:
                return {}
            payload = await self._call(
                credential,
                "POST",
                f"/crm/objects/{HUBSPOT_VERSION}/companies/batch/read",
                json={
                    "properties": ["name"],
                    "inputs": [{"id": c} for c in sorted(set(company_of.values()))],
                },
            )
            names = {row["id"]: row["properties"].get("name") for row in _rows(payload)}
        except ProviderAuthError:
            return {}
        except (KeyError, TypeError, AttributeError) as exc:
            raise ProviderResponseError("HubSpot sent invalid associations") from exc
        return {
            record_id: str(names[company])[:255]
            for record_id, company in company_of.items()
            if names.get(company)
        }

    async def _ui_base(self, credential: ProviderCredential) -> Optional[str]:
        """Where a person opens this account. A link is a convenience, never a failure."""
        try:
            details = await self._call(credential, "GET", f"/account-info/{HUBSPOT_VERSION}/details")
        except ProviderError:
            return None
        portal, domain = details.get("portalId"), details.get("uiDomain")
        if isinstance(portal, int) and isinstance(domain, str) and _UI_HOST.fullmatch(domain):
            return f"https://{domain}/contacts/{portal}"
        return None

    async def _link(self, credential: ProviderCredential, type_id: str, record_id: str):
        base = await self._ui_base(credential)
        return f"{base}/record/{type_id}/{record_id}" if base else None

    async def _call(
        self, credential: ProviderCredential, method: str, path: str, **kwargs: Any
    ) -> Dict[str, Any]:
        response = await send(
            self._client,
            self.provider,
            method,
            HUBSPOT_API + path,
            credential.token,
            **kwargs,
        )
        _expect_success(response)
        return json_object(response)


def _expect_success(response: httpx.Response) -> None:
    if response.status_code == 403:
        raise ProviderAuthError("HubSpot refused: the token lacks a needed scope")
    if response.status_code == 423:
        raise ProviderRateLimitError("HubSpot is locked for a moment", retry_after(response))
    if response.status_code not in (200, 201, 207):
        raise ProviderResponseError(f"HubSpot returned status {response.status_code}")


def _record_id(value: Any) -> str:
    if not isinstance(value, str) or not value.isdigit() or len(value) > 30:
        raise ProviderResponseError("HubSpot sent an invalid record id")
    return value


def _rows(payload: Dict[str, Any], require_properties: bool = True) -> List[Dict[str, Any]]:
    rows = payload.get("results")
    if not isinstance(rows, list):
        raise ProviderResponseError("HubSpot reply has no results list")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ProviderResponseError("HubSpot sent an invalid record")
        if require_properties and "stages" not in row:
            _record_id(row["id"])
            if not isinstance(row.get("properties"), dict):
                raise ProviderResponseError("HubSpot sent a record without properties")
    return rows


def _ms(value: Any) -> int:
    try:
        return int(datetime.fromisoformat(value).timestamp() * 1000)
    except (TypeError, ValueError) as exc:
        raise ProviderResponseError("HubSpot sent an invalid time") from exc


def _modified_ms(row: Dict[str, Any]) -> int:
    return _ms(row["properties"].get("hs_lastmodifieddate"))


def _filter(operator: str, name: str, value: Any) -> Dict[str, str]:
    return {"propertyName": name, "operator": operator, "value": str(value)}


def _ui_url(url: Any) -> Optional[str]:
    if not isinstance(url, str) or len(url) > 500 or not url.startswith("https://"):
        return None
    return url if _UI_HOST.fullmatch(url[8:].split("/", 1)[0]) else None


def _plain(markup: str) -> str:
    """Note bodies are HTML."""
    text = re.sub(r"<(br|/p|/div|/li)\b[^>]*>", "\n", markup, flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]*>", "", text))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _read_cursor(cursor: Optional[str]) -> Dict[str, Any]:
    if cursor is None:
        return {"t": 0}
    try:
        state = json.loads(cursor)
        valid = isinstance(state, dict) and type(state["t"]) is int
        if valid and "s" in state:
            valid = type(state["s"]) is int and type(state["f"]) is int
    except (ValueError, KeyError):
        valid = False
    if not valid:
        raise ProviderCursorExpired("HubSpot cursor is not readable")
    return state


def _finished(state: Dict[str, Any]) -> Dict[str, int]:
    """The cursor of the next round."""
    return {"t": max(0, state["s"] - _OVERLAP_MS)}
