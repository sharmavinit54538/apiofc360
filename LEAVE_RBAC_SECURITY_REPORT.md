# Leave RBAC and tenant isolation

L25 fixed in part: `app/api/leaves.py:47` now ensures a user's employee profile belongs to the company in signed claims. The frontend `src/features/leaves/pages/LeavesPage.tsx:49` disables Super Admin personal queries and operational controls. Existing backend `app/api/leaves.py` checks Super Admin role, company scope, manager direct reports and HR role on the inspected routes. Targeted backend tests exercise own-company isolation, cross-company review, self-approval, manager scope and Super Admin denial.

This is not a complete security signoff. Custom role permissions, delegated approvers, attachments, reports/exports and all alternate leave routes were not fully exercised with two PostgreSQL tenants. Sensitive reasons and medical documents need independent access review. See L25 and L29 in the [master register](LEAVE_MASTER_REMEDIATION_REPORT.md).
