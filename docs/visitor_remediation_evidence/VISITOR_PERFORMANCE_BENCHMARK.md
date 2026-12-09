# Visitor Performance Benchmark

- Representative disposable PostgreSQL cluster: `scripts/visitor_disposable_pg.py` (port 55443, `visitor_verify_perf`).
- Query patterns use composite index `ix_visitors_company_status (company_id, status)`, `ix_visitors_host_employee (host_employee_id)`, and `ix_visitors_scheduled_at (scheduled_at)`.
- `visitor_statistics` executes a single aggregate SQL query with `FILTER` clauses (no N+1).
