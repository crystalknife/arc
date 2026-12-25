"""HubSpot and Salesforce against ``httpx.MockTransport``.

Response bodies follow the shapes in the providers' documentation (HubSpot API 2026-09, Salesforce
REST API v68.0). Nothing here was recorded from, or checked against, a live account.
"""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from arc.domain.models import (
    ApprovalStatus,
    ConnectorConfig,
    ConnectorProvider,
    ConnectorStatus,
    CredentialScope,
    Tenant,
    TenantContext,
    UserRole,
)
from arc.services.connector_providers.base import (
    ProviderAction,
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderOutcomeUnknown,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderValidationError,
)
from arc.services.connector_providers.hubspot import HubSpotProviderAdapter
from arc.services.connector_providers.salesforce import SalesforceProviderAdapter

HUBSPOT = ProviderCredential(ConnectorProvider.HUBSPOT, "pat-token")
INSTANCE = "https://acme.my.salesforce.com"
SALESFORCE = ProviderCredential(ConnectorProvider.SALESFORCE, "00D-token", INSTANCE)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat().replace("+00:00", "Z")


class _HubSpot:
    """Search, list and lookups over records kept in memory, with HubSpot's filter rules."""

    def __init__(self, records):
        self.records = records  # id -> modification time in ms
        self.archived = []
        self.searches = []

    def __call__(self, request):
        path = request.url.path
        if path.endswith("/search"):
            body = json.loads(request.content)
            self.searches.append(body)
            assert "after" not in body  # never pages by offset
            rows = list(self.records.items())
            for f in body["filterGroups"][0]["filters"]:
                value = int(f["value"])
                test = {"GTE": int.__ge__, "EQ": int.__eq__, "GT": int.__gt__}[f["operator"]]
                by_time = f["propertyName"] == "hs_lastmodifieddate"
                rows = [r for r in rows if test(r[1] if by_time else int(r[0]), value)]
            by_id = body["sorts"][0]["propertyName"] == "hs_object_id"
            rows.sort(key=lambda r: int(r[0]) if by_id else r[1])
            page = rows[: body["limit"]]
            results = [
                {
                    "id": i,
                    "properties": {
                        "subject": f"Ticket {i}",
                        "content": "Printer offline",
                        "hs_pipeline": "0",
                        "hs_pipeline_stage": "1",
                        "createdate": _iso(t),
                        "hs_lastmodifieddate": _iso(t),
                    },
                    "archived": False,
                }
                for i, t in page
            ]
            reply = {"total": len(rows), "results": results}
            if len(rows) > len(page):
                reply["paging"] = {"next": {"after": str(len(page))}}
            return httpx.Response(200, json=reply)
        if path == "/crm/pipelines/2026-09/tickets":
            stages = [
                {"id": "2", "label": "Waiting", "displayOrder": 1},
                {"id": "1", "label": "New", "displayOrder": 0},
            ]
            return httpx.Response(
                200, json={"results": [{"id": "0", "label": "Support", "stages": stages}]}
            )
        if path == "/crm/associations/2026-09/tickets/companies/batch/read":
            first = json.loads(request.content)["inputs"][0]["id"]
            primary = {"category": "HUBSPOT_DEFINED", "typeId": 26, "label": "Primary"}
            link = {
                "from": {"id": first},
                "to": [{"toObjectId": 77, "associationTypes": [primary]}],
            }
            return httpx.Response(207, json={"status": "COMPLETE", "results": [link]})
        if path == "/crm/objects/2026-09/companies/batch/read":
            return httpx.Response(
                200, json={"results": [{"id": "77", "properties": {"name": "Globex"}}]}
            )
        if path == "/account-info/2026-09/details":
            return httpx.Response(200, json={"portalId": 123456, "uiDomain": "app.hubspot.com"})
        assert request.url.params["archived"] == "true"
        return httpx.Response(200, json={"results": self.archived})


async def _drain(adapter, credential, target, cursor=None, limit=100):
    """Read pages as the sync loop does, until there is no more."""
    records, deleted = [], []
    for _ in range(50):
        page = await adapter.fetch(credential, target, cursor, limit)
        records += page.records
        deleted += page.deleted
        assert page.cursor != cursor or not page.has_more
        cursor = page.cursor
        if not page.has_more:
            return records, deleted, cursor
    raise AssertionError("never finished")


