# OFC360 visitor remediation bundle

This is a partial remediation package against the exact audited Git HEAD, not a production-ready release. Read `VISITOR_FINAL_SIGNOFF_REPORT.md` first. The patch covers only the visitor router; the test file is new. No migrations were added.

Verify baseline with `git rev-parse HEAD`, then run `git apply --check visitor_remediation.patch`. Apply using `git apply visitor_remediation.patch`; copy `tests/test_visitors_security.py` into the repository. Run `python -m py_compile app/api/v1/visitors.py` and `python -m pytest --noconftest -p no:cacheprovider tests/test_visitors_security.py -q`. Run real PostgreSQL tests before any deployment.

Rollback source with `git apply --reverse visitor_remediation.patch` only after verifying no subsequent changes conflict. Do not delete visitor records or run the existing visitor migration downgrade in production.
