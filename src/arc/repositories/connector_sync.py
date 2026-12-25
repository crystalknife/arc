"""PostgreSQL implementation of the ConnectorSyncRepository contract.

Follows the same conventions as ``arc.repositories.connectors``: the
repository receives an ``ArcDatabase`` instance and issues raw SQL via
asyncpg. Every query includes a ``tenant_id`` condition so that
cross-tenant access is impossible at the SQL level. Records store only
safe summaries (item counts and generic error kinds); credentials and
raw external payloads never reach this repository.
"""

from contextlib import asynccontextmanager
from typing import AsyncGenerator, Dict, List

from arc.db.connection import ArcDatabase
from arc.domain.models import (
    ConnectorProvider,
    ConnectorSyncRecord,
    ConnectorSyncStatus,
)
from arc.repositories import DEFAULT_LIST_LIMIT


class PostgreSQLConnectorSyncRepository:
    """PostgreSQL implementation of the ConnectorSyncRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create_record(self, record: ConnectorSyncRecord) -> ConnectorSyncRecord:
        """Persist a connector synchronization record."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO connector_sync_records
                    (id, tenant_id, connector_id, provider, status,
                     items_fetched, error_kind, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                record.id,
                record.tenant_id,
                record.connector_id,
                record.provider.value,
                record.status.value,
                record.items_fetched,
                record.error_kind,
                record.created_at,
            )
            return record

    async def list_for_tenant(
        self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[ConnectorSyncRecord]:
        """List all connector synchronization records for a tenant."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, tenant_id, connector_id, provider, status,
                       items_fetched, error_kind, created_at
                FROM connector_sync_records
                WHERE tenant_id = $1
                ORDER BY created_at DESC, id ASC
                LIMIT $2
                """,
                tenant_id,
                limit,
            )
            return [
                ConnectorSyncRecord(
                    id=row["id"],
                    tenant_id=row["tenant_id"],
                    connector_id=row["connector_id"],
                    provider=ConnectorProvider(row["provider"]),
                    status=ConnectorSyncStatus(row["status"]),
                    items_fetched=row["items_fetched"],
                    error_kind=row["error_kind"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]

    @asynccontextmanager
    async def only_one(self, connector_id: str) -> AsyncGenerator[None, None]:
        """Hold a connector for one job: an older copy must never overwrite a newer one."""
        async with self.db._connection_pool.acquire() as conn:
            key = f"connector:{connector_id}"
            await conn.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", key)
            try:
                yield
            finally:
                await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)

    async def note_records(
        self, tenant_id: str, connector_id: str, failed_by_source_id: Dict[str, bool]
    ) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO connector_records AS r
                    (connector_id, tenant_id, source_id, seen_at, failures)
                SELECT $1, $2, source_id, clock_timestamp(), failed::int
                FROM unnest($3::text[], $4::boolean[]) AS seen(source_id, failed)
                ON CONFLICT (connector_id, source_id) DO UPDATE SET seen_at = EXCLUDED.seen_at,
                    failures = CASE EXCLUDED.failures WHEN 0 THEN 0 ELSE r.failures + 1 END
                """,
                connector_id,
                tenant_id,
                list(failed_by_source_id),
                list(failed_by_source_id.values()),
            )

    async def retry_due(self, tenant_id: str, connector_id: str) -> bool:
        """After 1 hour, then 2, 4 and so on, up to about 10 days between attempts."""
        async with self.db._connection_pool.acquire() as conn:
            return await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM connector_records
                    WHERE tenant_id = $1 AND connector_id = $2 AND failures > 0
                      AND seen_at + INTERVAL '1 hour' * 2 ^ LEAST(failures - 1, 8) <= now())
                """,
                tenant_id,
                connector_id,
            )

    async def unseen(self, tenant_id: str, connector_id: str) -> List[str]:
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT r.source_id FROM connector_records r
                JOIN connector_configs c ON c.id = r.connector_id AND c.tenant_id = $1
                WHERE r.tenant_id = $1 AND r.connector_id = $2 AND r.seen_at < c.read_started_at
                """,
                tenant_id,
                connector_id,
            )
        return [row["source_id"] for row in rows]

    async def source_ids(self, tenant_id: str, connector_id: str) -> List[str]:
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT source_id FROM connector_records "
                "WHERE tenant_id = $1 AND connector_id = $2",
                tenant_id,
                connector_id,
            )
        return [row["source_id"] for row in rows]

    async def held_elsewhere(self, tenant_id: str, connector_id: str, source_id: str) -> bool:
        """A connector that is being deleted does not count, or two of them would leave it."""
        async with self.db._connection_pool.acquire() as conn:
            return await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM connector_records r
                    JOIN connector_configs other
                      ON other.id = r.connector_id AND other.status = 'active'
                    JOIN connector_configs mine
                      ON mine.id = $2 AND mine.provider = other.provider
                    WHERE r.tenant_id = $1 AND other.tenant_id = $1 AND mine.tenant_id = $1
                      AND r.connector_id <> $2 AND r.source_id = $3)
                """,
                tenant_id,
                connector_id,
                source_id,
            )

    async def forget_record(self, tenant_id: str, connector_id: str, source_id: str) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                "DELETE FROM connector_records "
                "WHERE tenant_id = $1 AND connector_id = $2 AND source_id = $3",
                tenant_id,
                connector_id,
                source_id,
            )

    async def status_by_connector(
        self, tenant_id: str, connector_ids: List[str]
    ) -> Dict[str, dict]:
        """Whether each connector is syncing, when it last worked and why it last failed."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT c.id,
                    -- One that waits for a rate limit or a retry is not running.
                    EXISTS (SELECT 1 FROM jobs j WHERE j.tenant_id = $1
                            AND j.unique_key = 'connector.sync:' || c.id
                            AND (j.status = 'running' OR j.status = 'queued'
                                 AND j.run_at <= now() + INTERVAL '5 seconds')) AS running,
                    (SELECT min(j.run_at) FROM jobs j WHERE j.tenant_id = $1
                       AND j.unique_key = 'connector.sync:' || c.id
                       AND j.status = 'queued') AS queued_for,
                    EXISTS (SELECT 1 FROM jobs j WHERE j.tenant_id = $1
                            AND j.unique_key = 'connector.delete:' || c.id
                            AND j.status IN ('queued', 'running')) AS removing,
                    (SELECT count(*) FROM connector_records r WHERE r.tenant_id = $1
                       AND r.connector_id = c.id AND r.failures > 0) AS failed_records,
                    (SELECT max(r.created_at) FROM connector_sync_records r
                     WHERE r.tenant_id = $1 AND r.connector_id = c.id
                       AND r.status = 'success') AS last_success_at,
                    (SELECT r.error_kind FROM connector_sync_records r
                     WHERE r.tenant_id = $1 AND r.connector_id = c.id
                     ORDER BY r.created_at DESC LIMIT 1) AS error_kind
                FROM unnest($2::varchar[]) AS c(id)
                """,
                tenant_id,
                connector_ids,
            )
            return {row["id"]: dict(row) for row in rows}
