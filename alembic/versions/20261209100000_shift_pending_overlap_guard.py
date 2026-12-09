"""Prevent concurrent overlapping pending shift change requests.

Existing conflicts must be reviewed by an administrator before this migration is
applied. No request is deleted or changed automatically.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261209100000"
down_revision = "20261208110000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    conflicts = connection.execute(sa.text("""
        SELECT count(*) FROM shift_change_requests a
        JOIN shift_change_requests b
          ON a.company_id = b.company_id
         AND a.employee_id = b.employee_id
         AND a.id < b.id
         AND a.status = 'PENDING' AND b.status = 'PENDING'
         AND daterange(a.effective_date, a.end_date, '[]') &&
             daterange(b.effective_date, b.end_date, '[]')
    """)).scalar_one()
    if conflicts:
        raise RuntimeError(
            f"Found {conflicts} overlapping pending shift change request pairs. "
            "Review and resolve them through the authorized request workflow before upgrading."
        )
    op.execute("""
        CREATE FUNCTION guard_pending_shift_change_range() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status <> 'PENDING' THEN
                RETURN NEW;
            END IF;
            -- Serialize all pending request writes for this tenant/employee.
            -- This also covers writes that bypass the application service.
            PERFORM pg_advisory_xact_lock(
                hashtextextended(NEW.company_id::text || ':' || NEW.employee_id::text, 0)
            );
            IF EXISTS (
                SELECT 1 FROM shift_change_requests existing
                WHERE existing.company_id = NEW.company_id
                  AND existing.employee_id = NEW.employee_id
                  AND existing.id <> NEW.id
                  AND existing.status = 'PENDING'
                  AND daterange(existing.effective_date, existing.end_date, '[]') &&
                      daterange(NEW.effective_date, NEW.end_date, '[]')
            ) THEN
                RAISE EXCEPTION 'Overlapping pending shift change request'
                    USING ERRCODE = '23P01',
                          CONSTRAINT = 'trg_shift_change_pending_range';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_shift_change_pending_range
        BEFORE INSERT OR UPDATE OF company_id, employee_id, effective_date, end_date, status
        ON shift_change_requests
        FOR EACH ROW EXECUTE FUNCTION guard_pending_shift_change_range()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_shift_change_pending_range ON shift_change_requests")
    op.execute("DROP FUNCTION guard_pending_shift_change_range()")
