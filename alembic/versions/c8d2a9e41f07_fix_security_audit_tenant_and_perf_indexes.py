"""Add tenant company_id to security_audit_logs, align security constraints, and add payroll performance indexes.

Revision ID: c8d2a9e41f07
Revises: b4e8f1c29d10
Create Date: 2026-11-28 14:46:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "c8d2a9e41f07"
down_revision: Union[str, None] = "b4e8f1c29d10"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # 1. security_audit_logs: tenant ownership + reconciliation tracking + composite index
    audit_cols = {c["name"] for c in insp.get_columns("security_audit_logs", schema="public")}
    if "company_id" not in audit_cols:
        op.add_column(
            "security_audit_logs",
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=True),
        )
    if "reconciliation_needed" not in audit_cols:
        op.add_column(
            "security_audit_logs",
            sa.Column(
                "reconciliation_needed",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )
    if "reconciliation_notes" not in audit_cols:
        op.add_column(
            "security_audit_logs",
            sa.Column("reconciliation_notes", sa.Text(), nullable=True),
        )

    audit_fks = {
        fk["name"]
        for fk in insp.get_foreign_keys("security_audit_logs", schema="public")
        if fk.get("name")
    }
    if "fk_security_audit_logs_company_id_companies" not in audit_fks:
        op.create_foreign_key(
            "fk_security_audit_logs_company_id_companies",
            "security_audit_logs",
            "companies",
            ["company_id"],
            ["id"],
            ondelete="CASCADE",
        )

    # Preserve and safely backfill historical audit records only when actor email maps uniquely to one company
    op.execute(
        sa.text(
            """
            UPDATE security_audit_logs AS sal
            SET company_id = matched.company_id
            FROM (
                SELECT LOWER(TRIM(email)) AS norm_email, MIN(company_id::text)::uuid AS company_id
                FROM users
                WHERE company_id IS NOT NULL
                GROUP BY LOWER(TRIM(email))
                HAVING COUNT(DISTINCT company_id) = 1
            ) AS matched
            WHERE sal.company_id IS NULL
              AND sal.actor IS NOT NULL
              AND LOWER(TRIM(sal.actor)) = matched.norm_email
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE security_audit_logs
            SET reconciliation_needed = true,
                reconciliation_notes = COALESCE(
                    reconciliation_notes,
                    'Historical record preserved during multi-tenant backfill; unambiguous company_id could not be inferred from actor'
                )
            WHERE company_id IS NULL
            """
        )
    )

    audit_indexes = {
        idx["name"]
        for idx in insp.get_indexes("security_audit_logs", schema="public")
        if idx.get("name")
    }
    if "ix_security_audit_logs_company_id" not in audit_indexes:
        op.create_index("ix_security_audit_logs_company_id", "security_audit_logs", ["company_id"])
    if "ix_security_audit_logs_company_created" not in audit_indexes:
        op.create_index(
            "ix_security_audit_logs_company_created",
            "security_audit_logs",
            ["company_id", "created_at"],
        )

    # 2. security_roles: drop legacy global unique constraint on role_code, keep (company_id, role_code)
    role_uqs = {
        uq["name"]
        for uq in insp.get_unique_constraints("security_roles", schema="public")
        if uq.get("name")
    }
    role_indexes = {
        idx["name"]
        for idx in insp.get_indexes("security_roles", schema="public")
        if idx.get("name")
    }
    if "uq_security_roles_role_code" in role_uqs:
        op.drop_constraint("uq_security_roles_role_code", "security_roles", type_="unique")
    elif "uq_security_roles_role_code" in role_indexes:
        op.drop_index("uq_security_roles_role_code", table_name="security_roles")

    if "uq_security_roles_company_id_role_code" not in role_uqs:
        op.create_unique_constraint(
            "uq_security_roles_company_id_role_code",
            "security_roles",
            ["company_id", "role_code"],
        )
    if "ix_security_roles_company_id" not in role_indexes:
        op.create_index("ix_security_roles_company_id", "security_roles", ["company_id"])

    # 3. security_policies: enforce one non-null policy row per company via partial unique index
    policy_indexes = {
        idx["name"]
        for idx in insp.get_indexes("security_policies", schema="public")
        if idx.get("name")
    }
    if "uq_security_policies_company_id_not_null" not in policy_indexes:
        dup_row = bind.execute(
            sa.text(
                "SELECT company_id FROM security_policies WHERE company_id IS NOT NULL "
                "GROUP BY company_id HAVING COUNT(*) > 1 LIMIT 1"
            )
        ).first()
        if dup_row is not None:
            raise RuntimeError(
                f"Cannot create partial unique index uq_security_policies_company_id_not_null: duplicate company_id={dup_row[0]}"
            )
        op.create_index(
            "uq_security_policies_company_id_not_null",
            "security_policies",
            ["company_id"],
            unique=True,
            postgresql_where=sa.text("company_id IS NOT NULL"),
        )

    # 4. payslips: composite tenant + created_at / period indexes
    payslip_indexes = {
        idx["name"]
        for idx in insp.get_indexes("payslips", schema="public")
        if idx.get("name")
    }
    if "ix_payslips_company_created" not in payslip_indexes:
        op.create_index("ix_payslips_company_created", "payslips", ["company_id", "created_at"])
    if "ix_payslips_company_period_created" not in payslip_indexes:
        op.create_index(
            "ix_payslips_company_period_created",
            "payslips",
            ["company_id", "period_year", "period_month", "created_at"],
        )

    # 5. employee_documents: active expiry partial index for scheduler scans
    doc_indexes = {
        idx["name"]
        for idx in insp.get_indexes("employee_documents", schema="public")
        if idx.get("name")
    }
    if "ix_employee_documents_active_expiry" not in doc_indexes:
        op.create_index(
            "ix_employee_documents_active_expiry",
            "employee_documents",
            ["expiry_date"],
            postgresql_where=sa.text(
                "is_deleted = false AND status <> 'REJECTED' AND expiry_date IS NOT NULL"
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    doc_indexes = {
        idx["name"]
        for idx in insp.get_indexes("employee_documents", schema="public")
        if idx.get("name")
    }
    if "ix_employee_documents_active_expiry" in doc_indexes:
        op.drop_index("ix_employee_documents_active_expiry", table_name="employee_documents")

    payslip_indexes = {
        idx["name"]
        for idx in insp.get_indexes("payslips", schema="public")
        if idx.get("name")
    }
    if "ix_payslips_company_period_created" in payslip_indexes:
        op.drop_index("ix_payslips_company_period_created", table_name="payslips")
    if "ix_payslips_company_created" in payslip_indexes:
        op.drop_index("ix_payslips_company_created", table_name="payslips")

    policy_indexes = {
        idx["name"]
        for idx in insp.get_indexes("security_policies", schema="public")
        if idx.get("name")
    }
    if "uq_security_policies_company_id_not_null" in policy_indexes:
        op.drop_index("uq_security_policies_company_id_not_null", table_name="security_policies")

    role_uqs = {
        uq["name"]
        for uq in insp.get_unique_constraints("security_roles", schema="public")
        if uq.get("name")
    }
    if "uq_security_roles_role_code" not in role_uqs:
        dup_code = bind.execute(
            sa.text(
                "SELECT role_code FROM security_roles GROUP BY role_code HAVING COUNT(*) > 1 LIMIT 1"
            )
        ).first()
        if dup_code is None:
            op.create_unique_constraint("uq_security_roles_role_code", "security_roles", ["role_code"])

    audit_indexes = {
        idx["name"]
        for idx in insp.get_indexes("security_audit_logs", schema="public")
        if idx.get("name")
    }
    if "ix_security_audit_logs_company_created" in audit_indexes:
        op.drop_index("ix_security_audit_logs_company_created", table_name="security_audit_logs")
    if "ix_security_audit_logs_company_id" in audit_indexes:
        op.drop_index("ix_security_audit_logs_company_id", table_name="security_audit_logs")

    audit_fks = {
        fk["name"]
        for fk in insp.get_foreign_keys("security_audit_logs", schema="public")
        if fk.get("name")
    }
    if "fk_security_audit_logs_company_id_companies" in audit_fks:
        op.drop_constraint(
            "fk_security_audit_logs_company_id_companies",
            "security_audit_logs",
            type_="foreignkey",
        )

    audit_cols = {c["name"] for c in insp.get_columns("security_audit_logs", schema="public")}
    if "reconciliation_notes" in audit_cols:
        op.drop_column("security_audit_logs", "reconciliation_notes")
    if "reconciliation_needed" in audit_cols:
        op.drop_column("security_audit_logs", "reconciliation_needed")
    if "company_id" in audit_cols:
        op.drop_column("security_audit_logs", "company_id")
