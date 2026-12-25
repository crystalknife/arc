"""Connecting a provider by signing in there, and keeping the access fresh.

The provider is a fake entry that uses Salesforce's addresses, because it returns every field ARC
stores. No real provider account was available.
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from arc.api.context import app_context
from arc.domain.models import (
    ConnectorProvider,
    CredentialScope,
    Membership,
    Session,
    Tenant,
    TenantContext,
    User,
    UserRole,
)
from arc.repositories.connector_credentials import PostgreSQLConnectorCredentialRepository
from arc.security.encryption import EncryptionService
from arc.security.session import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from arc.services import connector_oauth
from arc.services.connector_credentials import ConnectorCredentialService
from arc.services.connector_oauth import OAuthTokens, check_oauth_settings, parse_tokens
from arc.services.connector_providers.base import ProviderReconnectError, ProviderTransportError
from arc.services.connector_providers.oauth import OAuthProvider

SALESFORCE = ConnectorProvider.SALESFORCE
SECRETS = ("the-code", "access-1", "refresh-1", "client-secret-1")

pytestmark = pytest.mark.usefixtures("provider")


@pytest.fixture
def provider(monkeypatch):
    entry = OAuthProvider(
        authorize_url="https://login.salesforce.com/services/oauth2/authorize",
        token_url="https://login.salesforce.com/services/oauth2/token",
        read_scopes=("api", "refresh_token"),
        client_id_setting="FAKE_CLIENT_ID",
        client_secret_setting="FAKE_CLIENT_SECRET",
        authorize_params={"prompt": "consent"},
    )
    monkeypatch.setitem(connector_oauth.OAUTH_PROVIDERS, SALESFORCE, entry)
    monkeypatch.setenv("FAKE_CLIENT_ID", "client-1")
    monkeypatch.setenv("FAKE_CLIENT_SECRET", "client-secret-1")
    monkeypatch.setenv("CONNECTOR_REDIRECT_URI", "https://arc.test/api/auth/connectors/callback")
    return entry


class _TokenEndpoint:
    """Answers like RFC 6749 section 5 and counts what it was asked."""

    def __init__(self, reply=None, status=200, delay=0.0):
        self.requests = []
        self.reply = reply
        self.status = status
        self.delay = delay

    async def __call__(self, request):
        self.requests.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        await asyncio.sleep(self.delay)
        n = len(self.requests)
        return httpx.Response(
            self.status,
            json=self.reply
            or {
                "access_token": f"access-{n}",
                "refresh_token": f"refresh-{n}",
                "expires_in": 3600,
                "instance_url": "https://acme.my.salesforce.com",
            },
        )

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


# ----------------------------------------------------------------------
# The sign-in, through the API
# ----------------------------------------------------------------------
class _Company:
    def __init__(self, client, db, tenant, monkeypatch):
        self.client, self.db, self.tenant = client, db, tenant
        self.people = []
        self.endpoint = _TokenEndpoint()
        service = app_context.connector_sign_in_service
        monkeypatch.setattr(service, "_client", self.endpoint.client())
        self.repo = PostgreSQLConnectorCredentialRepository(db)

    async def person(self, role="company_administrator"):
        """A member with a browser session: (user id, session id)."""
        user = await self.db.create_user(
            User(id=f"oa-{uuid.uuid4().hex}", email=f"{uuid.uuid4().hex}@example.com", username="p")
        )
        self.people.append(user.id)
        await self.db.create_membership(
            Membership(
                id=f"oa-{uuid.uuid4().hex}",
                user_id=user.id,
                tenant_id=self.tenant.id,
                role=UserRole.MEMBER,
            )
        )
        await self.sql(
            "UPDATE memberships SET application_role = $2 WHERE user_id = $1", user.id, role
        )
        return user.id, await self.session(user.id)

    async def session(self, user_id):
        now = datetime.now(timezone.utc)
        session = Session(
            id=f"session-{uuid.uuid4().hex}",
            user_id=user_id,
            csrf_token="csrf",
            created_at=now,
            expires_at=now.replace(year=now.year + 1),
        )
        await self.db.create_session(session)
        return session.id

    async def sql(self, statement, *values):
        async with self.db._connection_pool.acquire() as conn:
            return await conn.fetch(statement, *values)

    def sign_in_as(self, session_id):
        self.client.cookies.clear()
        if session_id:
            self.client.cookies.set(SESSION_COOKIE_NAME, session_id)
            self.client.cookies.set(CSRF_COOKIE_NAME, "csrf")

    def start(self, session_id, tenant_id=None, provider="salesforce", scope="read"):
        self.sign_in_as(session_id)
        return self.client.post(
            f"/tenants/{tenant_id or self.tenant.id}/connectors/oauth/{provider}/start",
            params={"scope": scope},
            headers={"X-CSRF-Token": "csrf"},
        )

    def state(self, session_id):
        address = self.start(session_id).json()["authorize_url"]
        return parse_qs(urlsplit(address).query)["state"][0]

    def come_back(self, session_id, **params):
        self.sign_in_as(session_id)
        response = self.client.get(
            "/auth/connectors/callback", params=params, follow_redirects=False
        )
        assert response.status_code == 302
        target = urlsplit(response.headers["location"])
        return target.path, {k: v[0] for k, v in parse_qs(target.query).items()}

    async def stored(self):
        return await self.repo.states(self.tenant.id)


@pytest.fixture
async def company(client, db, monkeypatch):
    tenant = await db.create_tenant(Tenant(id=f"oa-{uuid.uuid4().hex[:10]}", name="OAuth"))
    company = _Company(client, db, tenant, monkeypatch)
    yield company
    client.cookies.clear()
    await company.sql("DELETE FROM tenants WHERE id = $1", tenant.id)
    await company.sql("DELETE FROM users WHERE id = ANY($1::varchar[])", company.people)


async def test_a_sign_in_stores_encrypted_tokens_and_starts_reading(company, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    user_id, session = await company.person()
    started = company.start(session)
    query = parse_qs(urlsplit(started.json()["authorize_url"]).query)
    assert started.json()["authorize_url"].startswith("https://login.salesforce.com/")
    assert query["redirect_uri"] == ["https://arc.test/api/auth/connectors/callback"]
    assert query["code_challenge_method"] == ["S256"] and query["prompt"] == ["consent"]
    assert query["scope"] == ["api refresh_token"]

    state = query["state"][0]
    path, result = company.come_back(session, code="the-code", state=state)
    assert path == f"/app/t/{company.tenant.id}/connectors"
    assert result == {"connect": "done", "provider": "salesforce", "scope": "read"}
    sent = company.endpoint.requests[0]
    assert sent["code"] == "the-code" and len(sent["code_verifier"]) >= 43
    assert await company.stored() == {("salesforce", "read"): False}

    row = await company.repo.get_by_tenant_and_provider(company.tenant.id, "salesforce", "read")
    assert not any(secret.encode() in row.encrypted_credential for secret in SECRETS)
    metadata = company.client.get(
        f"/tenants/{company.tenant.id}/connectors/credentials/salesforce"
    ).text
    printed = capsys.readouterr()
    # The test client logs the addresses it calls itself; ARC's own lines must not have them.
    lines = [r.getMessage() for r in caplog.records if not r.name.startswith("http")]
    logs = "\n".join(
        [*lines, *(x for x in (printed.out + printed.err).splitlines() if " httpx" not in x)]
    )
    for secret in (*SECRETS, state):
        assert secret not in metadata and secret not in logs
    audit = await company.sql(
        "SELECT operation, actor_user_id FROM connector_credential_audit WHERE tenant_id = $1",
        company.tenant.id,
    )
    assert [tuple(row) for row in audit] == [("create", user_id)]


async def test_a_state_works_once_and_only_for_who_started_it(company):
    _, session = await company.person()
    other_id, other = await company.person()

    assert company.come_back(session, code="c", state="invented") == (
        "/app/connectors",
        {"connect": "expired"},
    )
    assert company.come_back(session, code="c")[1] == {"connect": "expired"}
    # Another person, nobody, and another session of the same person.
    for intruder in (other, None, "same person"):
        state = company.state(session)
        if intruder == "same person":
            row = await company.sql("SELECT user_id FROM sessions WHERE id = $1", session)
            intruder = await company.session(row[0]["user_id"])
        assert company.come_back(intruder, code="c", state=state)[1] == {"connect": "other_session"}
        assert company.come_back(session, code="c", state=state)[1] == {"connect": "expired"}
    assert company.endpoint.requests == [] and await company.stored() == {}

    state = company.state(session)
    await company.sql(
        "UPDATE connector_oauth_states SET expires_at = now() WHERE tenant_id = $1",
        company.tenant.id,
    )
    assert company.come_back(session, code="c", state=state)[1] == {"connect": "expired"}

    state = company.state(session)
    assert company.come_back(session, code="c", state=state)[1]["connect"] == "done"
    assert company.come_back(session, code="c", state=state)[1] == {"connect": "expired"}
    assert len(company.endpoint.requests) == 1


async def test_a_sign_in_that_fails_says_so_without_the_words_of_the_provider(company):
    user_id, session = await company.person()
    path, result = company.come_back(
        session, state=company.state(session), error="access_denied", error_description="<b>x</b>"
    )
    assert path == f"/app/t/{company.tenant.id}/connectors" and result == {"connect": "denied"}

    company.endpoint.status, company.endpoint.reply = 400, {"error": "invalid_grant"}
    state = company.state(session)
    assert company.come_back(session, code="c", state=state)[1] == {"connect": "failed"}

    company.endpoint.status = 200
    company.endpoint.reply = {"access_token": "a", "instance_url": "https://evil.example"}
    state = company.state(session)
    assert company.come_back(session, code="c", state=state)[1] == {"connect": "failed"}

    # The person lost the permission while they were at the provider.
    company.endpoint.reply = None
    state = company.state(session)
    await company.sql(
        "UPDATE memberships SET application_role = 'employee' WHERE user_id = $1", user_id
    )
    assert company.come_back(session, code="c", state=state)[1] == {"connect": "not_allowed"}
    assert await company.stored() == {}


async def test_only_an_administrator_of_the_company_can_start(company, db):
    _, session = await company.person()
    _, worker = await company.person("operations_user")
    assert company.start(None).status_code == 401
    assert company.start(worker).status_code == 403
    assert company.start(session, provider="github").status_code == 400
    assert company.start(session, scope="act").status_code == 400  # it cannot act

    foreign = await db.create_tenant(Tenant(id=f"oa-{uuid.uuid4().hex[:10]}", name="Foreign"))
    try:
        assert company.start(session, tenant_id=foreign.id).status_code in (403, 404)
    finally:
        await company.sql("DELETE FROM tenants WHERE id = $1", foreign.id)
    rows = await company.sql(
        "SELECT 1 FROM connector_oauth_states WHERE tenant_id = ANY($1::varchar[])",
        [company.tenant.id, foreign.id],
    )
    assert rows == []


# ----------------------------------------------------------------------
# Keeping the access fresh
# ----------------------------------------------------------------------
@pytest.fixture
async def tenant(db):
    tenant = await db.create_tenant(Tenant(id=f"oa-{uuid.uuid4().hex[:10]}", name="Refresh"))
    yield tenant
    async with db._connection_pool.acquire() as conn:
        await conn.execute("DELETE FROM tenants WHERE id = $1", tenant.id)


async def _connected(db, tenant, endpoint, expires_in):
    repo = PostgreSQLConnectorCredentialRepository(db)
    service = ConnectorCredentialService(
        repo, EncryptionService(key=b"\x01" * 32, key_version=1), client=endpoint.client()
    )
    context = TenantContext(tenant_id=tenant.id, tenant_name="t", user_id="u", role=UserRole.OWNER)
    tokens = OAuthTokens("access-0", "refresh-0", time.time() + expires_in, None)
    await service.store_credential(context, SALESFORCE, tokens.to_json(), CredentialScope.READ)
    return service, context


async def test_two_workers_refresh_once_and_keep_the_new_refresh_token(db, tenant):
    endpoint = _TokenEndpoint(delay=0.2)
    service, _ = await _connected(db, tenant, endpoint, expires_in=60)
    both = await asyncio.gather(
        *(service.provider_credential(tenant.id, SALESFORCE) for _ in range(2))
    )
    assert [credential.token for credential in both] == ["access-1", "access-1"]
    assert both[0].instance_url == "https://acme.my.salesforce.com"
    assert [r["refresh_token"] for r in endpoint.requests] == ["refresh-0"]
    stored = parse_tokens(await service.resolve_credential(tenant.id, SALESFORCE))
    assert stored.refresh_token == "refresh-1"


async def test_a_rejected_token_is_refreshed_once(db, tenant):
    endpoint = _TokenEndpoint(reply={"access_token": "fresh", "expires_in": 3600})
    service, _ = await _connected(db, tenant, endpoint, expires_in=3600)
    assert (await service.provider_credential(tenant.id, SALESFORCE)).token == "access-0"
    both = await asyncio.gather(
        *(service.provider_credential(tenant.id, SALESFORCE, rejected="access-0") for _ in range(2))
    )
    assert {credential.token for credential in both} == {"fresh"}
    assert len(endpoint.requests) == 1
    # A provider that sends no new refresh token means: keep the old one.
    stored = parse_tokens(await service.resolve_credential(tenant.id, SALESFORCE))
    assert stored.refresh_token == "refresh-0"


async def test_a_refusal_for_good_asks_for_a_new_connection(db, tenant):
    endpoint = _TokenEndpoint(reply={"error": "temporarily_unavailable"}, status=503)
    service, context = await _connected(db, tenant, endpoint, expires_in=0)
    with pytest.raises(ProviderTransportError):
        await service.provider_credential(tenant.id, SALESFORCE)
    assert await service.states(context) == {("salesforce", "read"): False}

    endpoint.status, endpoint.reply = 400, {"error": "invalid_grant"}
    for _ in range(2):
        with pytest.raises(ProviderReconnectError):
            await service.provider_credential(tenant.id, SALESFORCE)
    assert len(endpoint.requests) == 2  # the last attempt did not ask again
    assert await service.states(context) == {("salesforce", "read"): True}

    fresh = OAuthTokens("again", "refresh", time.time() + 3600)
    await service.store_credential(context, SALESFORCE, fresh.to_json(), CredentialScope.READ)
    assert (await service.provider_credential(tenant.id, SALESFORCE)).token == "again"
    assert await service.states(context) == {("salesforce", "read"): False}


async def test_a_pasted_token_is_used_as_it_is(db, tenant):
    endpoint = _TokenEndpoint()
    service, context = await _connected(db, tenant, endpoint, expires_in=0)
    for pasted in ("ghp_plain", "12345", '"quoted"'):
        await service.store_credential(context, SALESFORCE, pasted, CredentialScope.READ)
        credential = await service.provider_credential(tenant.id, SALESFORCE, rejected=pasted)
        assert (credential.token, credential.instance_url) == (pasted, None)
    assert endpoint.requests == []


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, value",
    [
        ("FAKE_CLIENT_SECRET", ""),
        ("CONNECTOR_REDIRECT_URI", ""),
        ("CONNECTOR_REDIRECT_URI", "/auth/connectors/callback"),
    ],
)
async def test_half_a_configuration_stops_the_app(monkeypatch, name, value):
    check_oauth_settings()
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        check_oauth_settings()


async def test_tokens_have_no_readable_form():
    assert "secret" not in repr(OAuthTokens("secret", "secret"))
    assert parse_tokens("[1]") is None and json.loads(OAuthTokens("a").to_json())
