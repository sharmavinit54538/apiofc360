# Exit Management Regression Results

Validation run: 2026-12-04, against the local disposable PostgreSQL cluster at `127.0.0.1:55442` where database-backed tests were required. No production database or payment rail was used.

## Verified results

| Suite | Result |
|---|---:|
| `app/tests/test_exit_management.py` | 46 passed |
| `tests/test_auth_employee_login_lifecycle.py` | 7 passed |
| `tests/test_fnf_and_gratuity.py` + `tests/test_payroll_postgres_concurrency.py` | 14 passed |
| `tests/test_asset_management_comprehensive.py` + `tests/test_asset_release_security.py` | 50 passed, 3 failed on first run; after fixes `test_asset_release_security.py` 12 passed. Comprehensive suite had 41 passes in the first run. |
| `tests/test_document_preview_and_recovery.py` + `tests/test_document_management_comprehensive.py` | The initial run produced 2 passed, 9 failed, 3 setup errors; rerun with active-account fixture and elevated temp-file access is in progress. Do not treat this suite as green until the final run is recorded. |

Migration history now has one head, `20261204150000`. Upgrades from both prepared clean-install and supported-existing disposable databases to that head succeeded. `py_compile` succeeded for changed backend and test modules. Application import/router verification was started; record its completed output below when available.

## Initial failures and classification

- **Asset Super Admin expectation:** test expected tenant inventory write access (201), while the app correctly denies it (403). This contradicted the explicit security requirement. Test now expects 403; security policy was retained.
- **Asset fulfillment concurrency/rollback:** lazy access to `request.employee.user_id` raised SQLAlchemy `MissingGreenlet`. `AssetService.fulfill_asset_request` now resolves the user ID with an explicit async query in the same transaction. Regressions passed: competing fulfillment and injected rollback checks are included in the 12 passing security tests.
- **Documents: fixture state:** the synthetic users set `is_active` and `is_verified` but omitted `account_status`, whose schema default is `PENDING_EMAIL_VERIFICATION`; middleware correctly rejected them. Fixture now explicitly sets `account_status="ACTIVE"`.
- **Documents: temporary directory:** default pytest temp storage was inaccessible under the current sandbox. The retry uses a workspace-local `--basetemp`; pytest cleanup itself was denied, so an escalated retry was requested to capture the complete suite result.

The auth fixture suite confirms unique synthetic identities and passed on its isolated migrated database. The PostgreSQL payroll concurrency tests ran (not skipped) and passed, including after the attendance snapshot migration was applied.

## Remaining verification boundary

Document integration is not yet accepted as green pending its final rerun result. Frontend source is absent from this checkout, so UI/API end-to-end tests, frontend typecheck, and production build remain unverified. No deployment was performed.
