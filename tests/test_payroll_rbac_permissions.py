"""Unit tests for payroll RBAC permission mappings, maker-checker, and seed migration."""

from __future__ import annotations

import importlib.util
import pathlib
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.api.payroll.exceptions import ForbiddenException
from app.api.payroll.permissions import (
    MAKER_CHECKER_VIOLATION,
    PAYROLL_APPROVE,
    PAYROLL_FINALIZE,
    PAYROLL_FNF_APPROVE,
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_PAYSLIP_SELF,
    PAYROLL_READ,
    PAYROLL_REVIEW,
    _require_payroll_permission,
    enforce_maker_checker,
    resolve_payroll_permissions,
)

_COMPANY_ID = str(uuid.uuid4())
_MIGRATION_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261228151500_seed_payroll_rbac_permissions.py"
)


def _claims(role: str, **extra) -> dict:
    base = {"sub": str(uuid.uuid4()), "company_id": _COMPANY_ID, "role": role}
    base.update(extra)
    return base


@pytest.mark.parametrize("role", ["hr_admin", "hr-admin", "HR-ADMIN", "executive"])
@pytest.mark.parametrize(
    "perm",
    [
        PAYROLL_READ,
        PAYROLL_REVIEW,
        PAYROLL_APPROVE,
        PAYROLL_FINALIZE,
        PAYROLL_PAYMENT_INITIATE,
        PAYROLL_PAYMENT_RECONCILE,
        PAYROLL_FNF_APPROVE,
        PAYROLL_PAYSLIP_SELF,
    ],
)
def test_authorized_roles_have_payroll_approval_permissions(role: str, perm: str):
    claims = _claims(role)
    assert perm in resolve_payroll_permissions(claims)
    assert _require_payroll_permission(claims, perm) is claims


@pytest.mark.parametrize("role", ["it_admin", "it-admin", "manager", "employee"])
@pytest.mark.parametrize(
    "perm",
    [
        PAYROLL_APPROVE,
        PAYROLL_FINALIZE,
        PAYROLL_PAYMENT_INITIATE,
        PAYROLL_PAYMENT_RECONCILE,
        PAYROLL_FNF_APPROVE,
    ],
)
def test_unauthorized_roles_denied_payroll_approval_permissions(role: str, perm: str):
    claims = _claims(role)
    with pytest.raises(ForbiddenException):
        _require_payroll_permission(claims, perm)

    # Wildcard claims must not escalate restricted roles.
    wildcard_claims = _claims(role, permissions=["*", "payroll:*"])
    with pytest.raises(ForbiddenException):
        _require_payroll_permission(wildcard_claims, perm)


@pytest.mark.parametrize("role", ["super_admin", "super-admin"])
def test_super_admin_blocked_from_tenant_payroll(role: str):
    with pytest.raises(ForbiddenException):
        _require_payroll_permission(_claims(role), PAYROLL_APPROVE)


def test_explicit_empty_permissions_still_fail_closed():
    for role in ("hr_admin", "hr-admin", "executive"):
        with pytest.raises(ForbiddenException):
            _require_payroll_permission(_claims(role, permissions=[]), PAYROLL_APPROVE)


def test_legacy_executive_and_maker_roles_preserved():
    assert PAYROLL_APPROVE not in resolve_payroll_permissions(_claims("payroll_admin"))
    assert PAYROLL_FINALIZE not in resolve_payroll_permissions(_claims("payroll_admin"))
    assert PAYROLL_PAYMENT_RECONCILE not in resolve_payroll_permissions(_claims("payroll_admin"))
    assert PAYROLL_APPROVE not in resolve_payroll_permissions(_claims("coo"))
    assert PAYROLL_APPROVE not in resolve_payroll_permissions(_claims("cto"))
    assert PAYROLL_APPROVE in resolve_payroll_permissions(_claims("cfo"))
    assert PAYROLL_APPROVE in resolve_payroll_permissions(_claims("ceo"))


@pytest.mark.asyncio
async def test_maker_checker_blocks_self_approval_for_hr_admin_and_executive():
    actor = uuid.uuid4()
    session = AsyncMock()
    with patch(
        "app.services.payroll.audit_service.PayrollAuditService.log_event",
        new_callable=AsyncMock,
    ):
        for role in ("hr_admin", "executive"):
            with pytest.raises(ForbiddenException) as exc_info:
                await enforce_maker_checker(
                    session,
                    entity_type="PayrollRun",
                    entity_id=uuid.uuid4(),
                    company_id=uuid.UUID(_COMPANY_ID),
                    maker_ids=[actor],
                    approver_id=actor,
                    actor_role=role,
                    action="APPROVE",
                    before_status="UNDER_REVIEW",
                )
            assert exc_info.value.code == MAKER_CHECKER_VIOLATION


