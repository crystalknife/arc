"""Signing in at a provider: the authorization address, and codes and refresh tokens for access.

The person's browser goes to the provider and comes back to one fixed address. ``state`` ties
the way back to the company, the provider, the scope and the session that started it. Tokens,
codes and states never reach a log, an error or an answer.
"""

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode, urlsplit

import httpx

from arc.db.connection import NotFoundError
from arc.db.scope import platform_scope, tenant_scope
from arc.domain.models import ConnectorProvider, CredentialScope, TenantContext
from arc.security.authorization import CONNECTOR_MANAGE_CREDENTIALS, AuthorizationService
from arc.security.models import AuthenticatedPrincipal
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderReconnectError,
    ProviderResponseError,
    ProviderTransportError,
    parse_provider_json,
)
from arc.services.connector_providers.oauth import OAUTH_PROVIDERS, OAuthProvider
from arc.services.connector_providers.targets import assert_approved_provider_url
from arc.services.domain import TenantSuspendedError

logger = logging.getLogger("arc.connector_oauth")

STATE_LIFETIME = timedelta(minutes=10)
REFRESH_BEFORE_SECONDS = 300
_TIMEOUT = httpx.Timeout(10.0)
_MAX_TOKEN_CHARS = 10_000


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
def oauth_app(provider: ConnectorProvider) -> Optional[tuple[OAuthProvider, str, str]]:
    """How to sign in at ``provider`` with ARC's client id and secret, or None without them."""
    description = OAUTH_PROVIDERS.get(provider)
    if description is None:
        return None
    client_id = os.getenv(description.client_id_setting, "")
    client_secret = os.getenv(description.client_secret_setting, "")
    return (description, client_id, client_secret) if client_id and client_secret else None


def redirect_uri() -> str:
    return os.getenv("CONNECTOR_REDIRECT_URI", "")


def check_oauth_settings() -> None:
    """Refuse to start with half a configuration: it would fail for a customer instead."""
    any_app = False
    for description in OAUTH_PROVIDERS.values():
        names = (description.client_id_setting, description.client_secret_setting)
        given = [bool(os.getenv(name)) for name in names]
        if any(given) and not all(given):
            raise RuntimeError(f"Set both {names[0]} and {names[1]}, or neither")
        any_app = any_app or all(given)
    if any_app:
        address = urlsplit(redirect_uri())
        if address.scheme not in ("http", "https") or not address.hostname:
            raise RuntimeError("CONNECTOR_REDIRECT_URI must be the full address of the callback")


# ----------------------------------------------------------------------
# The stored value
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class OAuthTokens:
    """What a sign-in gave. Stored as one encrypted JSON value."""

    access_token: str
    refresh_token: Optional[str] = None
    expires_at: Optional[float] = None
    instance_url: Optional[str] = None

    def __repr__(self) -> str:
        return "OAuthTokens(***)"

    def to_json(self) -> str:
        return json.dumps(self.__dict__)

    def expires_soon(self) -> bool:
        return self.expires_at is not None and (
            time.time() > self.expires_at - REFRESH_BEFORE_SECONDS
        )


def parse_tokens(stored: str) -> Optional[OAuthTokens]:
    """The tokens of a sign-in, or None for a token somebody pasted."""
    try:
        return OAuthTokens(**json.loads(stored))
    except (ValueError, TypeError):
        return None


# ----------------------------------------------------------------------
# The provider's token endpoint
# ----------------------------------------------------------------------
async def _request_tokens(
    provider: ConnectorProvider,
    grant: dict,
    client: Optional[httpx.AsyncClient],
    before: Optional[OAuthTokens] = None,
) -> OAuthTokens:
    app = oauth_app(provider)
    if app is None:
        raise ProviderTransportError("No sign-in is configured for this provider")
    description, client_id, client_secret = app
    url = assert_approved_provider_url(provider, description.token_url)
    data = {**grant, "client_id": client_id, "client_secret": client_secret}
    own_client = client or httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
    try:
        response = await own_client.post(url, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise ProviderTransportError("The provider's sign-in service failed") from exc
    finally:
        if client is None:
            await own_client.aclose()

    if response.status_code == 429:
        raise ProviderRateLimitError("The provider's sign-in service is rate limiting")
    if response.status_code >= 500:
        raise ProviderTransportError("The provider's sign-in service is unavailable")
    payload = parse_provider_json(response)
    if not isinstance(payload, dict):
        raise ProviderResponseError("Unexpected reply from the provider's sign-in service")
    if response.status_code != 200:
        # HubSpot names its refusal in "status", the standard in "error".
        if "invalid_grant" == payload.get("error") or "BAD_REFRESH_TOKEN" == payload.get("status"):
            raise ProviderReconnectError("The provider withdrew the access")
        raise ProviderAuthError("The provider refused the sign-in")

    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token") or (before.refresh_token if before else None)
    instance_url = payload.get("instance_url") or (before.instance_url if before else None)
    expires_in = payload.get("expires_in")
    if not isinstance(access_token, str) or not 0 < len(access_token) <= _MAX_TOKEN_CHARS:
        raise ProviderResponseError("The provider's sign-in service sent no access token")
    if refresh_token is not None and not (
        isinstance(refresh_token, str) and len(refresh_token) <= _MAX_TOKEN_CHARS
    ):
        raise ProviderResponseError("The provider's sign-in service sent an invalid token")
    if instance_url is not None:
        assert_approved_provider_url(provider, instance_url)
    return OAuthTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=time.time() + expires_in if isinstance(expires_in, (int, float)) else None,
        instance_url=instance_url,
    )


