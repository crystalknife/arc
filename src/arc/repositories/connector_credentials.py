"""PostgreSQL repository for tenant-scoped connector credentials (V2-ADR-015).

Credentials are stored encrypted (BYTEA). The repository never handles
plaintext credentials. Every query is tenant-scoped to enforce isolation.

Every query also names a ``scope`` (ADR-013). Read and act credentials
live in the same table but are never interchangeable, and the scope is a
predicate on every statement rather than a filter applied afterwards, so
no code path can reach an act credential while asking for a read one.
"""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import AsyncGenerator, Dict, List, Optional

import asyncpg

from arc.db.connection import ArcDatabase, DuplicateKeyError, NotFoundError
from arc.domain.models import (
    ConnectorCredential,
    ConnectorCredentialAudit,
    ConnectorProvider,
    CredentialScope,
)
from arc.repositories import DEFAULT_LIST_LIMIT


@dataclass
class LockedCredential:
    """A credential row nobody else can change until its transaction ends."""

    conn: asyncpg.Connection
    id: str
    encrypted_credential: bytes
    needs_reconnect: bool

    async def replace(self, encrypted: bytes, key_version: int) -> None:
        await self.conn.execute(
            "UPDATE connector_credentials SET encrypted_credential = $2, key_version = $3 "
            "WHERE id = $1",
            self.id,
            encrypted,
            key_version,
        )

    async def refuse(self) -> None:
        await self.conn.execute(
            "UPDATE connector_credentials SET needs_reconnect = TRUE WHERE id = $1", self.id
        )