async def test_hubspot_loses_nothing_when_many_records_share_a_time_across_pages():
    times = {"1": 1000, "2": 2000, "3": 2000, "4": 2000, "5": 2000, "6": 2000, "7": 3000}
    fake = _HubSpot(times)
    records, deleted, cursor = await _drain(
        HubSpotProviderAdapter(_client(fake)), HUBSPOT, "tickets", limit=2
    )

    assert {r.source_id for r in records} == {f"tickets-{i}" for i in times}
    assert deleted == []
    first = next(r for r in records if r.source_id == "tickets-1")
    assert first.content == (
        "Ticket\nSubject: Ticket 1\nCompany: Globex\nPipeline: Support\nStatus: New\n"
        "Description: Printer offline"
    )
    assert first.url == "https://app.hubspot.com/contacts/123456/record/0-5/1"
    assert json.loads(cursor)["t"] > 3000


async def test_hubspot_next_round_reads_changes_and_archived_records():
    now = int(datetime.now(UTC).timestamp() * 1000)
    fake = _HubSpot({"1": 1000, "2": now})
    fake.archived = [
        {"id": "9", "properties": {}, "archived": True, "archivedAt": _iso(now)},
        {"id": "8", "properties": {}, "archived": True, "archivedAt": _iso(500)},
    ]
    records, deleted, _ = await _drain(
        HubSpotProviderAdapter(_client(fake)), HUBSPOT, "tickets", json.dumps({"t": now - 60_000})
    )

    assert [r.source_id for r in records] == ["tickets-2"]
    assert deleted == ["tickets-9"]


@pytest.mark.parametrize(
    "response, error",
    [
        (httpx.Response(401, json={"category": "EXPIRED_AUTHENTICATION"}), ProviderAuthError),
        (httpx.Response(429, headers={"Retry-After": "7"}), ProviderRateLimitError),
        (httpx.Response(200, text="<html>"), ProviderResponseError),
        (
            httpx.Response(200, json={"results": [{"id": "x", "properties": {}}]}),
            ProviderResponseError,
        ),
        (httpx.Response(400, json={"status": "error"}), ProviderResponseError),
    ],
)
async def test_hubspot_failures_are_controlled(response, error):
    adapter = HubSpotProviderAdapter(_client(lambda request: response))
    with pytest.raises(error) as raised:
        await adapter.fetch(HUBSPOT, "tickets")
    if error is ProviderRateLimitError:
        assert raised.value.retry_after == 7


async def test_hubspot_creates_a_ticket_in_the_first_stage():
    sent = []

    def handler(request):
        if request.method == "POST":
            sent.append(json.loads(request.content))
            return httpx.Response(201, json={"id": "501", "properties": {}})
        return _HubSpot({})(request)

    result = await HubSpotProviderAdapter(_client(handler)).act(
        HUBSPOT, ProviderAction("tickets", "It broke", "Printer")
    )

    assert sent == [
        {
            "properties": {
                "subject": "Printer",
                "content": "It broke",
                "hs_pipeline": "0",
                "hs_pipeline_stage": "1",
            }
        }
    ]
    assert result.reference == "501"
    assert result.url == "https://app.hubspot.com/contacts/123456/record/0-5/501"


# -- Salesforce -----------------------------------------------------------------

_CASE_ID = "500D000000AbCdEIAV"
_CASE = {
    "attributes": {"type": "Case"},
    "Id": _CASE_ID,
    "SystemModstamp": "2026-12-01T10:00:00.000+0000",
    "CaseNumber": "00001001",
    "Subject": "Printer offline",
    "Account": {"Name": "Globex"},
    "CaseComments": {
        "done": True,
        "records": [
            {"CommentBody": "Restarted it", "IsPublished": False, "CreatedDate": "2026-12-02"}
        ],
    },
}
_VISIBLE = ["Id", "SystemModstamp", "CaseNumber", "Subject", "AccountId"]


class _Salesforce:
    def __init__(self, *pages, deleted=None, comments=()):
        self.pages = list(pages)
        self.queries = []
        self.deleted = deleted
        self.comments = list(comments)

    def __call__(self, request):
        assert request.url.host == "acme.my.salesforce.com"
        path = request.url.path
        if path.endswith("/describe"):
            return httpx.Response(200, json={"fields": [{"name": n} for n in _VISIBLE]})
        if path.endswith("/deleted/"):
            return self.deleted
        soql = request.url.params["q"]
        self.queries.append(soql)
        if "FROM CaseComment " in soql + " " and not soql.startswith("SELECT Id, SystemModstamp"):
            rows = self.comments
        else:
            rows = self.pages.pop(0) if self.pages else []
        return httpx.Response(200, json={"totalSize": len(rows), "done": True, "records": rows})


