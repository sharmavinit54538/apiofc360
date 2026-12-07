# AI Leave L28–L33 audit

Status: **PARTIAL REMEDIATION; production NO-GO**.

| Issue | Root cause | Code change | Status |
|---|---|---|---|
| L28 | Detail fetched tenant row before employee scope check; managers saw confidential reason | Scope is part of SQL predicate; manager reason and rejection text are redacted | Implemented and exercised on disposable PostgreSQL |
| L29 | Pending queue labelled deterministic rules as AI recommendations with fixed confidence | Queue now says manual review, has no confidence, and identifies deterministic source. Single analysis validates provider schema and returns `ANALYSIS_UNAVAILABLE` on failure | Implemented and exercised with stub provider |
| L30 | Forecast mixed pending with approved and used weak history as prediction | Approved, pending and qualified historical estimate are separate; no prediction with insufficient history; custom periods supported | Partial: holiday, roster and workforce coverage are incomplete |
| L31 | Trends included every status and had only monthly grouping | Approved default; status/date/type/employee/location/reporting-manager filters and daily through yearly grouping | Partial: duration is still grouped by request start; cross-period allocation remains |
| L32 | Headcount formula treated everyone as scheduled and full-day leave | Date-specific scheduled capacity uses company/shift days, holiday and effective dates; approved half days use Decimal fractions; pending impact separate | Partial: roster, geographic holidays and hour-level schedules remain |
| L33 | Core legacy leave router used only a generic auth dependency | Core router now uses the same tenant/RBAC context; executive no longer has operational scope | Partial: AI tool/cache and all secondary integrations need independent audit |

No new database migration is needed by this AI patch. L02 changes and other leave/payroll work are outside this package.

The isolated PostgreSQL AI suite passed 6/6. The combined suite recorded 12 passes and 3 failures in older Leave Management mocks, as detailed in `AI_LEAVE_TEST_RESULTS.txt`. Live provider, roster, regional holiday, performance and cache-integrity checks remain unverified. A production GO decision requires those gaps and the existing test failures to be resolved.
