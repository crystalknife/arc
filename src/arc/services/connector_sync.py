"""Connector synchronization: read a provider page by page into the Company Brain.

    provider adapter -> KnowledgeService (PII guard) -> note the records -> save the cursor

- The cursor moves only after the records of its page are stored. A crash in between reads the
  page again, and a record that did not change costs nothing.
- A job reads a bounded number of pages, then the next job continues.
- A record that cannot be stored is noted and the sync goes on. ARC reads the whole source again
  after 1 hour, then 2, 4 and so on until it is stored, because no provider gives us one record by
  its id. shortcut: a full read per retry, keep the cursor of the failed page if sources get large.
- If nothing on a page can be stored, the fault is probably ours (embeddings down), so the page is
  tried again. The last attempt notes its records and moves past it, so it blocks nothing for ever.
- After a read from the beginning, a record that was not met is gone at the source. That read
  happens once a week, because not every provider reports what was deleted.

Failures carry a category and never provider text, content or a token.
"""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from arc.domain.models import (
    ConnectorConfig,
    ConnectorProvider,
    ConnectorStatus,
    ConnectorSyncRecord,
    ConnectorSyncStatus,
    KnowledgeSource,
    TenantContext,
)
from arc.repositories import ConnectorRepository, ConnectorSyncRepository
from arc.services.connector_credentials import ConnectorCredentialService, call_provider
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderError,
    ProviderFetchResult,
    ProviderRateLimitError,
    ProviderReconnectError,
    ProviderResponseError,
    ProviderTransportError,
    ProviderValidationError,
    build_connector_external_id,
    build_connector_provenance,
)
from arc.services.connector_providers.registry import ProviderRegistry
from arc.services.connector_providers.settings import ConnectorCredentialStore
from arc.services.embeddings import EmbeddingError
from arc.services.knowledge import KnowledgeService
from arc.services.llm import AiQuotaError
from arc.services.pii import PiiGuardError

logger = logging.getLogger("arc.connector_sync")


PAGES_PER_JOB = 10
# Slack, GitHub and Linear do not report everything that was deleted or moved.
FULL_READ_EVERY = timedelta(days=7)
# A provider's word on when to come back is taken within these bounds.
_MAX_WAIT = timedelta(days=1)


class ConnectorSyncError(Exception):
    """Controlled failure of a connector synchronization attempt."""

    def __init__(self, message: str, error_kind: str, retry_at: Optional[datetime] = None):
        super().__init__(message)
        self.error_kind = error_kind
        self.retry_at = retry_at
        #: Pages were stored before it failed, so another attempt goes on from there.
        self.progressed = False


@dataclass(frozen=True)
class ConnectorSyncItem:
    """Safe metadata of one fetched record (never raw content)."""

    source_id: str
    title: str
    url: Optional[str] = None


@dataclass(frozen=True)
class ConnectorSyncResult:
    """Safe summary of a successful synchronization."""

    connector_id: str
    provider: ConnectorProvider
    items_fetched: int
    items: List[ConnectorSyncItem] = field(default_factory=list)
    #: There is more to read right now: queue another job.
    more: bool = False


_ERROR_KINDS = {
    ProviderValidationError: "invalid_target",
    ProviderAuthError: "auth_failed",
    ProviderReconnectError: "reconnect_needed",
    ProviderRateLimitError: "rate_limited",
    ProviderTransportError: "transport_error",
    ProviderResponseError: "invalid_provider_response",
}

_INGEST_ERRORS = (
    (PiiGuardError, "pii_guard_failed", "Connector content failed the PII guard"),
    (EmbeddingError, "embedding_failed", "Connector content could not be indexed"),
    (ValueError, "invalid_record", "Connector synchronization failed"),
    (Exception, "ingestion_failed", "Connector synchronization failed"),
)


@dataclass
class _Progress:
    pages: int = 0


