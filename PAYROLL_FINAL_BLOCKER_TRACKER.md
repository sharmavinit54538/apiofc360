# OFC360 Payroll Backend — Final Blocker Tracker

- Branch: `dev` (`C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360`)
- Scope: Backend Production Readiness & Blocker Closure only (Frontend is strictly **OUT OF SCOPE**).

| Task ID | Priority | Task Description | Current State | Owner / Target | Next Action |
| :--- | :--- | :--- | :--- | :--- | :--- |
| TASK 01 | P0 Critical | Complete Redis & Celery Production Integration | `IN_PROGRESS` | `app/workers/celery_app.py`, `app/workers/payroll_tasks.py` | Audit worker retries/timeouts/health/routing/config; note local Redis/Docker/WSL2 absence honestly as external runtime blocker |
| TASK 02 | P0 Critical | Complete Salary Payout Provider Integration | `IN_PROGRESS` | `app/services/payroll/payment_batch_service.py`, payout adapter | Implement provider-independent PayoutProviderAdapter + canonical state machine + HMAC webhook/replay/UNKNOWN safety; keep live PSP sandbox `BLOCKED` without credentials |
| TASK 03 | P0 High | Fix Global OpenAPI Generation | `IN_PROGRESS` | `app/api/v2/wellness_api.py`, `tests/test_openapi_generation.py` | Fix missing `AsyncSession` runtime import, verify all routers, serialize `/openapi.json` & `/docs`, add global regression test |
| TASK 04 | P0 Critical | Complete Alembic Migration & Schema Drift Remediation | `IN_PROGRESS` | `alembic/versions/*`, ORM `Base.metadata` | Audit fresh DB base->head, fix missing leave policy table migrations/guards, run PG Scenario A/B/C/D verification |
| TASK 05 | P0 Critical | PostgreSQL `btree_gist` & Leave Occupancy Integrity | `IN_PROGRESS` | `alembic/versions/20261207100000_leave_occupancy_exclusion.py` | Audit extension & constraint; verify Windows App Control block on `btree_gist.dll` without bypassing policy |
| TASK 06 | P0 Critical | Final Indian Statutory Compliance Verification | `IN_PROGRESS` | `app/services/payroll/pt_catalog.py`, `lwf_catalog.py`, return services | Extend Tamil Nadu ULB coverage via authoritative rules, add establishment-level LWF tests, document source URLs & circulars |
| TASK 07 | P0 Critical | Independent CA & Legal Approval Workflow | `IN_PROGRESS` | CA approval model, migration, `ca-signoff` API & release gate | Build persistent reviewer/qualification/rule-hash invalidation/immutable workflow; leave external approval pending |
| TASK 08 | P0 Critical | Final Financial Integrity Reverification | `PENDING` | Financial services & PG test suites | Audit for float arithmetic & re-verify exact paise equations post-final-edit |
| TASK 09 | P0 Critical | Production Security Hardening | `PENDING` | RBAC, JWT/disabled user/session checks, PII/bank masking, sanitization | Audit & fix confirmed security defects + add `tests/test_payroll_security_hardening.py` |
| TASK 10 | P0 High | Production Performance & Capacity Verification | `PENDING` | Disposable PG 18 benchmarks | Run 100/1k/5k/10k + multi-tenant concurrent benchmarks with latency & memory stats |
| TASK 11 | P0 High | Production Monitoring & Alerting | `PENDING` | Health, readiness, Redis/DB/Celery/queue/stuck-job telemetry | Implement actionable `/ready` & payroll monitoring checks + tests |
| TASK 12 | P0 Critical | Backup, Disaster Recovery & Deployment Safety | `PENDING` | `pg_dump` / `pg_restore` rehearsal & release checklists | Execute full PG backup + restore rehearsal on synthetic data & document RPO/RTO |
| TASK 13 | P0 Critical | Complete Final Regression Testing & Release Decision | `PENDING` | Full unit/SQLite/PG/lint/OpenAPI/migration suite | Run post-final-edit complete suite & issue 5-mode GO/NO-GO report |
