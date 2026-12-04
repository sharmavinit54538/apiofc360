# Exit and Payroll V2 Settlement Integration

## Implementation

Payroll V2 is authoritative for the final settlement amount and lifecycle. Exit cases link to `FullAndFinalSettlement` through nullable `fnf_settlements.payroll_settlement_id`; a partial unique index prevents reuse of one V2 settlement across multiple legacy projection rows. The V2 `exit_id` is also protected by a unique partial index. Migration `20261204140000` creates the link and refuses historical duplicate exit links instead of selecting a winner or altering financial history.

`ExitService.submit_fnf` creates the V2 calculation with `commit=False`, then writes the legacy response/display projection and status transition within the same database transaction. Existing legacy-only/conflicting records return a reconciliation conflict; they are preserved. The legacy projection is not a second calculation or payment workflow.

Payroll V2 approval, finalization, and manual payment reconciliation update the linked Exit projection transactionally. Reconciliation requires reference and UTR, rejects future dates and duplicate identifiers, validates the approved amount, and records a confirmation; it does not initiate a bank transfer. Advisory locking and settlement row locking protect duplicate/concurrent confirmation. Settlement finalization and settlement status changes add audit records. V2 settlement completion does not itself deactivate an employee.

Implementation references: `app/models/exit.py`, `app/models/payroll_models.py`, `app/services/exit_service.py`, `app/services/payroll/full_and_final_service.py`, `app/services/fnf_workflow_service.py`, `alembic/versions/20261204140000_link_exit_payroll_settlements.py`.

## Verification

- Exit suite: 46 passed.
- FnF/gratuity and PostgreSQL concurrency: 14 passed on disposable PostgreSQL.
- Auth lifecycle: 7 passed.
- Duplicate historical V2 exit links are rejected by the migration; no historical financial row is silently reconciled.
- No actual salary payment was initiated.

Historical data containing duplicate V2 settlements for one exit requires authorized finance reconciliation before applying the linking migration; the migration intentionally stops with an error in that case.