def test_seed_payroll_rbac_migration_idempotent_and_reversible():
    spec = importlib.util.spec_from_file_location("seed_payroll_rbac_migration", _MIGRATION_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE companies (id TEXT PRIMARY KEY, name TEXT)"))
        conn.execute(
            sa.text(
                """
                CREATE TABLE security_roles (
                    id TEXT PRIMARY KEY,
                    company_id TEXT,
                    role_name TEXT NOT NULL,
                    role_code TEXT NOT NULL,
                    description TEXT,
                    is_system_role BOOLEAN DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1
                )
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TABLE security_permissions (
                    id TEXT PRIMARY KEY,
                    module_name TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    permission_code TEXT NOT NULL UNIQUE,
                    description TEXT
                )
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TABLE role_permissions (
                    id TEXT PRIMARY KEY,
                    role_id TEXT NOT NULL,
                    permission_id TEXT NOT NULL
                )
                """
            )
        )

        company_existing = str(uuid.uuid4())
        company_new = str(uuid.uuid4())
        hr_role_id = str(uuid.uuid4())
        it_role_id = str(uuid.uuid4())
        conn.execute(
            sa.text("INSERT INTO companies (id, name) VALUES (:id, :name)"),
            [{"id": company_existing, "name": "Existing Co"}, {"id": company_new, "name": "New Co"}],
        )
        # Pre-existing hyphenated hr-admin role should be reused, not duplicated; it-admin stays untouched.
        conn.execute(
            sa.text(
                "INSERT INTO security_roles (id, company_id, role_name, role_code) VALUES (:id, :cid, :name, :code)"
            ),
            [
                {"id": hr_role_id, "cid": company_existing, "name": "HR Admin", "code": "hr-admin"},
                {"id": it_role_id, "cid": company_existing, "name": "IT Admin", "code": "it-admin"},
            ],
        )

        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
            # Run a second time to verify idempotency (no duplicate rows).
            mod.upgrade()

        def _codes_for(role_id: str) -> set[str]:
            return set(
                conn.execute(
                    sa.text(
                        """
                        SELECT sp.permission_code
                        FROM role_permissions rp
                        JOIN security_permissions sp ON sp.id = rp.permission_id
                        WHERE rp.role_id = :rid
                        """
                    ),
                    {"rid": role_id},
                )
                .scalars()
                .all()
            )

        # Existing hyphenated hr-admin reused (count stays 1).
        hr_roles_existing = conn.execute(
            sa.text(
                "SELECT id FROM security_roles WHERE company_id = :cid AND REPLACE(UPPER(role_code), '-', '_') = 'HR_ADMIN'"
            ),
            {"cid": company_existing},
        ).scalars().all()
        assert hr_roles_existing == [hr_role_id]

        expected_hr = set(mod.HR_ADMIN_PERMISSION_CODES)
        expected_exec = set(mod.EXECUTIVE_PERMISSION_CODES)
        assert _codes_for(hr_role_id) == expected_hr
        assert _codes_for(it_role_id) == set()

        new_hr_id = conn.execute(
            sa.text("SELECT id FROM security_roles WHERE company_id = :cid AND role_code = 'HR_ADMIN'"),
            {"cid": company_new},
        ).scalar_one()
        new_exec_id = conn.execute(
            sa.text("SELECT id FROM security_roles WHERE company_id = :cid AND role_code = 'EXECUTIVE'"),
            {"cid": company_new},
        ).scalar_one()
        assert _codes_for(new_hr_id) == expected_hr
        assert _codes_for(new_exec_id) == expected_exec

        # Verify zero duplicate (role_id, permission_id) mappings.
        dups = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM (SELECT role_id, permission_id FROM role_permissions GROUP BY role_id, permission_id HAVING COUNT(*) > 1)"
            )
        ).scalar_one()
        assert dups == 0

        with Operations.context(ctx):
            mod.downgrade()

        assert not ({"payroll.approve", "payroll.finalize", "payroll.payment.reconcile", "payroll.fnf.approve"} & _codes_for(hr_role_id))
        assert "payroll.approve" in _codes_for(new_exec_id)
        assert "payroll.finalize" in _codes_for(new_exec_id)
