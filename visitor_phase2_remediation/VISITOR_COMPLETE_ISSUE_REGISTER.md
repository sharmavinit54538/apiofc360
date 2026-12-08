# Visitor complete issue register

Audited source baseline: `86eadde763f26ef9bd6fa53997e4f41ec8c435c7`. These are issue classifications, not claims of production verification. `PARTIALLY FIXED` means a source change exists but required verification or related capability remains incomplete.

| ID | Severity | Root cause / finding | Affected source | Status |
|---|---|---|---|---|
| V01 | Medium | Registration fields incomplete; bounded legacy fields exist | `app/api/v1/visitors.py:65` | PARTIALLY FIXED |
| V02 | Medium | Scheduled registration exists; appointment policy absent | `app/api/v1/visitors.py:255` | PARTIALLY FIXED |
| V03 | Medium | Walk-in actor, branch and timestamp fields absent | `app/models/visitor.py:18` | OPEN |
| V04 | High | Check-in exists; row lock added, location authorization absent | `app/api/v1/visitors.py:494` | PARTIALLY FIXED |
| V05 | Medium | Checkout exists; row lock added, duration not exposed | `app/api/v1/visitors.py:550` | PARTIALLY FIXED |
| V06 | Medium | Only four statuses implemented; no complete transition matrix | `app/models/visitor.py:18` | OPEN |
| V07 | High | Overbroad phone duplicate rule removed; idempotency absent | `app/api/v1/visitors.py:255` | PARTIALLY FIXED |
| V08 | High | Tenant and active host checks added; exit-date policy unverified | `app/api/v1/visitors.py:50` | PARTIALLY FIXED |
| V09 | Medium | Approval operations and policy absent | `app/api/v1/visitors.py:151` | OPEN |
| V10 | Medium | Pass generation and verification absent | `app/api/v1/visitors.py:151` | OPEN |
| V11 | Medium | Filtered paginated list exists; department/location/sort absent | `app/api/v1/visitors.py:156` | PARTIALLY FIXED |
| V12 | Medium | Database-backed core statistics added; pending, overdue, expired and no-show metrics absent | `app/api/v1/visitors.py` | PARTIALLY FIXED |
| V13 | Medium | Configurable category model/API absent | `app/models/visitor.py:18` | OPEN |
| V14 | Medium | Visitor branch/location not modeled | `app/models/visitor.py:18` | OPEN |
| V15 | Medium | Aware timestamp validation added; office timezone unavailable | `app/api/v1/visitors.py:267` | PARTIALLY FIXED |
| V16 | Medium | Overdue query and alert absent | `app/api/v1/visitors.py:151` | OPEN |
| V17 | Medium | Cancellation now preserves record; expiration absent | `app/api/v1/visitors.py:459` | PARTIALLY FIXED |
| V18 | Medium | Visitor notification integration absent | `app/api/v1/visitors.py:151` | OPEN |
| V19 | Critical | Company predicates exist; two-tenant database test absent | `app/api/v1/visitors.py:156` | PARTIALLY FIXED |
| V20 | Critical | Current user membership and database role/permission resolution added; all-role PostgreSQL verification absent | `app/api/v1/visitors.py:29` | PARTIALLY FIXED |
| V21 | Critical | Visitor IDs scoped; host scope added; location scope absent | `app/api/v1/visitors.py:329` | PARTIALLY FIXED |
| V22 | High | Identity collection disabled; legacy plaintext storage/retention remain | `app/models/visitor.py:18` | PARTIALLY FIXED |
| V23 | Medium | Schema forbids extra fields; no visitor upload routes | `app/api/v1/visitors.py:63` | PARTIALLY FIXED |
| V24 | High | Auth exists; visitor rate limit/replay guard absent | `app/api/v1/visitors.py:255` | OPEN |
| V25 | High | Row locks added; concurrent PostgreSQL proof absent | `app/api/v1/visitors.py:394` | PARTIALLY FIXED |
| V26 | High | Transactional visitor audit trail absent | `app/models/visitor.py:18` | OPEN |
| V27 | High | Base table has FKs/indexes; state constraints absent | `alembic/versions/7489259cd72d_create_visitors_table_and_align_model_.py:28` | OPEN |
| V28 | Medium | Seven canonical routes mapped; required routes missing | `app/api/v1/visitors.py:151` | PARTIALLY FIXED |
| V29 | Medium | Report and export routes absent | `app/api/v1/visitors.py:151` | OPEN |
| V30 | Medium | No 100/1k/10k/100k PostgreSQL benchmark run | `app/api/v1/visitors.py:156` | BLOCKED |
| V31 | High | Completed visit was physically deleted | `app/api/v1/visitors.py:459` | PARTIALLY FIXED |
| V32 | Critical | All tenant users could read visitor PII | `app/api/v1/visitors.py:26` | PARTIALLY FIXED |
| V33 | Medium | Date-to filter excluded visits after midnight | `app/api/v1/visitors.py:156` | PARTIALLY FIXED |

## Reproduction, change and verification

- V19–V21/V32: Authenticate as an ordinary employee, then change a visitor ID or list all visitors. Previously, only company ID restricted the result. The patch adds actor host scope, current database membership and action permission checks, and a platform-admin deny rule. `python -m pytest --noconftest -p no:cacheprovider tests/test_visitors_security.py -q` passed 8 focused tests in Phase 2; two-tenant PostgreSQL API tests remain unrun.
- V25: Send simultaneous check-in or checkout requests for one ID. The previous read and write were unlocked. The patch uses `SELECT ... FOR UPDATE`; run real parallel PostgreSQL clients to verify exactly one transition commits. That verification remains open.
- V31: Delete a checked-out visit. Previously the row was removed. The route now cancels scheduled visits and rejects other states, retaining history. Run a PostgreSQL API lifecycle test; unrun.
- V33: Filter `date_to` for a visit later on that date. Previously the upper bound was midnight. The patch uses the next day's exclusive midnight in UTC. Organization timezone support remains open.
- All other items: Reproduce by inspecting the named route/model and attempting the specified operation, then add API and PostgreSQL tests before upgrading status. No unobserved test is counted as passed.

## Remaining limitations

Location, approval, audit, notification, idempotency, pass, report, retention and performance capabilities are still incomplete. Dashboard metrics are partial. No visitor migration has been written or verified.

## Phase 2 verification update

Product scope is now approved. The remaining schema and workflow work is open because it has not been implemented or verified, not because product decisions are missing. PostgreSQL 18 was started in an isolated loopback cluster using `scripts/visitor_disposable_pg.py`. Empty-database `alembic upgrade head` failed at the pre-existing `20261205140000_repair_missing_registered_tables.py` guard: 12 registered tables were missing and the migration refused broad repair. The guard was preserved. No visitor schema migration was created or executed. The new statistics endpoint supplies real counts for existing statuses but cannot supply metrics requiring absent lifecycle and expected-departure fields.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
