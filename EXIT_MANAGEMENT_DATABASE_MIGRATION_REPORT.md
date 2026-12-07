# OFC360 Exit Management Database Migration Report

- **Alembic Head:** `20261207100001`
- **Local Test DB Current:** `20261205130000`
- **Upgrade Attempt:** `python -m alembic upgrade head` failed at `20261205140000_repair_missing_registered_tables.py` with `RuntimeError: Unexpected schema drift: 8 missing tables; refusing broad repair`.
- **Action Required:** Initialize a clean disposable PostgreSQL database from `alembic upgrade head` or reconcile the 8 missing tables before running `test_end_to_end_fnf_preview_and_submission`.