async def refresh_tokens(
    provider: ConnectorProvider,
    tokens: OAuthTokens,
    client: Optional[httpx.AsyncClient] = None,
) -> OAuthTokens:
    """New access. ``ProviderReconnectError`` when only a person can restore it."""
    if not tokens.refresh_token:
        raise ProviderReconnectError("The access ended and cannot be renewed")
    grant = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token}
    return await _request_tokens(provider, grant, client, before=tokens)


# ----------------------------------------------------------------------
# The sign-in
# ----------------------------------------------------------------------
class SignInError(Exception):
    """A sign-in that did not work out. ``reason`` is a code the web app has a sentence for."""

    def __init__(self, reason: str, tenant_id: Optional[str] = None):
        super().__init__(reason)
        self.reason = reason
        self.tenant_id = tenant_id


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class ConnectorSignInService:
    def __init__(
        self,
        repository,
        credential_service,
        encryption_service,
        connector_service,
        tenant_contexts,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self._repo = repository
        self._credentials = credential_service
        self._encryption = encryption_service
        self._connectors = connector_service
        self._tenant_contexts = tenant_contexts
        self._client = client

    async def start(
        self,
        context: TenantContext,
        provider: ConnectorProvider,
        scope: CredentialScope,
        session_id: str,
    ) -> str:
        """The provider's address to send the browser to."""
        app = oauth_app(provider)
        scopes = app and (
            app[0].read_scopes if scope is CredentialScope.READ else app[0].act_scopes
        )
        if not scopes:
            raise SignInError("not_offered", context.tenant_id)
        description, client_id, _ = app
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        await self._repo.add_state(
            state_hash=_hash(state),
            tenant_id=context.tenant_id,
            provider=provider.value,
            scope=scope.value,
            user_id=context.user_id,
            session_hash=_hash(session_id),
            encrypted_verifier=self._encryption.encrypt(verifier)[0],
            expires_at=datetime.now(timezone.utc) + STATE_LIFETIME,
        )
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        query = {
            **description.authorize_params,
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri(),
            "scope": " ".join(scopes),
            "state": state,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        return f"{description.authorize_url}?{urlencode(query)}"

    async def finish(
        self,
        state: str,
        code: Optional[str],
        denied: bool,
        user_id: Optional[str],
        session_id: Optional[str],
    ) -> tuple[str, ConnectorProvider, CredentialScope]:
        """Exchange the code and store the tokens. Raises ``SignInError`` and stores nothing."""
        with platform_scope():  # the state names the company, so there is none yet
            started = await self._repo.take_state(_hash(state))
        if started is None:
            raise SignInError("expired")
        tenant_id = started["tenant_id"]
        if started["expires_at"] <= datetime.now(timezone.utc):
            raise SignInError("expired", tenant_id)
        if (
            not session_id
            or user_id != started["user_id"]
            or not secrets.compare_digest(_hash(session_id), started["session_hash"])
        ):
            # Without the company: this browser may belong to somebody else.
            raise SignInError("other_session")
        if denied or not code:
            raise SignInError("denied", tenant_id)

        context = await self._allowed(tenant_id, user_id)
        provider = ConnectorProvider(started["provider"])
        scope = CredentialScope(started["scope"])
        grant = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(),
            "code_verifier": self._encryption.decrypt(started["encrypted_verifier"]),
        }
        try:
            tokens = await _request_tokens(provider, grant, self._client)
        except ProviderError as exc:
            logger.warning(
                "connector_sign_in_failed tenant=%s provider=%s error=%s",
                tenant_id,
                provider.value,
                type(exc).__name__,
            )
            raise SignInError("failed", tenant_id) from exc
        with tenant_scope(tenant_id):
            await self._credentials.store_credential(context, provider, tokens.to_json(), scope)
            if scope is CredentialScope.READ:
                await self._connectors.resume_provider(context, provider)
        return tenant_id, provider, scope

    async def _allowed(self, tenant_id: str, user_id: str) -> TenantContext:
        """The person may have lost the permission since they started."""
        try:
            with platform_scope():
                context = await self._tenant_contexts.create_tenant_context(tenant_id, user_id)
        except (NotFoundError, TenantSuspendedError, ValueError):
            raise SignInError("not_allowed")
        authorization = AuthorizationService({user_id: context.application_role})
        if not authorization.has_permission(
            AuthenticatedPrincipal(user_id=user_id), CONNECTOR_MANAGE_CREDENTIALS
        ):
            raise SignInError("not_allowed")
        return context
