# OFC360 Exit Database & Migration Report

- **Current Alembic Head**: `20261207100001 (head)` (verified via `python -m alembic heads`).
- **New Migrations Created**: None required for E18/E29 (existing `hr_remarks`, `last_working_date`, `notice_waived`, `notice_buyout`, `notice_period_days_served` columns reused).
- **Live Migration Execution**: NOT RUN against production or disposable PostgreSQL in this session.
