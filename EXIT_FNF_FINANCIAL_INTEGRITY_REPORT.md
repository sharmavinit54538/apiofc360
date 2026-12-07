# OFC360 Full & Final Settlement Financial Integrity Report (E38–E48)

- **Decimal / Paise Precision**: `FnfCalculationService` uses `Decimal` and integer paise (`_paise` fields).
- **Payment & Reconciliation Guards**: Verified in `app/tests/test_exit_management.py` (`TestExitSecurityAndPaymentGuards`).
- **Remaining Baseline Failures**:
  1. `test_submit_fnf_sets_pending`: `legacy_projection.other_deductions` returned `Decimal('18')` instead of `Decimal('23')`.
  2. `test_notice_days_from_attendance_not_calendar`: `MockEmployeeAttendance` in test fixture lacks `company_id`.
  3. `test_pending_salary_from_unpaid_runs`: `gross_earnings_paise` returned `20192308` instead of `0`.
