"""Seed payroll RBAC permissions and grant approve/finalize/reconcile to HR_ADMIN and EXECUTIVE.

Revision ID: 20261228151500
Revises: 20261224160000
Create Date: 2026-12-28 15:15:00.000000
"""

from __future__ import annotations

import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261228151500"
down_revision: Union[str, None] = "20261224160000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PAYROLL_PERMISSION_DEFS: tuple[tuple[str, str, str], ...] = (
    ("payroll.read", "VIEW", "Read payroll runs, periods, summaries, and registers"),
    ("payroll.calculate", "CALCULATE", "Run payroll calculation engine"),
    ("payroll.validate", "VALIDATE", "Validate payroll inputs and resolve exceptions"),
    ("payroll.process", "PROCESS", "Create, submit, and process payroll runs"),
    ("payroll.review", "REVIEW", "Review payroll runs before approval"),
    ("payroll.approve", "APPROVE", "Approve payroll runs, adjustments, and payment batches"),
    ("payroll.finalize", "FINALIZE", "Finalize and lock approved payroll runs"),
    ("payroll.payment.initiate", "PAYMENT_INITIATE", "Initiate payroll payment batches and disbursements"),
    ("payroll.payment.reconcile", "PAYMENT_RECONCILE", "Reconcile and mark payroll payments as paid"),
    ("payroll.reports", "EXPORT", "View and export payroll and statutory reports"),
    ("payroll.payslip.self", "SELF_VIEW", "View and download own payslips"),
    ("payroll.settings.manage", "SETTINGS_MANAGE", "Manage payroll settings and calendars"),
    ("payroll.salary.manage", "SALARY_MANAGE", "Manage employee compensation and variable inputs"),
    ("payroll.fnf.manage", "FNF_MANAGE", "Create and calculate full and final settlements"),
    ("payroll.fnf.approve", "FNF_APPROVE", "Approve and finalize full and final settlements"),
)

HR_ADMIN_PERMISSION_CODES: tuple[str, ...] = tuple(code for code, _, _ in PAYROLL_PERMISSION_DEFS)

EXECUTIVE_PERMISSION_CODES: tuple[str, ...] = (
    "payroll.read",
    "payroll.review",
    "payroll.approve",
    "payroll.finalize",
    "payroll.payment.initiate",
    "payroll.payment.reconcile",
    "payroll.reports",
    "payroll.payslip.self",
    "payroll.fnf.approve",
)

ROLE_GRANTS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "HR_ADMIN",
        "HR Admin",
        "Complete management of employees, leaves, attendance, HR policies, and payroll lifecycle",
        HR_ADMIN_PERMISSION_CODES,
    ),
    (
        "EXECUTIVE",
        "Executive",
        "Executive dashboard access, financial overview, and high-level approval sign-offs",
        EXECUTIVE_PERMISSION_CODES,
    ),
)

HR_ADMIN_REVERT_CODES: tuple[str, ...] = (
    "payroll.approve",
    "payroll.finalize",
    "payroll.payment.reconcile",
    "payroll.fnf.approve",
)


def _db_id(value: object, bind: sa.engine.Connection) -> object:
    return str(value) if bind.dialect.name == "sqlite" else value


def _normalize_role_code_sql(column_expr: str) -> str:
    return f"REPLACE(REPLACE(UPPER(TRIM({column_expr})), '-', '_'), ' ', '_')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    required_tables = {"companies", "security_roles", "security_permissions", "role_permissions"}
    if not required_tables.issubset(tables):
        return

    # 1. Idempotently ensure canonical payroll permissions exist in security_permissions.
    perm_ids: dict[str, object] = {}
    for code, action_name, description in PAYROLL_PERMISSION_DEFS:
        existing_id = bind.execute(
            sa.text("SELECT id FROM security_permissions WHERE permission_code = :code"),
            {"code": code},
        ).scalar()
        if existing_id is None:
            new_id = _db_id(uuid.uuid4(), bind)
            bind.execute(
                sa.text(
                    """
                    INSERT INTO security_permissions (id, module_name, action_name, permission_code, description)
                    VALUES (:id, :module_name, :action_name, :permission_code, :description)
                    """
                ),
                {
                    "id": new_id,
                    "module_name": "PAYROLL",
                    "action_name": action_name,
                    "permission_code": code,
                    "description": description,
                },
            )
            perm_ids[code] = new_id
        else:
            perm_ids[code] = existing_id

    # 2. Seed missing HR_ADMIN / EXECUTIVE roles and payroll role_permissions for all existing tenants.
    company_ids = list(bind.execute(sa.text("SELECT id FROM companies")).scalars().all())
    norm_expr = _normalize_role_code_sql("role_code")

    for company_id in company_ids:
        for role_code, role_name, role_desc, granted_codes in ROLE_GRANTS:
            role_id = bind.execute(
                sa.text(
                    f"""
                    SELECT id FROM security_roles
                    WHERE company_id = :company_id
                      AND {norm_expr} = :role_code
                    LIMIT 1
                    """
                ),
                {"company_id": company_id, "role_code": role_code},
            ).scalar()

            if role_id is None:
                role_id = _db_id(uuid.uuid4(), bind)
                bind.execute(
                    sa.text(
                        """
                        INSERT INTO security_roles (
                            id, company_id, role_name, role_code, description, is_system_role, is_active
                        )
                        VALUES (
                            :id, :company_id, :role_name, :role_code, :description, :is_system_role, :is_active
                        )
                        """
                    ),
                    {
                        "id": role_id,
                        "company_id": company_id,
                        "role_name": role_name,
                        "role_code": role_code,
                        "description": role_desc,
                        "is_system_role": True,
                        "is_active": True,
                    },
                )

            for code in granted_codes:
                perm_id = perm_ids[code]
                exists = bind.execute(
                    sa.text(
                        """
                        SELECT 1 FROM role_permissions
                        WHERE role_id = :role_id AND permission_id = :permission_id
                        LIMIT 1
                        """
                    ),
                    {"role_id": role_id, "permission_id": perm_id},
                ).scalar()
                if exists is None:
                    rp_id = _db_id(uuid.uuid4(), bind)
                    bind.execute(
                        sa.text(
                            """
                            INSERT INTO role_permissions (id, role_id, permission_id)
                            VALUES (:id, :role_id, :permission_id)
                            """
                        ),
                        {
                            "id": rp_id,
                            "role_id": role_id,
                            "permission_id": perm_id,
                        },
                    )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if not {"security_roles", "security_permissions", "role_permissions"}.issubset(tables):
        return

    norm_expr = _normalize_role_code_sql("role_code")
    for code in HR_ADMIN_REVERT_CODES:
        bind.execute(
            sa.text(
                f"""
                DELETE FROM role_permissions
                WHERE role_id IN (
                    SELECT id FROM security_roles WHERE {norm_expr} = 'HR_ADMIN'
                )
                  AND permission_id IN (
                    SELECT id FROM security_permissions WHERE permission_code = :code
                )
                """
            ),
            {"code": code},
        )