class PostgreSQLConnectorCredentialRepository:
    """PostgreSQL-backed connector credential storage."""

    def __init__(self, db: ArcDatabase):
        self._db = db

    async def get_by_tenant_and_provider(
        self,
        tenant_id: str,
        provider: str,
        scope: str = CredentialScope.READ.value,
    ) -> Optional[ConnectorCredential]:
        """Return the encrypted credential for a tenant/provider/scope, or None.

        ``scope`` defaults to ``read`` so every pre-ADR-013 call site keeps
        the behaviour it had. An act credential is only ever returned to a
        caller that asked for one by name.
        """
        async with self._db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, tenant_id, provider, encrypted_credential,
                       key_version, created_at, rotated_at, scope
                FROM connector_credentials
                WHERE tenant_id = $1 AND provider = $2 AND scope = $3
                """,
                tenant_id,
                provider,
                scope,
            )
        if row is None:
            return None
        return self._from_row(row)

    async def create(self, credential: ConnectorCredential) -> ConnectorCredential:
        """Persist a new encrypted credential.

        Raises ``DuplicateKeyError`` when a credential already exists for
        the same ``(tenant_id, provider, scope)`` triple.  Callers must
        translate this into a domain-appropriate 409 Conflict.
        """
        async with self._db._connection_pool.acquire() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO connector_credentials
                        (id, tenant_id, provider, encrypted_credential,
                         key_version, created_at, rotated_at, scope)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    """,
                    credential.id,
                    credential.tenant_id,
                    credential.provider.value,
                    credential.encrypted_credential,
                    credential.key_version,
                    credential.created_at,
                    credential.rotated_at,
                    credential.scope.value,
                )
            except asyncpg.UniqueViolationError as exc:
                raise DuplicateKeyError(
                    f"Credential already exists for provider {credential.provider.value}"
                ) from exc
        return credential

    async def update(self, credential: ConnectorCredential) -> ConnectorCredential:
        """Update an existing encrypted credential (rotation)."""
        async with self._db._connection_pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE connector_credentials
                SET encrypted_credential = $1,
                    key_version = $2,
                    rotated_at = $3,
                    needs_reconnect = FALSE
                WHERE tenant_id = $4 AND provider = $5 AND scope = $6
                """,
                credential.encrypted_credential,
                credential.key_version,
                credential.rotated_at,
                credential.tenant_id,
                credential.provider.value,
                credential.scope.value,
            )
            if result == "UPDATE 0":
                raise NotFoundError("Connector credential not found")
        return credential

    async def delete(
        self,
        tenant_id: str,
        provider: str,
        scope: str = CredentialScope.READ.value,
    ) -> None:
        """Delete the credential for a tenant/provider/scope."""
        async with self._db._connection_pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM connector_credentials
                WHERE tenant_id = $1 AND provider = $2 AND scope = $3
                """,
                tenant_id,
                provider,
                scope,
            )
            if result == "DELETE 0":
                raise NotFoundError("Connector credential not found")

    @asynccontextmanager
    async def locked(
        self, tenant_id: str, provider: str, scope: str
    ) -> AsyncGenerator[Optional[LockedCredential], None]:
        """Lock one credential for a refresh. What was written stays unless the block raises."""
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                "SELECT id, encrypted_credential, needs_reconnect FROM connector_credentials "
                "WHERE tenant_id = $1 AND provider = $2 AND scope = $3 FOR UPDATE",
                tenant_id,
                provider,
                scope,
            )
            yield LockedCredential(conn, **dict(row)) if row else None

    async def states(self, tenant_id: str) -> Dict[tuple[str, str], bool]:
        """(provider, scope) -> whether a person must connect it again."""
        async with self._db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT provider, scope, needs_reconnect FROM connector_credentials "
                "WHERE tenant_id = $1",
                tenant_id,
            )
        return {(row["provider"], row["scope"]): row["needs_reconnect"] for row in rows}

    async def add_state(
        self,
        *,
        state_hash: str,
        tenant_id: str,
        provider: str,
        scope: str,
        user_id: str,
        session_hash: str,
        encrypted_verifier: bytes,
        expires_at: datetime,
    ) -> None:
        """Remember a sign-in that starts, and forget this company's old ones."""
        async with self._db.transaction() as conn:
            await conn.execute(
                "DELETE FROM connector_oauth_states WHERE tenant_id = $1 AND expires_at < now()",
                tenant_id,
            )
            await conn.execute(
                "INSERT INTO connector_oauth_states (state_hash, tenant_id, provider, scope, "
                "user_id, session_hash, encrypted_verifier, expires_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                state_hash,
                tenant_id,
                provider,
                scope,
                user_id,
                session_hash,
                encrypted_verifier,
                expires_at,
            )

    async def take_state(self, state_hash: str) -> Optional[dict]:
        """Return a started sign-in and delete it, so it works once. Needs the platform scope."""
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                "DELETE FROM connector_oauth_states WHERE state_hash = $1 RETURNING *", state_hash
            )
        return dict(row) if row else None

    async def create_audit(self, audit: ConnectorCredentialAudit) -> ConnectorCredentialAudit:
        """Persist a credential lifecycle audit record."""
        async with self._db._connection_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO connector_credential_audit
                    (id, tenant_id, provider, operation, actor_user_id,
                     key_version, created_at, scope)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                audit.id,
                audit.tenant_id,
                audit.provider.value,
                audit.operation,
                audit.actor_user_id,
                audit.key_version,
                audit.created_at,
                audit.scope.value,
            )
        return audit

    async def list_audit_for_tenant(
        self,
        tenant_id: str,
        provider: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> List[ConnectorCredentialAudit]:
        """List audit records for a tenant, optionally filtered by provider."""
        async with self._db._connection_pool.acquire() as conn:
            if provider:
                rows = await conn.fetch(
                    """
                    SELECT id, tenant_id, provider, operation, actor_user_id,
                           key_version, created_at, scope
                    FROM connector_credential_audit
                    WHERE tenant_id = $1 AND provider = $2
                    ORDER BY created_at DESC, id ASC
                    LIMIT $3
                    """,
                    tenant_id,
                    provider,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, tenant_id, provider, operation, actor_user_id,
                           key_version, created_at, scope
                    FROM connector_credential_audit
                    WHERE tenant_id = $1
                    ORDER BY created_at DESC, id ASC
                    LIMIT $2
                    """,
                    tenant_id,
                    limit,
                )
        return [self._audit_from_row(row) for row in rows]

    async def list_audit_for_tenant_paginated(
        self, tenant_id: str, limit: int, offset: int, provider: Optional[str] = None
    ) -> tuple:
        """List audit records with LIMIT/OFFSET and total count."""
        async with self._db._connection_pool.acquire() as conn:
            if provider:
                count_row = await conn.fetchrow(
                    "SELECT COUNT(*) AS cnt FROM connector_credential_audit "
                    "WHERE tenant_id = $1 AND provider = $2",
                    tenant_id,
                    provider,
                )
                total = count_row["cnt"]
                rows = await conn.fetch(
                    """
                    SELECT id, tenant_id, provider, operation, actor_user_id,
                           key_version, created_at, scope
                    FROM connector_credential_audit
                    WHERE tenant_id = $1 AND provider = $2
                    ORDER BY created_at DESC, id ASC
                    LIMIT $3 OFFSET $4
                    """,
                    tenant_id,
                    provider,
                    limit,
                    offset,
                )
            else:
                count_row = await conn.fetchrow(
                    "SELECT COUNT(*) AS cnt FROM connector_credential_audit WHERE tenant_id = $1",
                    tenant_id,
                )
                total = count_row["cnt"]
                rows = await conn.fetch(
                    """
                    SELECT id, tenant_id, provider, operation, actor_user_id,
                           key_version, created_at, scope
                    FROM connector_credential_audit
                    WHERE tenant_id = $1
                    ORDER BY created_at DESC, id ASC
                    LIMIT $2 OFFSET $3
                    """,
                    tenant_id,
                    limit,
                    offset,
                )
        items = [self._audit_from_row(row) for row in rows]
        return items, total

    @staticmethod
    def _from_row(row) -> ConnectorCredential:
        return ConnectorCredential(
            id=row["id"],
            tenant_id=row["tenant_id"],
            provider=ConnectorProvider(row["provider"]),
            encrypted_credential=row["encrypted_credential"],
            key_version=row["key_version"],
            created_at=row["created_at"],
            rotated_at=row["rotated_at"],
            scope=CredentialScope(row["scope"]),
        )

    @staticmethod
    def _audit_from_row(row) -> ConnectorCredentialAudit:
        return ConnectorCredentialAudit(
            id=row["id"],
            tenant_id=row["tenant_id"],
            provider=ConnectorProvider(row["provider"]),
            operation=row["operation"],
            actor_user_id=row["actor_user_id"],
            key_version=row["key_version"],
            created_at=row["created_at"],
            scope=CredentialScope(row["scope"]),
        )
