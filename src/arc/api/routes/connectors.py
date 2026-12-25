from typing import Any, Dict, Optional

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)

from arc.api.context import app_context
from arc.api.pagination import PaginationParams, paginate
from arc.api.routes.common import _require_path_tenant_matches_context
from arc.api.schemas import (
    AUTHENTICATED_ERROR_RESPONSES,
    ConnectorCreateRequest,
    ConnectorScheduleRequest,
)
from arc.db.connection import DuplicateKeyError, NotFoundError
from arc.domain.models import (
    ConnectorProvider,
    CredentialScope,
    TenantContext,
)
from arc.security.authorization import (
    CONNECTOR_CREATE,
    CONNECTOR_MANAGE_CREDENTIALS,
    CONNECTOR_READ,
    CONNECTOR_SYNC,
)
from arc.security.dependencies import (
    require_tenant_permission,
)
from arc.security.session import SESSION_COOKIE_NAME
from arc.services.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialService,
)
from arc.services.connector_oauth import ConnectorSignInService, SignInError, oauth_app
from arc.services.connector_sync import ConnectorSyncError, ConnectorSyncService
from arc.services.connectors import ConnectorService
from arc.services.job_handlers import (
    CONNECTOR_DELETE_JOB,
    CONNECTOR_SYNC_JOB,
    connector_job_key,
    error_message,
)
from arc.services.jobs import JobService

router = APIRouter()


# Maximum accepted plaintext credential length in characters (V2-ADR-015).
# Bounds the value before encryption, persistence, or downstream processing.
MAX_CREDENTIAL_LENGTH = 10_000


def _get_credential_service_or_503() -> ConnectorCredentialService:
    """Resolve the credential management service or return 503.

    The credential management service requires CONNECTOR_ENCRYPTION_KEY
    to be configured. When it is absent the service is intentionally
    unavailable: ENV-only credential mode remains active for connector
    sync, but credential management API operations cannot function
    without encryption.  This dependency returns 503 instead of leaking
    an internal KeyError as 500.
    """
    try:
        service = app_context.connector_credential_service
    except KeyError:
        service = None
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Connector credential management requires CONNECTOR_ENCRYPTION_KEY to be configured"
            ),
        )
    return service


# Everybody can make a token for these; the others need ARC's own app at the provider.
_ALWAYS_OFFERED = {ConnectorProvider.GITHUB, ConnectorProvider.SLACK, ConnectorProvider.LINEAR}
_TOKEN_ACCEPTED = _ALWAYS_OFFERED | {ConnectorProvider.HUBSPOT}


def _get_sign_in_service_or_503() -> ConnectorSignInService:
    _get_credential_service_or_503()
    return app_context.connector_sign_in_service


async def _queue_sync(jobs: JobService, context: TenantContext, connector_id: str):
    return await jobs.enqueue(
        CONNECTOR_SYNC_JOB,
        tenant_id=context.tenant_id,
        payload={"connector_id": connector_id},
        created_by=context.user_id,
        unique_key=connector_job_key(CONNECTOR_SYNC_JOB, connector_id),
    )


def _connector_payload(config) -> Dict[str, Any]:
    """Serialize a ConnectorConfig without exposing any credential material."""
    return {
        "id": config.id,
        "tenant_id": config.tenant_id,
        "provider": config.provider.value,
        "name": config.name,
        "target": config.target,
        "status": config.status.value,
        "created_at": config.created_at.isoformat(),
        "updated_at": config.updated_at.isoformat(),
    }


def _sync_payload(config, sync: dict) -> Dict[str, Any]:
    last_success = sync["last_success_at"]
    next_sync = sync["queued_for"]
    if next_sync is None and config.sync_minutes and not config.stopped_reason:
        next_sync = config.next_sync_at
    return {
        "minutes": config.sync_minutes,
        "next_at": next_sync.isoformat() if next_sync else None,
        # The schedule waits until somebody connects the provider again.
        "stopped": config.stopped_reason is not None,
        "failed_records": sync["failed_records"],
        "removing": sync["removing"],
        "running": sync["running"],
        "last_success_at": last_success.isoformat() if last_success else None,
        # Of the latest attempt only: a later success clears it.
        "last_error": error_message(sync["error_kind"]),
    }