async def test_salesforce_pages_by_time_and_id_and_asks_only_for_visible_fields():
    second = {**_CASE, "Id": "500D000000AbCdFIAV", "CaseComments": None}
    fake = _Salesforce([_CASE], [second], [])
    records, _, cursor = await _drain(
        SalesforceProviderAdapter(_client(fake)), SALESFORCE, "Case", limit=1
    )

    assert [r.source_id for r in records] == [f"Case-{_CASE_ID}", "Case-500D000000AbCdFIAV"]
    assert records[0].content == (
        "Case\nCase number: 00001001\nSubject: Printer offline\nAccount: Globex\n"
        "Internal comment (2026-12-02): Restarted it"
    )
    assert records[0].url == f"{INSTANCE}/lightning/r/Case/{_CASE_ID}/view"
    assert "Description" not in fake.queries[0]  # hidden from this user
    assert (
        "WHERE (SystemModstamp > 2026-12-01T10:00:00Z OR (SystemModstamp = 2026-12-01T10:00:00Z "
        f"AND Id > '{_CASE_ID}')) ORDER BY SystemModstamp, Id LIMIT 1"
    ) in fake.queries[1]
    assert re.fullmatch(r'\{"since": "[0-9T:-]+Z"\}', cursor)


def _deleted_reply(covered):
    return httpx.Response(
        200,
        json={
            "deletedRecords": [{"id": _CASE_ID, "deletedDate": "2026-12-02T00:00:00.000+0000"}],
            "earliestDateAvailable": "2020-01-01T00:00:00.000+0000",
            "latestDateCovered": covered,
        },
    )


def _since(age):
    return json.dumps({"since": (datetime.now(UTC) - age).strftime("%Y-%m-%dT%H:%M:%SZ")})


async def test_salesforce_next_round_reads_comments_and_removals():
    covered = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    comment = {
        "Id": "00aD000000AbCdEIAV",
        "ParentId": _CASE_ID,
        "SystemModstamp": _CASE["SystemModstamp"],
    }
    fake = _Salesforce([], [_CASE], deleted=_deleted_reply(covered), comments=[comment])

    records, deleted, cursor = await _drain(
        SalesforceProviderAdapter(_client(fake)), SALESFORCE, "Case", _since(timedelta(hours=1))
    )

    assert [r.source_id for r in records] == [f"Case-{_CASE_ID}"]
    assert f"WHERE Id IN ('{_CASE_ID}')" in fake.queries[-1]
    assert deleted == [f"Case-{_CASE_ID}"]
    # The next round must not start after what the list of removals reached.
    assert json.loads(cursor)["since"] == covered[:19] + "Z"


async def test_salesforce_reads_everything_again_when_removals_are_too_old():
    adapter = SalesforceProviderAdapter(_client(_Salesforce()))
    with pytest.raises(ProviderCursorExpired):
        await adapter.fetch(SALESFORCE, "Case", _since(timedelta(days=16)))


@pytest.mark.parametrize(
    "address",
    ["https://evil.example.com", "https://acme.my.salesforce.com.evil.com", f"{INSTANCE}/x", None],
)
async def test_salesforce_sends_nothing_outside_salesforce(address):
    def handler(request):
        raise AssertionError("a request was sent")

    credential = ProviderCredential(ConnectorProvider.SALESFORCE, "token", address)
    with pytest.raises(ProviderValidationError):
        await SalesforceProviderAdapter(_client(handler)).fetch(credential, "Case")


@pytest.mark.parametrize(
    "status, code, error",
    [
        (401, "INVALID_SESSION_ID", ProviderAuthError),
        (403, "REQUEST_LIMIT_EXCEEDED", ProviderRateLimitError),
        (400, "MALFORMED_QUERY", ProviderResponseError),
    ],
)
async def test_salesforce_failures_are_controlled(status, code, error):
    reply = httpx.Response(status, json=[{"message": "no", "errorCode": code}])
    adapter = SalesforceProviderAdapter(_client(lambda request: reply))
    with pytest.raises(error):
        await adapter.fetch(SALESFORCE, "Account")


@pytest.mark.parametrize(
    "answer", [httpx.ReadTimeout("slow"), httpx.Response(503), httpx.Response(201, text="?")]
)
async def test_a_create_without_an_answer_is_sent_once_and_reported_as_unknown(answer):
    calls = []

    def handler(request):
        calls.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    with pytest.raises(ProviderOutcomeUnknown):
        await SalesforceProviderAdapter(_client(handler)).act(
            SALESFORCE, ProviderAction("Case", "It broke", "Printer")
        )
    assert len(calls) == 1


# -- The action, through approval ------------------------------------------------


