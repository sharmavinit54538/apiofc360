# Leave database and migration status

No migration was added or run. Existing migrations include `alembic/versions/20261204100000_add_duration_fields_to_leave_requests.py`, `20261204100001_add_leave_attachments_table.py` and `20261204130000_merge_leave_and_payroll_heads.py`. The earlier migration report's success claims were not reproduced against a fresh or upgraded PostgreSQL database in this remediation.

L21/L22/L27/L28 require a reviewed ledger, allocation provenance, unique accrual execution records, policy versioning and a data migration plan. `app/models/employee_leave_policy.py:16`, `app/models/leave_balance.py:19` and `app/models/onboarding.py:84` currently model overlapping concepts. The distinct `LeaveBalance` source used by FnF can be stale after approval. **Migration verification incomplete; release blocked.**