def _controlled(exc: Exception) -> ConnectorSyncError:
    """The category of a failure, without the text of the original."""
    now = datetime.now(timezone.utc)
    if isinstance(exc, ConnectorSyncError):
        return exc
    if isinstance(exc, AiQuotaError):
        return ConnectorSyncError(
            "The AI usage limit is used up. Sync again later", "ai_limit_reached", exc.resets_at
        )
    if isinstance(exc, ProviderError):
        retry_at = None
        if isinstance(exc, ProviderRateLimitError) and exc.retry_after is not None:
            wait = min(max(exc.retry_after, 1), _MAX_WAIT.total_seconds())
            retry_at = now + timedelta(seconds=wait)
        return ConnectorSyncError(
            "Connector synchronization failed",
            _ERROR_KINDS.get(type(exc), "provider_error"),
            retry_at,
        )
    kind, message = next(
        (kind, text) for error_type, kind, text in _INGEST_ERRORS if isinstance(exc, error_type)
    )
    return ConnectorSyncError(message, kind)


class ConnectorSyncService:
    """Controlled connector synchronization (ADR-002)."""

    def __init__(
        self,
        connector_repo: ConnectorRepository,
        sync_repo: ConnectorSyncRepository,
        registry: ProviderRegistry,
        credential_store: ConnectorCredentialStore,
        knowledge_service: KnowledgeService,
        connector_credential_service: Optional[ConnectorCredentialService] = None,
        capability_service=None,
    ):
        self.connector_repo = connector_repo
        self.sync_repo = sync_repo
        self.registry = registry
        self.credential_store = credential_store
        self.knowledge_service = knowledge_service
        self._credential_service = connector_credential_service
        self.capability_service = capability_service

    async def status(self, context: TenantContext, connector_ids: List[str]) -> dict:
        return await self.sync_repo.status_by_connector(context.tenant_id, connector_ids)

    async def find(self, context: TenantContext, connector_id: str):
        """Return the connector if this tenant may sync it, without contacting anyone."""
        # Platform capability gate: connector_sync must be enabled for
        # this tenant. Checked early to fail fast before any DB access.
        if self.capability_service is not None:
            if not await self.capability_service.is_enabled(context.tenant_id, "connector_sync"):
                raise ConnectorSyncError(
                    "Connector sync is not enabled for this tenant", "capability_disabled"
                )

        return await self.connector_repo.get_by_id(connector_id, context.tenant_id)

    async def sync(
        self, context: TenantContext, connector_id: str, last_attempt: bool = True
    ) -> ConnectorSyncResult:
        """Read what is new in one connector of this tenant, up to ``PAGES_PER_JOB`` pages.

        Any controlled failure is recorded and raised as ``ConnectorSyncError``. ``NotFoundError``
        passes through, so the API can answer 404. ``last_attempt`` False means the caller will
        try again soon.
        """
        config = await self.find(context, connector_id)
        items: List[ConnectorSyncItem] = []
        progress = _Progress()
        try:
            more = await self._read(context, config, last_attempt, items, progress)
        except Exception as exc:
            error = _controlled(exc)
            error.progressed = progress.pages > 0
            await self._record_failure(context, config, error.error_kind)
            raise error from exc
        await self._record_success(context, config, len(items))
        return ConnectorSyncResult(
            connector_id=config.id,
            provider=config.provider,
            items_fetched=len(items),
            items=items,
            more=more,
        )

    async def _read(
        self,
        context: TenantContext,
        config: ConnectorConfig,
        last_attempt: bool,
        items: List[ConnectorSyncItem],
        progress: "_Progress",
    ) -> bool:
        """Store pages and move the cursor. True when there is more to read."""
        if config.status is not ConnectorStatus.ACTIVE:
            raise ConnectorSyncError("This connector is switched off", "connector_off")
        adapter = self.registry.get(config.provider)
        if adapter is None:
            raise ConnectorSyncError("Connector provider is not supported", "unsupported_provider")

        cursor = config.sync_cursor
        from_beginning = config.read_started_at is not None
        last_full = config.last_full_read_at
        if not from_beginning and (
            cursor is None
            or (last_full is not None and datetime.now(timezone.utc) - last_full > FULL_READ_EVERY)
            or await self.sync_repo.retry_due(context.tenant_id, config.id)
        ):
            await self.connector_repo.start_over(config.id, context.tenant_id)
            cursor, from_beginning = None, True

        for _ in range(PAGES_PER_JOB):
            try:
                page = await call_provider(
                    lambda rejected: self._credential(context, config, rejected),
                    lambda credential, at=cursor: adapter.fetch(credential, config.target, at),
                )
            except ProviderCursorExpired as exc:
                await self.connector_repo.start_over(config.id, context.tenant_id)
                if from_beginning:
                    # It expired during the same long read before: back off instead of looping.
                    raise ConnectorSyncError(
                        "Connector synchronization failed", "cursor_expired"
                    ) from exc
                cursor, from_beginning = None, True
                continue
            if page.has_more and page.cursor == cursor:
                raise ProviderResponseError("The provider repeats the same page")

            blocked = await self._store_page(context, config, page, last_attempt)
            if not await self.connector_repo.save_cursor(
                config.id, context.tenant_id, cursor, page.cursor
            ):
                return True  # connected again meanwhile: the next job starts with the new account
            if blocked is not None:
                raise blocked
            items.extend(
                ConnectorSyncItem(source_id=record.source_id, title=record.title, url=record.url)
                for record in page.records
            )
            cursor = page.cursor
            progress.pages += 1
            if not page.has_more:
                # Without a cursor the adapter does not promise that this was everything.
                if from_beginning and cursor is not None:
                    for source_id in await self.sync_repo.unseen(context.tenant_id, config.id):
                        await self._remove_record(context, config, source_id)
                await self.connector_repo.sync_finished(config.id, context.tenant_id)
                return False
        return True

    async def _credential(
        self, context: TenantContext, config: ConnectorConfig, rejected: Optional[str]
    ) -> ProviderCredential:
        """The stored credential, else the one from the environment (development)."""
        if self._credential_service is not None:
            try:
                credential = await self._credential_service.provider_credential(
                    context.tenant_id, config.provider, rejected=rejected
                )
            except ProviderError:
                raise
            except Exception as exc:
                # Infrastructure failure, never to be mistaken for "not configured".
                raise ConnectorSyncError(
                    "Connector credential resolution failed", "credential_resolution_failed"
                ) from exc
            if credential is not None:
                return credential
        token = self.credential_store.get(context.tenant_id, config.provider)
        if token is None:
            raise ConnectorSyncError(
                "Connector credentials are not configured", "missing_credential"
            )
        return ProviderCredential(provider=config.provider, token=token)

    async def _store_page(
        self,
        context: TenantContext,
        config: ConnectorConfig,
        page: ProviderFetchResult,
        last_attempt: bool,
    ) -> Optional[Exception]:
        """Store the records of one page. Returns the error when none could be stored."""
        failed: dict[str, bool] = {}
        errors: List[Exception] = []
        for record in page.records:
            try:
                await self._ingest_record(context, config, record)
                failed[record.source_id] = False
            except AiQuotaError:
                raise  # it would stop every record: the page is read again after the reset
            except Exception as exc:
                # One bad record must not lose the others. Type only: messages may quote content.
                logger.warning(
                    "connector_record_failed connector=%s error=%s", config.id, type(exc).__name__
                )
                failed[record.source_id] = True
                errors.append(exc)
        # A ValueError is about the record itself. Anything else on every record is about us.
        blocked = (
            errors[0]
            if errors
            and len(errors) == len(page.records)
            and not any(isinstance(error, ValueError) for error in errors)
            else None
        )
        if blocked is not None and not last_attempt:
            raise blocked
        if failed:
            await self.sync_repo.note_records(context.tenant_id, config.id, failed)
        for source_id in page.deleted:
            await self._remove_record(context, config, source_id)
        return blocked

    async def _remove_record(
        self, context: TenantContext, config: ConnectorConfig, source_id: str
    ) -> None:
        """Remove what one record became, unless another connector still brings it in."""
        if not await self.sync_repo.held_elsewhere(context.tenant_id, config.id, source_id):
            await self.knowledge_service.delete_by_external_id(
                context,
                KnowledgeSource.INTERNAL_KNOWLEDGE,
                build_connector_external_id(config.provider, source_id),
            )
        await self.sync_repo.forget_record(context.tenant_id, config.id, source_id)

    async def remove_connector(
        self, context: TenantContext, connector_id: str, keep_documents: bool
    ) -> None:
        """Delete a connector and, unless they are kept, the documents only it brought in.

        shortcut: documents synced before connectors kept a list of their records stay until the
        connector has read its source once more.
        """
        config = await self.connector_repo.get_by_id(connector_id, context.tenant_id)
        if not keep_documents:
            for source_id in await self.sync_repo.source_ids(context.tenant_id, config.id):
                await self._remove_record(context, config, source_id)
        await self.connector_repo.delete(config.id, context.tenant_id)

    async def gave_up(self, context: TenantContext, connector_id: str, error_kind: str) -> None:
        """Plan the next sync after a job failed for good."""
        config = await self.connector_repo.get_by_id(connector_id, context.tenant_id)
        # A single rejection can be a hiccup or one closed channel; three in a row are not.
        stop = error_kind in ("missing_credential", "reconnect_needed") or (
            error_kind == "auth_failed" and config.failed_syncs >= 2
        )
        await self.connector_repo.sync_gave_up(
            config.id, context.tenant_id, error_kind if stop else None
        )

    async def _ingest_record(self, context: TenantContext, config, record) -> None:
        await self.knowledge_service.ingest_document(
            context,
            source=KnowledgeSource.INTERNAL_KNOWLEDGE,
            # Source metadata contract (Issue #326): grammar helpers
            # pin the frozen `connector:{provider}:{source_id}` /
            # `{provider}:{source_id}` shapes. Byte-stable by test;
            # never enrich here (provenance is write-once, the
            # external_id is ADR-003 identity).
            provenance=build_connector_provenance(config.provider, record.source_id),
            content=record.content,
            # ADR-003 logical identity: repeated syncs of one source
            # record resolve to ONE tenant-scoped document instead of
            # duplicating it. The provider prefix keeps identities of
            # different providers distinct within a tenant.
            external_id=build_connector_external_id(config.provider, record.source_id),
        )
        if record.legacy_source_id:
            # Only after the replacement exists, so a failed ingest never hides the old copy.
            await self.knowledge_service.archive_superseded(
                context,
                source=KnowledgeSource.INTERNAL_KNOWLEDGE,
                provenance=build_connector_provenance(config.provider, record.legacy_source_id),
                external_id=build_connector_external_id(config.provider, record.legacy_source_id),
            )

    async def _record_success(
        self,
        context: TenantContext,
        config,
        items_fetched: int,
    ) -> None:
        await self.sync_repo.create_record(
            ConnectorSyncRecord(
                id=str(uuid.uuid4()),
                tenant_id=context.tenant_id,
                connector_id=config.id,
                provider=config.provider,
                status=ConnectorSyncStatus.SUCCESS,
                items_fetched=items_fetched,
                created_at=datetime.now(timezone.utc),
            )
        )

    async def _record_failure(
        self,
        context: TenantContext,
        config,
        error_kind: str,
    ) -> None:
        await self.sync_repo.create_record(
            ConnectorSyncRecord(
                id=str(uuid.uuid4()),
                tenant_id=context.tenant_id,
                connector_id=config.id,
                provider=config.provider,
                status=ConnectorSyncStatus.FAILED,
                error_kind=error_kind,
                created_at=datetime.now(timezone.utc),
            )
        )