@router.get("/tenants/{tenant_id}/connectors", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_connectors(
    tenant_id: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_READ)),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
    connector_sync_service: ConnectorSyncService = Depends(
        lambda: app_context.connector_sync_service
    ),
) -> Dict[str, Any]:
    """List the caller's tenant connector configurations.

    Protected: requires a trusted X-10 tenant context and the
    ``connector:read`` permission. The path ``tenant_id`` is validated for
    consistency against the trusted context (403 on mismatch); the trusted
    context remains authoritative for ownership. No credential material is
    ever returned.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    params = PaginationParams.from_query(limit, offset)
    connectors, total = await connector_service.list_connectors_paginated(
        context, params.limit, params.offset
    )
    syncs = await connector_sync_service.status(context, [c.id for c in connectors])
    return paginate(
        [{**_connector_payload(c), "sync": _sync_payload(c, syncs[c.id])} for c in connectors],
        total,
        params,
    )


@router.post("/tenants/{tenant_id}/connectors", responses=AUTHENTICATED_ERROR_RESPONSES)
async def create_connector(
    connector_data: ConnectorCreateRequest,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_CREATE)),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    """Create a connector configuration for the trusted tenant and start its first sync.

    Protected: requires a trusted X-10 tenant context and the
    ``connector:create`` permission. The provider must be one of the
    code-defined approved providers (GitHub, Slack, Linear per ADR-002).
    The path ``tenant_id`` is validated for consistency against the trusted
    context (403 on mismatch). Credentials are never accepted or returned.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        created = await connector_service.create_connector(
            context, connector_data.provider, connector_data.name, connector_data.target
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Connector already exists",
        )
    await _queue_sync(jobs, context, created.id)
    return _connector_payload(created)


@router.get("/tenants/{tenant_id}/connectors/providers", responses=AUTHENTICATED_ERROR_RESPONSES)
async def list_providers(
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_READ)),
    connector_sync_service: ConnectorSyncService = Depends(
        lambda: app_context.connector_sync_service
    ),
) -> Dict[str, Any]:
    """What can be connected, how, and what is connected. Never a credential."""
    _require_path_tenant_matches_context(tenant_id, context)
    try:
        states = await _get_credential_service_or_503().states(context)
        storage = True
    except HTTPException:
        states, storage = {}, False

    def state(provider: ConnectorProvider, scope: CredentialScope) -> str:
        needs_reconnect = states.get((provider.value, scope.value))
        return {None: "none", False: "connected", True: "reconnect"}[needs_reconnect]

    items = []
    for provider in ConnectorProvider:
        app = oauth_app(provider)
        if provider not in connector_sync_service.registry.providers() or not (
            app or provider in _ALWAYS_OFFERED
        ):
            continue
        items.append(
            {
                "provider": provider.value,
                "sign_in": storage and app is not None,
                "sign_in_to_act": storage and app is not None and bool(app[0].act_scopes),
                "paste_token": storage and provider in _TOKEN_ACCEPTED,
                "read": state(provider, CredentialScope.READ),
                "act": state(provider, CredentialScope.ACT),
            }
        )
    return {"items": items}


