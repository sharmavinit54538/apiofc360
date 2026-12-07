# L02 production readiness

**PARTIALLY FIXED — do not deploy as a completed L02 fix.**

The application and proposed database constraint protect active date overlap and serialize application balance checks. Production prerequisites remain: isolated PostgreSQL migration upgrade/downgrade and concurrency tests; conflict reconciliation; permission for `btree_gist`; approved table-lock window; negative-balance and cross-year policy handling; idempotent review/cancel/background integrations; attendance and payroll consistency checks; full leave regression suite resolution; and measured stress tests. Do not mark L02 fixed until the acceptance criteria in the request are evidenced.
