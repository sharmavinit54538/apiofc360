# Shift issue closure matrix

| Issue ID | Severity | Root cause | Implemented fix | Changed files | Test evidence | Status |
|---|---|---|---|---|---|---|
| SH-01 | High | Pending overlap check was read-only and same-date unique index missed ranges | Employee lock, open-interval comparison, serialized PostgreSQL trigger | service, migration | Interval unit test; database concurrency pending | OPEN |
| SH-02 | High | Reassignment checked only its start date | Start-date lock guard | service | Full-period locked-payroll tests pending | OPEN |
| SH-03 | High | Reassignment changed mutable current shift for future dates | Current shift update deferred | service | Effective-date integration tests pending | OPEN |
| SH-04 | High | Reassignment retained old version ID | Target version chosen by assignment date | service | Historical/future version tests pending | OPEN |
| SH-05 | High | Approval ignored target roster entry | Draft target entry synchronized in transaction; published/locked rejected | service | Approval rollback tests pending | OPEN |
| SH-06 | High | Eligibility checked start date only | None yet | — | Full-range tests pending | OPEN |
| SH-07 | High | Collision checks inspect only interval boundaries | None yet | — | Overnight range tests pending | OPEN |
| SH-08 | Medium | Manager filtering followed pagination | Filter and count in SQL | service, router | Manager pagination integration test pending | OPEN |
| SH-09 | High | Reassignment bypasses shared assignment validation | Partial lock and target checks | service | Bypass tests pending | OPEN |
| SH-10 | High | Permanent pending request treated as one day | Open-ended interval check and database constraint | service, migration | Interval unit test; PG race pending | OPEN |
| SH-11 | High | Draft roster entries were not synchronized | Affected draft entries updated; published/locked rejected | service | Roster transaction tests pending | OPEN |

No issue is marked verified without its mandatory scenarios passing.
