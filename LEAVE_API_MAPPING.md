# Leave API mapping

| Frontend call | Backend route | Contract verified in code | State |
| --- | --- | --- | --- |
| `GET /leaves/balances` | `app/api/leaves.py:69` | `APIResponse[list[LeaveBalanceResponse]]`; total, used, remaining, pending, available | Parsing fixed; live integration unverified |
| `GET /leaves/balances/detailed` | `app/api/leaves.py:90` | Detailed components | Calculator simplified; historical ledger incomplete |
| `GET /leaves/balances/{employee_id}` | `app/api/leaves.py:217` | HR/manager scoped balance | Parsing fixed; RBAC broader audit needed |
| `POST /leaves/apply` | `app/api/leaves.py:108` | Created leave in `data` | Parsing fixed; no preview/idempotency key |
| `GET /leaves/history` | `app/api/leaves.py:134` | `data` list and `meta` | Pagination parsing fixed |
| `GET /leaves/pending` | `app/api/leaves.py:163` | `data` list and `meta` | Parsing fixed |
| `GET /leaves/employees` | `app/api/leaves.py:191` | HR scoped list | Frontend list parsing fixed |
| `GET /leaves/requests` | `app/api/leaves.py:259` | Filtered list; `search` query | Frontend test aligned to route |
| `POST /leaves/{id}/review` | `app/api/leaves.py:307` | Approved/rejected leave in `data` | Parsing fixed; multi-level acceptance unverified |
| `POST /leaves/{id}/cancel` | `app/api/leaves.py:341` | Cancelled leave in `data` | Parsing fixed; payroll correction unverified |

The common frontend `apiRequest` returns `response.data`, so leave methods must not expect an Axios response wrapper. No live OpenAPI artifact was regenerated; route mapping is from source inspection.
