# L02 data reconciliation

No production records were changed or inspected. Before applying the exclusion migration, run the read-only query below against an authorized copy and review the returned IDs with tenant HR owners. Resolve conflicts using the approved leave workflow; do not delete history to make the migration pass.

```sql
SELECT e.company_id, a.employee_id, a.id AS request_a, b.id AS request_b,
       a.status AS status_a, b.status AS status_b,
       a.start_date AS start_a, a.end_date AS end_a,
       b.start_date AS start_b, b.end_date AS end_b
FROM leave_requests a
JOIN leave_requests b ON a.employee_id = b.employee_id AND a.id < b.id
JOIN employees e ON e.id = a.employee_id
WHERE a.status IN ('PENDING', 'APPROVED')
  AND b.status IN ('PENDING', 'APPROVED')
  AND a.start_date <= b.end_date AND b.start_date <= a.end_date
ORDER BY e.company_id, a.employee_id, a.start_date;
```

This query deliberately overreports complementary half days; use the proposed occupancy function after testing it on the copy to identify exact constraint conflicts. Balance, ledger, attendance, and payroll reconciliation and an authorized dry-run repair tool remain unimplemented. A production data report cannot be generated without an authorized database snapshot.
