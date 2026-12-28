"""PostgreSQL implementation of the ConnectorRepository contract.

Follows the same conventions as ``arc.repositories.tenancy``: the
repository receives an ``ArcDatabase`` instance and issues raw SQL via
asyncpg.  Every query that reads or modifies a connector row includes a
``tenant_id`` condition so that cross-tenant access is impossible at the
SQL level.
"""

from typing import List, Optional

import asyncpg

from arc.db.connection import ArcDatabase, DuplicateKeyError, NotFoundError
from arc.domain.models import ConnectorConfig, ConnectorProvider, ConnectorStatus
from arc.repositories import DEFAULT_LIST_LIMIT

_COLUMNS = (
    "id, tenant_id, provider, name, target, status, created_at, updated_at, sync_cursor, "
    "read_started_at, last_full_read_at, sync_minutes, next_sync_at, failed_syncs, stopped_reason"
)


def _connector(row) -> ConnectorConfig:
    values = dict(row)
    values["provider"] = ConnectorProvider(values["provider"])
    values["status"] = ConnectorStatus(values["status"])
    return ConnectorConfig(**values)


class PostgreSQLConnectorRepository:
    """PostgreSQL implementation of the ConnectorRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create(self, connector: ConnectorConfig) -> ConnectorConfig:
        """Create a new connector configuration."""
        async with self.db.transaction() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO connector_configs
                        (id, tenant_id, provider, name, target, status, created_at, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    """,
                    connector.id,
                    connector.tenant_id,
                    connector.provider.value,
                    connector.name,
                    connector.target,
                    connector.status.value,
                    connector.created_at,
                    connector.updated_at,
                )
                return connector
            except asyncpg.UniqueViolationError as e:
                raise DuplicateKeyError(
                    f"Connector '{connector.name}' already exists for provider "
                    f"'{connector.provider.value}'"
                ) from e
            except Exception as e:
                raise Exception("Failed to create connector") from e

    async def get_by_id(self, connector_id: str, tenant_id: str) -> ConnectorConfig:
        """Get a connector configuration by ID, scoped to a tenant."""
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {_COLUMNS}
                FROM connector_configs
                WHERE id = $1 AND tenant_id = $2
                """,
                connector_id,
                tenant_id,
            )
            if not row:
                raise NotFoundError("Connector not found")
            return _connector(row)

    async def list_for_tenant(
        self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[ConnectorConfig]:
        """List all connector configurations for a tenant."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {_COLUMNS}
                FROM connector_configs
                WHERE tenant_id = $1
                ORDER BY created_at DESC, id ASC
                LIMIT $2
                """,
                tenant_id,
                limit,
            )
            return [_connector(row) for row in rows]

    async def find_active_by_provider_and_target(
        self, tenant_id: str, provider: str, target: str
    ) -> Optional[ConnectorConfig]:
        """Return the tenant's ACTIVE connector for a provider/target, or None.

        Used by the external-action boundary (ADR-013): Arc acts only on a
        destination an administrator already configured as a connector, so
        a model-proposed channel name cannot reach a place nobody chose.

        Matched in SQL rather than by listing and filtering, so the
        predicate cannot be lost as the caller grows.
        """
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {_COLUMNS}
                FROM connector_configs
                WHERE tenant_id = $1 AND provider = $2 AND target = $3 AND status = 'active'
                ORDER BY created_at DESC, id ASC
                LIMIT 1
                """,
                tenant_id,
                provider,
                target,
            )
        if row is None:
            return None
        return _connector(row)

    async def list_for_tenant_paginated(self, tenant_id: str, limit: int, offset: int) -> tuple:
        """List connector configs with LIMIT/OFFSET and total count."""
        async with self.db._connection_pool.acquire() as conn:
            count_row = await conn.fetchrow(
                "SELECT COUNT(*) AS cnt FROM connector_configs WHERE tenant_id = $1",
                tenant_id,
            )
            total = count_row["cnt"]
            rows = await conn.fetch(
                f"""
                SELECT {_COLUMNS}
                FROM connector_configs
                WHERE tenant_id = $1
                ORDER BY created_at DESC, id ASC
                LIMIT $2 OFFSET $3
                """,
                tenant_id,
                limit,
                offset,
            )
            items = [_connector(row) for row in rows]
            return items, total

    async def exists(self, connector_id: str, tenant_id: str) -> bool:
        """Check if a connector configuration exists within a tenant."""
        try:
            await self.get_by_id(connector_id, tenant_id)
            return True
        except NotFoundError:
            return False

    async def delete(self, connector_id: str, tenant_id: str) -> None:
        """Delete a connector configuration, scoped to a tenant."""
        async with self.db.transaction() as conn:
            await conn.execute(
                "DELETE FROM connector_configs WHERE id = $1 AND tenant_id = $2",
                connector_id,
                tenant_id,
            )

    async def set_status(self, connector_id: str, tenant_id: str, status: ConnectorStatus) -> None:
        await self._update(connector_id, tenant_id, "status = $3", status.value)

    async def set_schedule(
        self, connector_id: str, tenant_id: str, sync_minutes: int
    ) -> ConnectorConfig:
        """Change how often a connector reads. One that was off for long is due at once."""
        await self._update(
            connector_id,
            tenant_id,
            "sync_minutes = $3::int, "
            "next_sync_at = LEAST(next_sync_at, now() + $3::int * INTERVAL '1 minute')",
            sync_minutes,
        )
        return await self.get_by_id(connector_id, tenant_id)

    async def start_over(self, connector_id: str, tenant_id: str) -> None:
        """Read from the beginning."""
        await self._update(
            connector_id, tenant_id, "sync_cursor = NULL, read_started_at = clock_timestamp()"
        )

    async def save_cursor(
        self, connector_id: str, tenant_id: str, before: Optional[str], after: Optional[str]
    ) -> bool:
        """Move on to ``after``, unless somebody changed the cursor since ``before`` was read."""
        async with self.db.transaction() as conn:
            result = await conn.execute(
                "UPDATE connector_configs SET sync_cursor = $4 "
                "WHERE id = $1 AND tenant_id = $2 AND sync_cursor IS NOT DISTINCT FROM $3::text",
                connector_id,
                tenant_id,
                before,
                after,
            )
        return result == "UPDATE 1"

    async def sync_finished(self, connector_id: str, tenant_id: str) -> None:
        """Everything the source has now was read."""
        await self._update(
            connector_id,
            tenant_id,
            "last_full_read_at = CASE WHEN read_started_at IS NULL "
            "THEN last_full_read_at ELSE now() END, "
            "read_started_at = NULL, failed_syncs = 0, stopped_reason = NULL, "
            "next_sync_at = now() + sync_minutes * INTERVAL '1 minute'",
        )

    async def sync_gave_up(
        self, connector_id: str, tenant_id: str, stopped_reason: Optional[str]
    ) -> None:
        """Wait twice as long after each failed sync, at most a day."""
        await self._update(
            connector_id,
            tenant_id,
            "failed_syncs = failed_syncs + 1, stopped_reason = $3::varchar, "
            "next_sync_at = now() + INTERVAL '1 minute' * "
            "LEAST(1440, GREATEST(sync_minutes, 15) * 2 ^ LEAST(failed_syncs + 1, 7))",
            stopped_reason,
        )

    async def resume_provider(self, tenant_id: str, provider: str) -> None:
        """A new credential may be another account, so its connectors read everything again."""
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE connector_configs SET sync_cursor = NULL, read_started_at = NULL, "
                "failed_syncs = 0, stopped_reason = NULL, next_sync_at = now() "
                "WHERE tenant_id = $1 AND provider = $2",
                tenant_id,
                provider,
            )

    async def due(self, limit: int = 100) -> List[tuple[str, str]]:
        """(tenant id, connector id) of what the schedule should sync now. Platform scope."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT c.tenant_id, c.id FROM connector_configs c
                JOIN tenants t ON t.id = c.tenant_id AND t.status = 'active'
                WHERE c.status = 'active' AND c.sync_minutes > 0
                  AND c.stopped_reason IS NULL AND c.next_sync_at <= now()
                  AND NOT EXISTS (
                      SELECT 1 FROM jobs j WHERE j.tenant_id = c.tenant_id
                        AND j.unique_key = 'connector.sync:' || c.id
                        AND j.status IN ('queued', 'running'))
                ORDER BY c.next_sync_at LIMIT $1
                """,
                limit,
            )
        return [(row["tenant_id"], row["id"]) for row in rows]

    async def postpone(self, connector_id: str, tenant_id: str) -> None:
        """One interval on, so a sync that never reports back is not queued again at once."""
        await self._update(
            connector_id,
            tenant_id,
            "next_sync_at = now() + GREATEST(sync_minutes, 15) * INTERVAL '1 minute'",
        )

    async def _update(self, connector_id: str, tenant_id: str, changes: str, *values) -> None:
        async with self.db.transaction() as conn:
            result = await conn.execute(
                f"UPDATE connector_configs SET {changes} WHERE id = $1 AND tenant_id = $2",
                connector_id,
                tenant_id,
                *values,
            )
        if result == "UPDATE 0":
            raise NotFoundError("Connector not found")