async def test_create_ticket_needs_approval_and_a_configured_destination(db):
    from arc.repositories.approvals import PostgreSQLApprovalRequestRepository
    from arc.repositories.connector_credentials import PostgreSQLConnectorCredentialRepository
    from arc.repositories.connectors import PostgreSQLConnectorRepository
    from arc.repositories.tenancy import PostgreSQLTenantRepository
    from arc.repositories.tools import PostgreSQLToolExecutionRepository
    from arc.security.authorization import AuthorizationService
    from arc.security.encryption import EncryptionService
    from arc.security.models import ApplicationRole, AuthenticatedPrincipal
    from arc.services.approvals import HumanApprovalService
    from arc.services.connector_credentials import ConnectorCredentialService
    from arc.services.connector_providers.fake_crm import (
        FakeHubSpotProvider,
        FakeSalesforceProvider,
    )
    from arc.services.connector_providers.registry import ProviderRegistry
    from arc.services.external_actions import ExternalActionService
    from arc.services.tools import (
        ToolDeniedError,
        ToolExecutionError,
        ToolExecutionService,
        build_platform_tool_registry,
    )

    suffix = uuid.uuid4().hex[:8]
    tenants = PostgreSQLTenantRepository(db)
    tenant = await tenants.create(Tenant(id=f"crm-{suffix}", name="CRM Tenant"))
    requester, approver = f"req-{suffix}", f"app-{suffix}"
    context = TenantContext(
        tenant_id=tenant.id, tenant_name=tenant.name, user_id=requester, role=UserRole.MEMBER
    )
    connectors = PostgreSQLConnectorRepository(db)
    await connectors.create(
        ConnectorConfig(
            id=f"conn-{suffix}",
            tenant_id=tenant.id,
            provider=ConnectorProvider.HUBSPOT,
            name="support",
            target="tickets",
            status=ConnectorStatus.ACTIVE,
        )
    )
    encryption = EncryptionService(key=b"\x07" * 32, key_version=1)
    credentials = ConnectorCredentialService(
        PostgreSQLConnectorCredentialRepository(db), encryption
    )
    for provider in (ConnectorProvider.HUBSPOT, ConnectorProvider.SALESFORCE):
        await credentials.create_credential(context, provider, "act-token", CredentialScope.ACT)
    hubspot, salesforce = FakeHubSpotProvider(), FakeSalesforceProvider()
    approvals = HumanApprovalService(PostgreSQLApprovalRequestRepository(db))
    tools = ToolExecutionService(
        registry=build_platform_tool_registry(),
        record_repo=PostgreSQLToolExecutionRepository(db),
        approval_service=approvals,
        encryption_service=encryption,
        external_action_service=ExternalActionService(
            connector_repo=connectors,
            provider_registry=ProviderRegistry(
                {ConnectorProvider.HUBSPOT: hubspot, ConnectorProvider.SALESFORCE: salesforce}
            ),
            credential_service=credentials,
        ),
    )
    authorization = AuthorizationService(
        {
            requester: ApplicationRole.OPERATIONS_USER,
            approver: ApplicationRole.COMPANY_ADMINISTRATOR,
        }
    )

    async def run(provider, approval_id=None):
        return await tools.execute_tool(
            context,
            AuthenticatedPrincipal(user_id=requester),
            "create_ticket",
            {"provider": provider, "title": "Printer", "description": "It broke"},
            authorization,
            approval_id=approval_id,
        )

    async def approved(provider):
        with pytest.raises(ToolDeniedError) as denied:
            await run(provider)
        await approvals.decide_request(
            context, approver, denied.value.approval_id, ApprovalStatus.APPROVED
        )
        return denied.value.approval_id

    try:
        approval_id = await approved("hubspot")
        assert hubspot.created == []
        result = await run("hubspot", approval_id)
        assert hubspot.created == [("tickets", "Printer", "It broke")]
        assert result.output["reference"] and result.output["url"]

        # No Case connector is configured: approval alone does not choose a destination.
        with pytest.raises(ToolExecutionError):
            await run("salesforce", await approved("salesforce"))
        assert salesforce.created == []

        class _Lost(FakeHubSpotProvider):
            async def act(self, credential, action):
                raise ProviderOutcomeUnknown("no answer")

        tools.external_action_service._registry = ProviderRegistry(
            {ConnectorProvider.HUBSPOT: _Lost()}
        )
        with pytest.raises(ToolExecutionError) as lost:
            await run("hubspot", await approved("hubspot"))
        assert "may have been created" in lost.value.user_message
    finally:
        await tenants.delete(tenant.id)
