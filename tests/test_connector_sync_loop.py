"""The sync loop against a real database, with a provider that follows a script."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from arc.db.connection import NotFoundError
from arc.domain.models import (
    ConnectorConfig,
    ConnectorProvider,
    CredentialScope,
    Tenant,
    TenantContext,
    UserRole,
)
from arc.repositories.connector_sync import PostgreSQLConnectorSyncRepository
from arc.repositories.connectors import PostgreSQLConnectorRepository
from arc.repositories.jobs import PostgreSQLJobRepository
from arc.repositories.knowledge import PostgreSQLKnowledgeRepository
from arc.repositories.retrieval import PostgreSQLKnowledgeChunkRepository
from arc.repositories.tenancy import PostgreSQLTenantRepository
from arc.services.connector_providers import ProviderRegistry
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderFetchResult,
    ProviderRateLimitError,
    ProviderReconnectError,
    ProviderRecord,
)
from arc.services.connector_providers.settings import ConnectorCredentialStore
from arc.services.connector_sync import ConnectorSyncError, ConnectorSyncService
from arc.services.domain import SCHEDULE_ACTOR, TenantContextService
from arc.services.embeddings import DeterministicEmbeddingProvider, EmbeddingError
from arc.services.job_handlers import (
    connector_delete_handler,
    connector_schedule_handler,
    connector_sync_handler,
)
from arc.services.jobs import DoNotRetry, JobError, JobService
from arc.services.knowledge import KnowledgeService
from arc.services.retrieval import RetrievalService

pytestmark = pytest.mark.asyncio


class _Guard:
    def sanitize(self, text):
        return type("Clean", (), {"sanitized_text": text})()


class _Embedder(DeterministicEmbeddingProvider):
    """Fails on every text that contains one of ``broken``."""

    broken: set = set()

    def embed_many(self, texts):
        if any(word in text for word in self.broken for text in texts):
            raise EmbeddingError("down")
        return super().embed_many(texts)


def _record(number, text=None):
    return ProviderRecord(
        source_id=f"r{number}", title=f"t{number}", content=text or f"content number {number}"
    )


def _page(*numbers, cursor="end", more=False, deleted=()):
    return ProviderFetchResult(
        provider=ConnectorProvider.GITHUB,
        records=[_record(n) if isinstance(n, int) else n for n in numbers],
        cursor=cursor,
        has_more=more,
        deleted=deleted,
    )


class _Provider:
    """Answers each cursor with a page or an error, and remembers what it was asked."""

    provider = ConnectorProvider.GITHUB

    def __init__(self, pages):
        self.pages = pages
        self.asked = []

    async def fetch(self, credential, target, cursor=None, limit=100):
        self.asked.append(cursor)
        answer = self.pages[cursor]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class _World:
    def __init__(self, db, tenant):
        self.tenant = tenant
        self.context = TenantContext(
            tenant_id=tenant.id, tenant_name="Acme", user_id="u", role=UserRole.OWNER
        )
        self.db = db
        self.connectors = PostgreSQLConnectorRepository(db)
        self.syncs = PostgreSQLConnectorSyncRepository(db)
        self.documents = PostgreSQLKnowledgeRepository(db)
        self.jobs = JobService(PostgreSQLJobRepository(db))
        self.tenants = TenantContextService(None, PostgreSQLTenantRepository(db), None)
        self.embedder = _Embedder()
        self.embedder.broken = set()
        self.knowledge = KnowledgeService(
            self.documents,
            pii_guard=_Guard(),
            indexer=RetrievalService(
                PostgreSQLKnowledgeChunkRepository(db), embedding_provider=self.embedder
            ),
        )

    async def connector(self, name="c"):
        return await self.connectors.create(
            ConnectorConfig(
                id=f"loop-{uuid.uuid4().hex}",
                tenant_id=self.tenant.id,
                provider=ConnectorProvider.GITHUB,
                name=name,
                target="acme/one",
            )
        )

    def service(self, pages):
        self.provider = pages if isinstance(pages, _Provider) else _Provider(pages)
        return ConnectorSyncService(
            connector_repo=self.connectors,
            sync_repo=self.syncs,
            registry=ProviderRegistry({ConnectorProvider.GITHUB: self.provider}),
            credential_store=ConnectorCredentialStore(
                raw=json.dumps({self.tenant.id: {"github": "dev-token"}})
            ),
            knowledge_service=self.knowledge,
        )

    async def stored(self):
        documents = await self.documents.list_for_tenant(self.tenant.id)
        return sorted(d.external_id.split(":")[1] for d in documents)

    async def config(self, connector):
        return await self.connectors.get_by_id(connector.id, self.tenant.id)

    async def sql(self, statement, *values):
        async with self.db._connection_pool.acquire() as conn:
            return await conn.fetch(statement, *values)

    def job(self, connector, attempts=1, **payload):
        return SimpleNamespace(
            tenant_id=self.tenant.id,
            payload={"connector_id": connector.id, **payload},
            attempts=attempts,
            max_attempts=5,
            created_by=None,
        )

    async def queued(self):
        return await self.sql(
            "SELECT * FROM jobs WHERE tenant_id = $1 AND status = 'queued'", self.tenant.id
        )


@pytest.fixture
async def world(db):
    tenants = PostgreSQLTenantRepository(db)
    tenant = await tenants.create(Tenant(id=f"loop-{uuid.uuid4().hex[:10]}", name="Loop"))
    yield _World(db, tenant)
    await tenants.delete(tenant.id)


async def test_reads_every_page_and_goes_on_from_the_cursor_next_time(world):
    connector = await world.connector()
    service = world.service({None: _page(1, cursor="a", more=True), "a": _page(2, cursor="b")})
    result = await service.sync(world.context, connector.id)
    assert (result.items_fetched, result.more) == (2, False)
    assert (await world.config(connector)).sync_cursor == "b"

    service = world.service({"b": _page(3, cursor="c")})
    await service.sync(world.context, connector.id)
    assert world.provider.asked == ["b"]
    assert await world.stored() == ["r1", "r2", "r3"]


async def test_a_long_source_continues_in_a_new_job(world):
    connector = await world.connector()
    pages = {None: _page(0, cursor="1", more=True)}
    pages |= {str(n): _page(n, cursor=str(n + 1), more=n < 11) for n in range(1, 12)}
    service = world.service(pages)
    handle = connector_sync_handler(world.tenants, service, world.jobs)
    await handle(world.job(connector))
    assert (await world.config(connector)).sync_cursor == "10"
    (waiting,) = await world.queued()
    assert waiting["unique_key"] == f"connector.sync:{connector.id}"
    await handle(world.job(connector))
    assert len(await world.stored()) == 12


async def test_a_crash_before_the_cursor_loses_and_duplicates_nothing(world, monkeypatch):
    connector = await world.connector()
    service = world.service({None: _page(1, 2, cursor="a", more=True), "a": _page(3)})

    async def crash(*args):
        raise RuntimeError("power cut")

    monkeypatch.setattr(service.connector_repo, "save_cursor", crash)
    with pytest.raises(ConnectorSyncError):
        await service.sync(world.context, connector.id)
    monkeypatch.undo()
    assert (await world.config(connector)).sync_cursor is None

    await service.sync(world.context, connector.id)
    assert world.provider.asked == [None, None, "a"]
    assert await world.stored() == ["r1", "r2", "r3"]
    versions = await world.sql(
        "SELECT version FROM knowledge_documents WHERE tenant_id = $1", world.tenant.id
    )
    assert {row["version"] for row in versions} == {1}


async def test_an_expired_cursor_starts_over_and_finds_what_was_deleted(world):
    connector = await world.connector()
    await world.service({None: _page(1, 2)}).sync(world.context, connector.id)
    service = world.service({"end": ProviderCursorExpired("old"), None: _page(2, 3, cursor="x")})
    await service.sync(world.context, connector.id)
    assert await world.stored() == ["r2", "r3"]
    assert (await world.config(connector)).sync_cursor == "x"


async def test_a_weekly_full_read_finds_what_the_provider_did_not_report(world):
    connector = await world.connector()
    await world.service({None: _page(1, 2)}).sync(world.context, connector.id)
    pages = {"end": _page(), None: _page(2)}

    await world.service(pages).sync(world.context, connector.id)
    assert world.provider.asked == ["end"]
    assert await world.stored() == ["r1", "r2"]

    await world.sql(
        "UPDATE connector_configs SET last_full_read_at = now() - INTERVAL '8 days' "
        "WHERE id = $1 RETURNING id",
        connector.id,
    )
    await world.service(pages).sync(world.context, connector.id)
    assert await world.stored() == ["r2"]
    # The week starts again.
    await world.service(pages).sync(world.context, connector.id)
    assert world.provider.asked == ["end"]


async def test_a_deleted_record_disappears_from_search(world):
    connector = await world.connector()
    await world.service({None: _page(1, 2)}).sync(world.context, connector.id)
    assert "r1" in str(await world.knowledge.indexer.search(world.context, "content number 1"))
    await world.service({"end": _page(deleted=("r1", "never-seen"))}).sync(
        world.context, connector.id
    )
    assert await world.stored() == ["r2"]
    assert "r1" not in str(await world.knowledge.indexer.search(world.context, "content number 1"))


async def test_a_record_of_two_connectors_stays_until_both_lose_it(world):
    first, second = await world.connector("a"), await world.connector("b")
    for connector in (first, second):
        await world.service({None: _page(1)}).sync(world.context, connector.id)
    gone = {"end": _page(deleted=("r1",))}
    await world.service(gone).sync(world.context, first.id)
    assert await world.stored() == ["r1"]
    await world.service(gone).sync(world.context, second.id)
    assert await world.stored() == []


async def test_a_failing_record_is_tried_again_and_blocks_nothing(world):
    connector = await world.connector()
    world.embedder.broken = {"number 2"}
    await world.service({None: _page(1, 2, 3)}).sync(world.context, connector.id)
    assert await world.stored() == ["r1", "r3"]
    state = (await world.syncs.status_by_connector(world.tenant.id, [connector.id]))[connector.id]
    assert state["failed_records"] == 1

    # Too early for another attempt: only what is new is read.
    service = world.service({"end": _page(4)})
    await service.sync(world.context, connector.id)
    assert world.provider.asked == ["end"]

    await world.sql(
        "UPDATE connector_records SET seen_at = now() - INTERVAL '61 minutes' "
        "WHERE connector_id = $1 AND failures > 0",
        connector.id,
    )
    world.embedder.broken = set()
    await world.service({None: _page(1, 2, 3, 4)}).sync(world.context, connector.id)
    assert await world.stored() == ["r1", "r2", "r3", "r4"]
    assert not await world.syncs.retry_due(world.tenant.id, connector.id)


async def test_a_page_that_fails_as_a_whole_is_read_again_then_passed(world):
    connector = await world.connector()
    world.embedder.broken = {"content"}
    service = world.service({None: _page(1, 2)})
    with pytest.raises(ConnectorSyncError):
        await service.sync(world.context, connector.id, last_attempt=False)
    assert (await world.config(connector)).sync_cursor is None
    with pytest.raises(ConnectorSyncError) as failure:
        await service.sync(world.context, connector.id, last_attempt=True)
    assert failure.value.error_kind == "embedding_failed"
    assert (await world.config(connector)).sync_cursor == "end"


async def test_connecting_again_during_a_sync_wins_over_its_cursor(world):
    connector = await world.connector()
    await world.service({None: _page(1, cursor="old")}).sync(world.context, connector.id)

    class Slow(_Provider):
        async def fetch(self, *args, **kwargs):
            await world.connectors.resume_provider(world.tenant.id, "github")
            return await super().fetch(*args, **kwargs)

    result = await world.service(Slow({"old": _page(2, cursor="new")})).sync(
        world.context, connector.id
    )
    assert result.more
    assert (await world.config(connector)).sync_cursor is None


async def test_a_rate_limit_postpones_the_job(world):
    connector = await world.connector()
    limit = ProviderRateLimitError("slow down", retry_after=900)
    soon = datetime.now(timezone.utc) + timedelta(seconds=890)

    handle = connector_sync_handler(world.tenants, world.service({None: limit}), world.jobs)
    with pytest.raises(JobError) as postponed:
        await handle(world.job(connector))
    assert postponed.value.retry_at > soon

    # After some pages the rest is a new job, so a long source never runs out of attempts.
    service = world.service({None: _page(1, cursor="a", more=True), "a": limit})
    await connector_sync_handler(world.tenants, service, world.jobs)(world.job(connector))
    (waiting,) = await world.queued()
    assert waiting["run_at"] > soon and waiting["attempts"] == 0
    state = (await world.syncs.status_by_connector(world.tenant.id, [connector.id]))[connector.id]
    assert state["running"] is False and state["queued_for"] == waiting["run_at"]


async def test_the_schedule_queues_what_is_due_for_the_company(world):
    due, later, off, stopped = [await world.connector(name) for name in "abcd"]
    await world.sql(
        "UPDATE connector_configs SET next_sync_at = now() - INTERVAL '1 minute' "
        "WHERE tenant_id = $1 AND id <> $2",
        world.tenant.id,
        later.id,
    )
    await world.sql("UPDATE connector_configs SET sync_minutes = 0 WHERE id = $1", off.id)
    await world.connectors.sync_gave_up(stopped.id, world.tenant.id, "reconnect_needed")
    await world.sql(
        "UPDATE connector_configs SET next_sync_at = now() - INTERVAL '1 minute' WHERE id = $1",
        stopped.id,
    )

    schedule = connector_schedule_handler(world.connectors, world.jobs)
    await schedule(None)
    await schedule(None)
    (job,) = await world.queued()
    assert json.loads(job["payload"]) == {"connector_id": due.id}
    assert job["created_by"] is None

    service = world.service({None: _page(1)})
    seen = []
    ingest = world.knowledge.ingest_document

    async def spy(context, **kwargs):
        seen.append(context.user_id)
        return await ingest(context, **kwargs)

    world.knowledge.ingest_document = spy
    await connector_sync_handler(world.tenants, service, world.jobs)(world.job(due))
    assert seen == [SCHEDULE_ACTOR]
    ahead = (await world.config(due)).next_sync_at - datetime.now(timezone.utc)
    assert timedelta(minutes=59) < ahead <= timedelta(minutes=60)


async def test_failures_back_off_and_lost_access_stops_the_schedule(world):
    connector = await world.connector()

    async def fail(error):
        handle = connector_sync_handler(world.tenants, world.service({None: error}), world.jobs)
        with pytest.raises(DoNotRetry):
            await handle(world.job(connector, attempts=5))
        return await world.config(connector)

    waits = []
    for _ in range(3):
        config = await fail(ProviderAuthError("no"))
        waits.append(round((config.next_sync_at - datetime.now(timezone.utc)).total_seconds() / 60))
    assert waits == [120, 240, 480]
    assert config.stopped_reason == "auth_failed"

    await world.connectors.resume_provider(world.tenant.id, "github")
    config = await world.config(connector)
    assert (config.stopped_reason, config.failed_syncs) == (None, 0)
    assert (await fail(ProviderReconnectError("gone"))).stopped_reason == "reconnect_needed"


async def test_deleting_a_connector_takes_its_documents_or_leaves_them(world):
    first, second = await world.connector("a"), await world.connector("b")
    await world.service({None: _page(1, 2)}).sync(world.context, first.id)
    service = world.service({None: _page(2, 3)})
    await service.sync(world.context, second.id)
    delete = connector_delete_handler(world.tenants, service)

    await delete(world.job(first, keep_documents=False))
    assert await world.stored() == ["r2", "r3"]
    await delete(world.job(first, keep_documents=False))  # delivered twice
    await delete(world.job(second, keep_documents=True))
    assert await world.stored() == ["r2", "r3"]
    with pytest.raises(NotFoundError):
        await world.config(second)


async def test_another_company_cannot_touch_a_connector(world):
    connector = await world.connector()
    stranger = TenantContext(
        tenant_id="stranger", tenant_name="S", user_id="s", role=UserRole.OWNER
    )
    service = world.service({None: _page(1)})
    with pytest.raises(NotFoundError):
        await service.sync(stranger, connector.id)
    with pytest.raises(NotFoundError):
        await service.remove_connector(stranger, connector.id, keep_documents=False)
    with pytest.raises(NotFoundError):
        await world.connectors.set_schedule(connector.id, "stranger", 0)
    assert await world.connectors.save_cursor(connector.id, "stranger", None, "x") is False
    assert world.provider.asked == []


async def test_a_rejected_token_is_refreshed_and_tried_once_more(world):
    connector = await world.connector()

    class Tokens:
        rejected = []

        async def provider_credential(
            self, tenant_id, provider, scope=CredentialScope.READ, rejected=None
        ):
            self.rejected.append(rejected)
            return ProviderCredential(provider=provider, token="new" if rejected else "old")

    service = world.service({None: [ProviderAuthError("401"), _page(1)]})
    service._credential_service = Tokens()
    await service.sync(world.context, connector.id)
    assert Tokens.rejected == [None, "old"]
    assert await world.stored() == ["r1"]
