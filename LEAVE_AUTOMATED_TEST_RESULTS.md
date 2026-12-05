# Leave automated verification — 2026-12-05

| Check | Result | Evidence / limit |
| --- | --- | --- |
| Backend targeted pytest | **24 passed, 0 failed** | `.venv-payroll-verify/Scripts/python.exe -m pytest tests/test_leave_management_module.py tests/test_leave_security_regressions.py -q`; one preexisting unawaited `AsyncMock` warning. Mostly unit/mock tests. |
| Backend Python compile | Passed | `python -m compileall -q` on modified backend modules. |
| Frontend leave Vitest | **43 passed, 0 failed** | `npm test -- --run src/features/leaves/__tests__/leaves.test.tsx src/services/leavesApi.test.ts`; includes balance 12/3/9, malformed response and no-policy UI. |
| Frontend production bundle | Passed | `npm run build`; Vite built 5,864 modules. Chunk size warnings remain. |
| Frontend TypeScript project check | **Failed** | `npm run typecheck -- --pretty false` reported hundreds of errors across employees, recruitment, settings and other modules. No project signoff. |
| ESLint | Not run | Required gate pending. |
| Full backend pytest and Payroll v2 | Not run | Required gate pending. |
| PostgreSQL migration/concurrency | Not run | No disposable PostgreSQL test environment established. SQLite is not substituted. |
| Redis/Celery accrual retry | Not run | Durable accrual implementation is absent (L22). |
| Browser E2E | Not run | Synthetic two-tenant environment and accounts not established. |

The 75 mandatory scenarios were not all executed. Unverified scenarios receive no passing credit.
