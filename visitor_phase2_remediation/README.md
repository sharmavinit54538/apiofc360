# OFC360 Visitor Phase 2 remediation

This is a partial, NO-GO bundle. The approved Phase 2 product scope is not complete. Read the issue register and final signoff.

Against the audited Git HEAD, verify with `git apply --check --cached visitor_phase2_remediation.patch`. Apply the patch with `git apply visitor_phase2_remediation.patch` and copy the two new files at their packaged paths. Run `python -m pytest --noconftest -p no:cacheprovider tests/test_visitors_security.py -q`. The native disposable runner supports `init`, `provision-started`, `run`, and `stop`; see its source and the existing payroll runner. On this host `pg_ctl start` failed with restricted-token error 87; direct `postgres.exe` startup worked. Empty Alembic upgrade stopped at an existing safety guard. Do not deploy before all release gates pass.

Rollback the visitor source patch with `git apply --reverse visitor_phase2_remediation.patch` after compatibility review. No visitor migration was created, so there is no database rollback.
