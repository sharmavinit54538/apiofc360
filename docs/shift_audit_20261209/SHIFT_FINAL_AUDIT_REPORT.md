# Shift management audit — 2026-12-09

## Repository baseline

- Branch: `shift-management-remediation`; initial commit: `709ee88`.
- Initial working tree: clean. Unrelated visitor changes appeared later in the shared workspace and were not modified by this audit.
- Initial Alembic head: `20261208110000`. Current chain includes the shift guard at `20261209100000` and a concurrently added visitor revision.

## Confirmed findings and changes

- Pending shift change requests compared `end_date=None` as one day. Creation now treats it as an open interval and locks the employee row. A PostgreSQL trigger serializes and rejects overlapping pending intervals, including concurrent direct writes. The first migration attempt used `btree_gist`; local Application Control blocked its DLL, so the migration was revised to avoid that extension.
- Manager employee listing applied hierarchy filtering after `LIMIT/OFFSET`; it now filters in SQL before count and pagination, with deterministic ordering.
- Future reassignment immediately changed `Employee.shift_id`; it now waits until the effective date. Reassignment also refreshes assignment shift-version references and draft roster snapshots and refuses published/locked roster edits.
- Approval of a request targeting a draft roster entry now updates that entry in the same transaction, while changed, published, or locked entries are rejected.

## Release decision

**NO-GO — Production Blocked.** The remaining high-severity issues and mandatory PostgreSQL, Redis, dependent-module, performance, and migration-upgrade verification are not complete. The changes here are a partial remediation, not a production certification.
