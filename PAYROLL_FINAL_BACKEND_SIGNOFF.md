# OFC360 Payroll Final Backend Sign-off

## Verdict: BACKEND RELEASE BLOCKED

The remediation code and achievable focused backend verification are complete for this workspace snapshot, but the release acceptance gates below are not all green. No production database or salary payment was accessed or modified.

### Finding summary

| ID | Root cause | Modified files | Regression evidence | Remaining risk | Status |
|---|---|---|---|---|---|
| P-01–P-13 | Previously documented payroll audit findings | Prior remediation files; see `PAYROLL_REMEDIATION_REPORT.md` | Current focused tests 158/158; prior controls also covered by payment, RBAC, FnF, statutory, attendance and worker suites | Frontend portion P-13 unavailable; independent legal/broker checks incomplete | PARTIALLY FIXED |
| R-14 | `employee_exits.reason` width too small | New Alembic revision | Historical upgrade and fresh upgrade/roundtrip passed | Downgrade refuses values longer than old width | FIXED |
| R-15 | ORM payroll/exit index metadata omitted deployed indexes | Payroll/exit model metadata | Payroll-dependent parity differences resolved | 19 non-payroll schema differences remain globally | FIXED |
| R-16 | Draft payment batch explicitly deleted children and relationship cascade deleted them again | Payment batch service | E2E with SQLAlchemy warning as error: 1 passed, no warning | None observed in covered flow | FIXED |
| R-17 | Stress harness omitted maker/checker identities and double-counted join-date absence | Stress harness | 10k/10k pass, 222 runs pass; annual CTC exact | Synthetic benchmark does not prove production capacity or law | FIXED (harness) |
| G-01 | Non-payroll schema parity differences | Not changed (outside payroll scope) | Full parity observed 19 diffs | Global schema gate nonzero | BLOCKED |
| G-02 | Wellness `AsyncSession` unresolved annotations prevent full OpenAPI generation | Not changed (outside payroll scope) | Failure reproduced during app OpenAPI generation | API-wide schema generation and generated clients unavailable | BLOCKED |
| G-03 | Redis-backed Celery delivery/recovery not exercised | Not changed | PostgreSQL worker recovery 10 tests pass; local SQLite broker smoke only | Production broker/pool semantics unverified | NOT VERIFIED |
| G-04 | Statutory rules not independently checked against current official effective-dated sources | No legal formula edits | PIB/EPFO source confirms PF wage ceiling ₹25,000 effective 2026-09-17; PF ECR and compliance tests passed | PF contribution/transitional rules, ESI, PT/LWF, TDS, gratuity and legal review remain unverified | PARTIALLY FIXED |
| G-05 | Frontend unavailable; empty mark-paid request cannot reconcile payment | No frontend edits | Backend API schema and payment reconciliation tests | UI integration/build/payment evidence workflow unverified | BLOCKED |

### Verification snapshot

- Alembic single head: `20261205100000`.
- Historical and clean PostgreSQL migration paths, downgrade and re-upgrade: passed on disposable PostgreSQL 18.
- Focused PostgreSQL regression set: 158 passed, 0 failed/errors/skipped; batch4: 10 passed; warning-as-error payment E2E: 1 passed. Runs overlap; counts are not additive.
- Corrected PostgreSQL scale run: 10,000/10,000 scenarios and 222 runs passed; 166.024 sec engine time; annual CTC zero variance.
- Payroll-dependent schema discrepancies fixed; full global parity still has 19 non-payroll differences.
- Global lint: 36 unrelated findings. Full OpenAPI generation: blocked by four unrelated wellness route annotations.
- Redis integration (runtime check found no local Redis/Docker service), full independent statutory legal review, frontend build/contract integration: not verified.

### Tested snapshot and release gate

Migration head is verified against the working tree. This workspace has uncommitted changes, including unrelated edits to `app/api/v2/performance_api.py` and `app/routers/performance.py`, which were preserved and are not part of this payroll remediation. The focused payroll verification was run against the same current payroll implementation; capture and review the final complete working-tree diff before creating a release commit. Do not approve production deployment until the blocked and unverified gates above are resolved or formally accepted by the responsible owners.

### Statutory source verification update - 2026-12-05

Official Gazette S.O. 5109(E) and EPF Scheme 2026 paragraphs 18(3) and 18(5) now substantiate the 17 September 2026 ceiling change, the cap on employer/employee contributions and nearest-rupee rounding. `PAYROLL_STATUTORY_COMPLIANCE_REPORT.md` records these sources. Full statutory sign-off remains incomplete because employee-specific transition/option handling and ESI, state PT/LWF, TDS and gratuity are not comprehensively verified.
