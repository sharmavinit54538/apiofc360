# Leave backend changes

L04: `app/services/leave_service.py:280,395` now exposes one counted entitlement with pending and available values; `app/schemas/leave.py:61` adds backward compatible fields. L04 reservation safety: application locks the allocation row at `app/services/leave_service.py:492`. L23: approval rejects actual attendance conflicts and cancellation removes only leave-created records at `app/services/leave_service.py:809,925`. L25: `app/api/leaves.py:47` checks the employee's company against the JWT company claim. `app/services/auth_service.py:96` no longer imports a nonexistent hardcoded allocation constant on registration.

Targeted pytest result: 24 passed, 0 failed, 1 async mock warning. This is not PostgreSQL or payroll integration evidence. The open high and critical issues are in the [master report](LEAVE_MASTER_REMEDIATION_REPORT.md).
