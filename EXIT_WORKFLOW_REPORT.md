# OFC360 Exit Management Workflow Report (E09–E37)

- **E09–E17**: Duplicate resignation prevention, re-application after rejection, state machine transitions (`app/core/exit_state_machine.py`), and HR/Manager approval workflows verified in `app/tests/test_exit_management.py`.
- **E18 (Notice Period Extension, Waiver, Buyout)**: Implemented `NoticePeriodAdjustmentRequest` in `app/schemas/exit.py`, `adjust_notice_period` in `app/services/exit_service.py`, and `PATCH /exits/{id}/notice-period` in `app/api/exits.py`. Verified by `test_e18_adjust_notice_period_extension_and_buyout` and `test_e18_adjust_notice_period_rejects_terminal_exit`.
- **E29 (Knowledge Transfer Recipient Validation)**: Added tenant, active-status, and non-self validation in `complete_kt` (`app/services/exit_service.py`). Verified by `test_e29_complete_kt_rejects_self_handover` and `test_e29_complete_kt_rejects_cross_tenant_recipient`.
