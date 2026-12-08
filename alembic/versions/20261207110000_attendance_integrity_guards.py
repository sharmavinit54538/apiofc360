"""Attendance chronology and pending correction uniqueness (preflight rejects bad data)."""
from alembic import op
import sqlalchemy as sa
revision = "20261207110000"
down_revision = "20261207100002"
branch_labels = None
depends_on = None

def upgrade():
    op.create_check_constraint("ck_attendance_punch_chronology", "attendances", "check_out_time IS NULL OR check_out_time >= check_in_time")
    op.create_index("uq_att_reg_pending_employee_day", "attendance_regularization_requests", ["company_id", "employee_id", "request_date"], unique=True, postgresql_where=sa.text("status = 'PENDING'"))

def downgrade():
    op.drop_index("uq_att_reg_pending_employee_day", table_name="attendance_regularization_requests")
    op.drop_constraint("ck_attendance_punch_chronology", "attendances", type_="check")
