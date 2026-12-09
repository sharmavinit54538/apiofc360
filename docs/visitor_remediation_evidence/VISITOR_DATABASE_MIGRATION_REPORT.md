# Visitor Database Migration Report

- **Migration File**: `alembic/versions/20261209090000_harden_visitors_constraints_and_idempotency.py`
- **Revision**: `20261209110000` (down_revision: `20261209100000`)

## Changes
1. `uq_employees_company_id_id` on `employees(company_id, id)`
2. `visitors_host_employee_id_fkey` changed from `ON DELETE CASCADE` to `ON DELETE RESTRICT`
3. `fk_visitors_company_host_employee` composite FK `(company_id, host_employee_id) -> employees(company_id, id) ON DELETE RESTRICT`
4. `visitors.status` `server_default=sa.text("'scheduled'")`
5. Check constraints: `ck_visitors_status_valid`, `ck_visitors_checked_in_ts`, `ck_visitors_checked_out_ts`, `ck_visitors_scheduled_cancelled_ts`
6. New table: `visitor_idempotency_keys` with `uq_visitor_idempotency_tenant_user_key`
