"""Align exit uniqueness with the workflow and protect clearance/documents.

Revision ID: 20261205130000
Revises: 20261205120000
"""
from __future__ import annotations

from alembic import op

revision = "20261205130000"
down_revision = "20261205120000"
branch_labels = None
depends_on = None


_ACTIVE = "is_deleted = false AND status NOT IN ('COMPLETED', 'CANCELLED', 'MANAGER_REJECTED', 'HR_REJECTED')"
_OLD_ACTIVE = "is_deleted = false AND status NOT IN ('COMPLETED', 'CANCELLED', 'MANAGER_REJECTED', 'HR_REJECTED', 'SETTLED')"


def upgrade() -> None:
    # PostgreSQL transactional DDL. Run in a maintenance window; fail on lock timeout.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE employee_exits, asset_returns, departmental_clearances, exit_documents IN ACCESS EXCLUSIVE MODE")

    # Fail closed before any index changes; never delete or merge historical rows.
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT employee_id FROM employee_exits
                WHERE {_ACTIVE}
                GROUP BY employee_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Multiple active exit records exist; authorized reconciliation required.';
            END IF;
            IF EXISTS (
                SELECT exit_id, lower(trim(asset_name)) FROM asset_returns
                GROUP BY exit_id, lower(trim(asset_name)) HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Duplicate asset return records exist; verify asset identities before reconciliation.';
            END IF;
            IF EXISTS (
                SELECT exit_id, upper(trim(department)) FROM departmental_clearances
                GROUP BY exit_id, upper(trim(department)) HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Duplicate departmental clearances exist; authorized reconciliation required.';
            END IF;
            IF EXISTS (
                SELECT exit_id, upper(trim(document_type)) FROM exit_documents
                WHERE upper(trim(document_type)) IN ('RELIEVING_LETTER', 'EXPERIENCE_LETTER')
                GROUP BY exit_id, upper(trim(document_type)) HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Duplicate standard exit letters exist; authorized reconciliation required.';
            END IF;
            -- Do not silently change historical document types. The model index
            -- covers canonical _LETTER types, so aliases require reconciliation.
            IF EXISTS (
                SELECT 1 FROM exit_documents
                WHERE upper(trim(document_type)) IN ('RELIEVING', 'EXPERIENCE')
            ) THEN
                RAISE EXCEPTION 'Legacy exit letter type aliases exist; reconcile to canonical types before migration.';
            END IF;
        END
        $$;
    """)

    # Build the stricter index before removing the old protection.
    op.execute(f"CREATE UNIQUE INDEX ix_one_active_exit_per_employee_new ON employee_exits (employee_id) WHERE {_ACTIVE}")
    op.execute("DROP INDEX ix_one_active_exit_per_employee")
    op.execute("ALTER INDEX ix_one_active_exit_per_employee_new RENAME TO ix_one_active_exit_per_employee")
    op.execute("CREATE UNIQUE INDEX uq_exit_asset_return ON asset_returns (exit_id, lower(trim(asset_name)))")
    op.execute("CREATE UNIQUE INDEX uq_exit_department_clearance ON departmental_clearances (exit_id, upper(trim(department)))")
    op.execute("""
        CREATE UNIQUE INDEX uq_exit_document_standard_letter
        ON exit_documents (exit_id, upper(trim(document_type)))
        WHERE upper(trim(document_type)) IN ('RELIEVING_LETTER', 'EXPERIENCE_LETTER')
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE employee_exits, asset_returns, departmental_clearances, exit_documents IN ACCESS EXCLUSIVE MODE")
    op.execute(f"CREATE UNIQUE INDEX ix_one_active_exit_per_employee_old ON employee_exits (employee_id) WHERE {_OLD_ACTIVE}")
    op.execute("DROP INDEX ix_one_active_exit_per_employee")
    op.execute("ALTER INDEX ix_one_active_exit_per_employee_old RENAME TO ix_one_active_exit_per_employee")
    op.execute("DROP INDEX uq_exit_document_standard_letter")
    op.execute("DROP INDEX uq_exit_department_clearance")
    op.execute("DROP INDEX uq_exit_asset_return")
