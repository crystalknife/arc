"""Add or remove a customer company: ``python -m arc.setup.company``, run by deploy/arc.sh."""

import argparse
import asyncio
import os
import re
import sys
import uuid

from arc.db.connection import ArcDatabase
from arc.db.scope import platform_scope
from arc.domain.models import Tenant, User
from arc.repositories.tenancy import (
    PostgreSQLMembershipRepository,
    PostgreSQLTenantRepository,
    PostgreSQLUserRepository,
)
from arc.security.models import ApplicationRole
from arc.services.domain import ServiceFactory


class CompanyError(Exception):
    """Nothing was changed, and the message says why."""


async def add_company(db: ArcDatabase, name: str, email: str) -> str:
    """Create the company with this person as its administrator. Safe to repeat."""
    name, email = name.strip(), email.strip()
    if not name or len(name) > 255 or not name.isprintable():
        raise CompanyError("A company name is 1 to 255 printable characters.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise CompanyError(f"Not an email address: {email}")
    # A name without latin letters or digits gets a random id.
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60].rstrip("-")
    tenant_id = slug or uuid.uuid4().hex[:12]

    tenants = PostgreSQLTenantRepository(db)
    users = PostgreSQLUserRepository(db)
    memberships = PostgreSQLMembershipRepository(db)
    services = ServiceFactory.create_domain_services([tenants, users, memberships])

    user = await db.get_user_by_email(email)
    existing = await tenants.find(tenant_id, name)
    if existing:
        found_id, found_name = existing
        if user and await memberships.exists(user.id, found_id):
            return f"{found_name} (id {found_id}) already exists with {email}. Nothing changed."
        raise CompanyError(f"{found_name} (id {found_id}) already exists. Nothing changed.")
    if user and user.status != "active":
        raise CompanyError(f"The account {email} is disabled. Nothing changed.")

    created = user is None
    if created:
        user = await services["user_service"].create_user(User(id=str(uuid.uuid4()), email=email))
    try:
        await services["tenant_service"].create_tenant_with_owner(
            Tenant(id=tenant_id, name=name),
            user.id,
            application_role=ApplicationRole.COMPANY_ADMINISTRATOR,
        )
    except BaseException:
        if created:
            await users.delete(user.id)
        raise
    return f"Added {name} (id {tenant_id}). {email} is its administrator."


async def describe_company(db: ArcDatabase, tenant_id: str) -> str:
    """What removing the company would delete."""
    tenants = PostgreSQLTenantRepository(db)
    if not await tenants.exists(tenant_id):
        raise CompanyError(f"No company has the id {tenant_id}.")
    tenant = await tenants.get_by_id(tenant_id)
    counts = await tenants.row_counts(tenant_id)
    return "\n".join(
        [f"{tenant.name} (id {tenant.id}). Rows to delete:"]
        + [f"  {table}: {count}" for table, count in counts.items()]
    )


async def remove_company(db: ArcDatabase, tenant_id: str) -> str:
    tenants = PostgreSQLTenantRepository(db)
    if not await tenants.exists(tenant_id):
        raise CompanyError(f"No company has the id {tenant_id}.")
    await tenants.delete_with_members(tenant_id)
    return f"Removed {tenant_id}."


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="arc.setup.company")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("email")
    for command in ("show", "remove"):
        commands.add_parser(command).add_argument("tenant_id")
    args = parser.parse_args(argv)

    db = ArcDatabase(os.environ["DATABASE_URL"], pool_min=1, pool_max=2, row_level_security=True)
    await db.connect()
    try:
        with platform_scope():
            if args.command == "add":
                print(await add_company(db, args.name, args.email))
            elif args.command == "show":
                print(await describe_company(db, args.tenant_id))
            else:
                print(await remove_company(db, args.tenant_id))
    except CompanyError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        await db.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
