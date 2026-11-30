"""Create dedicated local, DB-backed IT admin and manager login accounts.

Run with ``python -m scripts.provision_local_role_logins``. Credentials are
printed once and never stored in plaintext. Existing accounts are untouched.
"""

import asyncio
from datetime import date, datetime, timezone
import secrets
import uuid

from sqlalchemy import func, select

from app.core.config import settings
from app.core.security import hash_password, verify_password
from app.db.database import AsyncSessionLocal
from app.models.company import Company
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.user import User, UserAccountStatus, UserRole


COMPANY_NAME = "EqunixSphere Technologies"
ACCOUNTS = (
    ("it_admin", "it.admin@ofc360.com", "OFC360 IT Admin", UserRole.IT_ADMIN),
    ("manager", "manager@ofc360.com", "OFC360 Manager", UserRole.MANAGER),
)


async def main() -> None:
    if settings.ENVIRONMENT.lower() not in {"local", "development"}:
        raise RuntimeError("This provisioner is restricted to local/development databases.")

    credentials = []
    async with AsyncSessionLocal() as session:
        companies = (await session.scalars(
            select(Company).where(Company.name == COMPANY_NAME).execution_options(bypass_tenant=True)
        )).all()
        if len(companies) != 1 or companies[0].status.upper() != "ACTIVE":
            raise RuntimeError("Expected exactly one active EqunixSphere Technologies company.")
        company = companies[0]

        for _, email, _, _ in ACCOUNTS:
            existing = await session.scalar(select(User.id).where(
                func.lower(User.email) == email
            ).execution_options(bypass_tenant=True))
            if existing is not None:
                raise RuntimeError(f"Account {email} already exists; refusing to reset its password.")

        for label, email, name, role in ACCOUNTS:
            password = secrets.token_urlsafe(18)
            while True:
                phone = "9" + "".join(str(secrets.randbelow(10)) for _ in range(9))
                used = await session.scalar(select(User.id).where(
                    User.phone == phone
                ).execution_options(bypass_tenant=True))
                if used is None:
                    break
            now = datetime.now(timezone.utc)
            user = User(
                id=uuid.uuid4(), company_id=company.id, name=name, email=email,
                phone=phone, password_hash=hash_password(password), role=role,
                account_status=UserAccountStatus.ACTIVE.value,
                is_active=True, is_verified=True, email_verified_at=now,
                must_change_password=False,
            )
            session.add(user)
            await session.flush()
            if label == "manager":
                session.add(Manager(
                    id=uuid.uuid4(), user_id=user.id, company_id=company.id,
                    manager_id=f"LOGIN-MGR-{user.id.hex[:8]}", first_name="OFC360",
                    last_name="Manager", personal_email=email, phone=phone,
                    department="Operations", designation="Manager",
                    joining_date=date.today(), role="manager", status="ACTIVE",
                    employment_status="ACTIVE", is_first_login=False,
                ))
            session.add(Employee(
                id=uuid.uuid4(), user_id=user.id, company_id=company.id,
                employee_id=f"LOGIN-{label[:3].upper()}-{user.id.hex[:8]}",
                first_name="OFC360", last_name="Manager" if label == "manager" else "IT Admin",
                personal_email=email, phone=phone,
                department="Operations" if label == "manager" else "IT",
                designation="Manager" if label == "manager" else "IT Administrator",
                joining_date=date.today(), role=role.value, status="ACTIVE",
                employment_status="ACTIVE", is_active=True,
            ))
            credentials.append((label, email, password, user.id, role))

        await session.commit()

    async with AsyncSessionLocal() as session:
        for label, email, password, user_id, role in credentials:
            user = await session.scalar(select(User).where(User.id == user_id).execution_options(bypass_tenant=True))
            assert user and user.role == role and user.is_active and user.is_verified
            assert verify_password(password, user.password_hash)
            print(f"{label}: {email} | password: {password} | user_id: {user_id}")


if __name__ == "__main__":
    asyncio.run(main())