@router.post(
    "/tenants/{tenant_id}/connectors/oauth/{provider}/start",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def start_sign_in(
    tenant_id: str,
    provider: ConnectorProvider,
    request: Request,
    scope: CredentialScope = Query(default=CredentialScope.READ),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    sign_in: ConnectorSignInService = Depends(_get_sign_in_service_or_503),
) -> Dict[str, str]:
    """The address at the provider where the person allows ARC to read, or to act."""
    _require_path_tenant_matches_context(tenant_id, context)
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_id:
        # The way back is recognised by the session, and a bearer token has none.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Sign in to ARC in a browser first"
        )
    try:
        return {"authorize_url": await sign_in.start(context, provider, scope, session_id)}
    except SignInError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ARC cannot sign in at this provider for this purpose",
        )


@router.patch(
    "/tenants/{tenant_id}/connectors/{connector_id}", responses=AUTHENTICATED_ERROR_RESPONSES
)
async def schedule_connector(
    tenant_id: str,
    connector_id: str,
    schedule: ConnectorScheduleRequest,
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_CREATE)),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
) -> Dict[str, Any]:
    """Change how often a connector syncs by itself."""
    _require_path_tenant_matches_context(tenant_id, context)
    try:
        return _connector_payload(
            await connector_service.set_schedule(context, connector_id, schedule.sync_minutes)
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connector not found")


@router.delete(
    "/tenants/{tenant_id}/connectors/{connector_id}",
    status_code=status.HTTP_202_ACCEPTED,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_connector(
    tenant_id: str,
    connector_id: str,
    keep_documents: bool = Query(default=False),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_CREATE)),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    """Switch a connector off now, and delete it and its documents in the background."""
    _require_path_tenant_matches_context(tenant_id, context)
    try:
        await connector_service.switch_off(context, connector_id)
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connector not found")
    job = await jobs.enqueue(
        CONNECTOR_DELETE_JOB,
        tenant_id=context.tenant_id,
        payload={"connector_id": connector_id, "keep_documents": keep_documents},
        created_by=context.user_id,
        unique_key=connector_job_key(CONNECTOR_DELETE_JOB, connector_id),
    )
    return {"job_id": job.id, "status": job.status}


@router.post(
    "/tenants/{tenant_id}/connectors/{connector_id}/sync",
    status_code=status.HTTP_202_ACCEPTED,
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def sync_connector(
    connector_id: str,
    tenant_id: str,
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_SYNC)),
    connector_sync_service: ConnectorSyncService = Depends(
        lambda: app_context.connector_sync_service
    ),
    jobs: JobService = Depends(lambda: app_context.job_service),
) -> Dict[str, Any]:
    """Queue a sync of one tenant-owned connector into Company Brain.

    Protected: requires a trusted X-10 tenant context and the
    ``connector:sync`` permission, checked again when the job runs. The path
    ``tenant_id`` is validated for consistency against the trusted context
    (403 on mismatch). Returns the job to follow; asking again while one is
    waiting returns that same job.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        await connector_sync_service.find(context, connector_id)
    except NotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Connector not found",
        )
    except ConnectorSyncError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Connector synchronization failed",
        )

    job = await _queue_sync(jobs, context, connector_id)
    # The one that waits may be waiting for a rate limit.
    await jobs.hurry(context.tenant_id, connector_job_key(CONNECTOR_SYNC_JOB, connector_id))
    return {"job_id": job.id, "status": job.status}


# ---------------------------------------------------------------------------
# Connector credential management (V2-ADR-015, Issue #137)
# ---------------------------------------------------------------------------


def _credential_scope(value: str) -> CredentialScope:
    """Resolve the ``scope`` query parameter, or 400 (ADR-013).

    Defaults to ``read`` at every call site, so an administrator who does
    not know about act credentials keeps managing exactly the credential
    they used to manage. An act credential is only ever touched by a
    request that names it.
    """
    try:
        return CredentialScope(value)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="scope must be 'read' or 'act'",
        )


@router.get(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def get_credential_metadata(
    tenant_id: str,
    provider: str,
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> Dict[str, Any]:
    """Return safe metadata for a connector credential (never the secret).

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. Returns only provider, scope, key_version, and
    timestamps. ``scope`` selects the read credential (default) or the
    act credential (ADR-013); they are separate credentials and this
    never conflates them.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    metadata = await credential_service.get_credential_metadata(
        context, provider_enum, _credential_scope(scope)
    )
    if metadata is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Credential not found",
        )
    return metadata


