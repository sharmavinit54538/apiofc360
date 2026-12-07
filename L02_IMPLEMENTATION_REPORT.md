# L02 implementation report

Status: **PARTIALLY FIXED**.

Changed `app/services/leave_service.py`, `app/repositories/leave_repository.py`, `app/api/leaves.py`, `app/models/leave.py`, `app/core/exceptions.py`, the new Alembic revision, and focused tests. Application submission now checks occupancy while holding the employee lock supplied by `assert_leave_unowned`, and returns structured overlap, balance, missing-policy and idempotency conflicts. A pending request remains the balance reservation; approval moves it into `used_days`, and rejection/cancellation release it through status changes and existing reversal logic. The API accepts `Idempotency-Key` on `/leaves/apply`; the key and payload hash are unique per employee and persisted on the leave row. A repeated key with the same payload returns the existing request; a changed payload returns 409.

Before: concurrent workers could each pass the overlap read. After migration: PostgreSQL rejects simultaneous active occupancy for one employee regardless of worker. First-half and second-half single-day requests can coexist. The migration has **not** been applied or verified on an isolated PostgreSQL database. The submitted changes do not complete cross-year policy accounting, policy-authorized negative balances, modification workflows, or idempotency for review and cancellation.

Validation: `python -m compileall -q ...` passed for changed Python files; `python -m alembic heads` reported one head, `20261207100000`; focused overlap tests passed (7 tests). The broader mocked leave run had 7 failures and 17 passes. Six failures involve existing tests' mocks of the newer financial ownership/attendance paths; one was the previous overlap test assertion, updated and passing in the focused run. See the concurrency results report.
