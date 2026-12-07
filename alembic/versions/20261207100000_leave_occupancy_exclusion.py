"""Prevent concurrent active leave occupancy for one employee.

Revision ID: 20261207100000
Revises: 20261206130000
"""
from alembic import op
import sqlalchemy as sa

revision = "20261207100000"
down_revision = "20261206130000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("leave_requests", sa.Column("idempotency_key", sa.String(128), nullable=True))
    op.add_column("leave_requests", sa.Column("idempotency_hash", sa.String(64), nullable=True))
    op.create_unique_constraint(
        "uq_leave_requests_employee_idempotency", "leave_requests", ["employee_id", "idempotency_key"]
    )
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    # A single-day HALF_DAY has historically meant the first half. Multi-day
    # half_day_dates have no side information, so the whole span is occupied.
    op.execute("""
        CREATE FUNCTION ofc_leave_occupancy(first_day date, last_day date, kind text)
        RETURNS int4range LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT int4range(
                (first_day - DATE '2000-01-01') * 2
                    + CASE WHEN first_day = last_day AND kind = 'SECOND_HALF' THEN 1 ELSE 0 END,
                (last_day - DATE '2000-01-01') * 2
                    + CASE WHEN first_day = last_day AND kind IN ('FIRST_HALF', 'HALF_DAY') THEN 1 ELSE 2 END,
                '[)')
        $$
    """)
    # An existing conflict must be reconciled explicitly before activation.
    # Raising here leaves the schema untouched because Alembic uses a DDL transaction.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM leave_requests a
                JOIN leave_requests b ON a.employee_id = b.employee_id AND a.id < b.id
                WHERE a.status IN ('PENDING', 'APPROVED')
                  AND b.status IN ('PENDING', 'APPROVED')
                  AND ofc_leave_occupancy(a.start_date, a.end_date, a.duration_type)
                      && ofc_leave_occupancy(b.start_date, b.end_date, b.duration_type)
            ) THEN
                RAISE EXCEPTION 'Active leave occupancy conflicts require reconciliation before L02 migration';
            END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE leave_requests ADD CONSTRAINT ex_leave_requests_active_occupancy
        EXCLUDE USING gist (
            employee_id WITH =,
            (ofc_leave_occupancy(start_date, end_date, duration_type)) WITH &&
        ) WHERE (status IN ('PENDING', 'APPROVED'))
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE leave_requests DROP CONSTRAINT ex_leave_requests_active_occupancy")
    op.execute("DROP FUNCTION ofc_leave_occupancy(date, date, text)")
    op.drop_constraint("uq_leave_requests_employee_idempotency", "leave_requests", type_="unique")
    op.drop_column("leave_requests", "idempotency_hash")
    op.drop_column("leave_requests", "idempotency_key")