@router.post(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def create_credential(
    tenant_id: str,
    provider: str,
    body: Dict[str, Any],
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
) -> Dict[str, Any]:
    """Create a connector credential for the trusted tenant.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. The credential is encrypted at rest; the response
    contains only safe metadata.

    ``scope=act`` stores the credential Arc uses to ACT on the outside
    world (ADR-013). It is a separate row from the read credential and
    creating one never replaces the other -- at Slack, for example, the
    act token carries ``chat:write`` and the read token does not.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    credential_value = body.get("credential")
    if (
        not isinstance(credential_value, str)
        or not credential_value
        or not credential_value.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="credential must be a non-empty string",
        )
    if len(credential_value) > MAX_CREDENTIAL_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Credential exceeds maximum length",
        )
    credential_scope = _credential_scope(scope)

    try:
        result = await credential_service.create_credential(
            context, provider_enum, credential_value, credential_scope
        )
        if credential_scope is CredentialScope.READ:
            await connector_service.resume_provider(context, provider_enum)
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    return result


@router.put(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def rotate_credential(
    tenant_id: str,
    provider: str,
    body: Dict[str, Any],
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
    connector_service: ConnectorService = Depends(lambda: app_context.connector_service),
) -> Dict[str, Any]:
    """Rotate a connector credential for the trusted tenant.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. The old credential is replaced; the response
    contains only safe metadata.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    credential_value = body.get("credential")
    if (
        not isinstance(credential_value, str)
        or not credential_value
        or not credential_value.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="credential must be a non-empty string",
        )
    if len(credential_value) > MAX_CREDENTIAL_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Credential exceeds maximum length",
        )
    credential_scope = _credential_scope(scope)

    try:
        result = await credential_service.rotate_credential(
            context, provider_enum, credential_value, credential_scope
        )
        if credential_scope is CredentialScope.READ:
            await connector_service.resume_provider(context, provider_enum)
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )

    return result


@router.delete(
    "/tenants/{tenant_id}/connectors/credentials/{provider}",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def delete_credential(
    tenant_id: str,
    provider: str,
    scope: str = Query(default=CredentialScope.READ.value),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> None:
    """Delete a connector credential for the trusted tenant.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. An audit event is recorded.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    try:
        await credential_service.delete_credential(context, provider_enum, _credential_scope(scope))
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )


@router.get(
    "/tenants/{tenant_id}/connectors/credentials/{provider}/audit",
    responses=AUTHENTICATED_ERROR_RESPONSES,
)
async def list_credential_audit(
    tenant_id: str,
    provider: str,
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    context: TenantContext = Depends(require_tenant_permission(CONNECTOR_MANAGE_CREDENTIALS)),
    credential_service: ConnectorCredentialService = Depends(_get_credential_service_or_503),
) -> Dict[str, Any]:
    """List credential audit records for a tenant/provider.

    Protected: requires ``connector:manage_credentials`` and a trusted
    tenant context. Audit records contain only safe metadata.
    """
    _require_path_tenant_matches_context(tenant_id, context)

    try:
        provider_enum = ConnectorProvider(provider)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid connector provider",
        )

    params = PaginationParams.from_query(limit, offset)
    records, total = await credential_service.list_audit_paginated(
        context, params.limit, params.offset, provider_enum
    )
    return paginate(
        [
            {
                "id": record.id,
                "tenant_id": record.tenant_id,
                "provider": record.provider,
                "operation": record.operation,
                "actor_user_id": record.actor_user_id,
                "key_version": record.key_version,
                "created_at": record.created_at.isoformat(),
            }
            for record in records
        ],
        total,
        params,
    )
