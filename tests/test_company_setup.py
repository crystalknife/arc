"""Adding and removing a customer company from the command line."""

import uuid

import pytest

from arc.db.scope import platform_scope
from arc.security.models import ApplicationRole
from arc.setup.company import CompanyError, add_company, describe_company, remove_company
from tests.conftest import DATABASE_URL


@pytest.fixture
async def app_db():
    """As the command connects: the restricted role, in the platform scope."""
    from arc.db.connection import ArcDatabase

    database = ArcDatabase(DATABASE_URL, row_level_security=True)
    await database.connect()
    with platform_scope():
        yield database
    await database.disconnect()


async def _count(db, table: str, column: str, value: str) -> int:
    async with db.transaction() as conn:
        return await conn.fetchval(f"SELECT COUNT(*) FROM {table} WHERE {column} = $1", value)


async def test_add_twice_then_remove_only_that_company(app_db):
    mark = uuid.uuid4().hex[:8]
    # Quotes and SQL in a name are only ever data.
    name = f"O'Brien {mark}; DROP TABLE users; --"
    tenant_id = f"o-brien-{mark}-drop-table-users"
    other = f"other-{mark}"
    email, shared = f"admin-{mark}@example.com", f"shared-{mark}@example.com"

    assert tenant_id in await add_company(app_db, name, email)
    user = await app_db.get_user_by_email(email)
    membership = await app_db.get_membership(user.id, tenant_id)
    assert membership.application_role is ApplicationRole.COMPANY_ADMINISTRATOR

    assert "Nothing changed" in await add_company(app_db, name, email.upper())
    with pytest.raises(CompanyError):
        await add_company(app_db, name.upper(), f"someone-else-{mark}@example.com")
    assert await app_db.get_user_by_email(f"someone-else-{mark}@example.com") is None
    assert await _count(app_db, "memberships", "tenant_id", tenant_id) == 1

    # One person in two companies keeps their account when one company goes.
    await add_company(app_db, other, shared)
    both = await app_db.get_user_by_email(shared)
    async with app_db.transaction() as conn:
        await conn.execute(
            "INSERT INTO memberships (id, user_id, tenant_id, role) VALUES ($1, $2, $3, 'member')",
            f"m-{mark}",
            both.id,
            tenant_id,
        )
        await conn.execute(
            "INSERT INTO knowledge_documents (id, tenant_id, source, provenance, content) "
            "VALUES ($1, $2, 'manual_upload', 't', 'text')",
            f"d-{mark}",
            tenant_id,
        )
    described = await describe_company(app_db, tenant_id)
    assert "knowledge_documents: 1" in described and "users: 1" in described

    await remove_company(app_db, tenant_id)

    assert await _count(app_db, "tenants", "id", tenant_id) == 0
    assert await _count(app_db, "knowledge_documents", "tenant_id", tenant_id) == 0
    assert await app_db.get_user_by_email(email) is None
    assert await app_db.get_user_by_email(shared) is not None
    assert await _count(app_db, "memberships", "tenant_id", other) == 1
    with pytest.raises(CompanyError):
        await remove_company(app_db, tenant_id)
    await remove_company(app_db, other)


async def test_failure_leaves_nothing_behind(app_db, monkeypatch):
    from arc.services.domain import TenantService

    async def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(TenantService, "create_tenant_with_owner", fail)
    email = f"admin-{uuid.uuid4().hex[:8]}@example.com"

    with pytest.raises(RuntimeError):
        await add_company(app_db, "Nobody", email)

    assert await app_db.get_user_by_email(email) is None


async def test_bad_input_is_refused(app_db):
    for name, email in (("", "a@example.com"), ("Fine", "not-an-email"), ("Two\nlines", "a@b.co")):
        with pytest.raises(CompanyError):
            await add_company(app_db, name, email)
