# OFC360 Payroll — Linux Environment Report

- **Date:** 2026-12-07
- **Git Branch:** `dev`
- **Git Commit:** `ff8a1556cf59c68bebddc1ac6866b1b7aa58ba2d`
- **Host OS:** `Linux rohit 7.0.0-44-generic #44~24.04.1-Ubuntu SMP PREEMPT_DYNAMIC x86_64`
- **CPU / Memory:** 8 vCPUs (`Intel(R) Core(TM) i7-8650U CPU @ 1.90GHz`), 15 GiB RAM, 11 GiB Swap
- **Docker / Compose:** Docker `29.10.1`, Docker Compose `v5.8.1`
- **Python (Isolated Test Venv):** Python `3.11.15` (`pytest 9.2.0`, `alembic 1.20.1`, `celery 5.7.0`, `asyncpg 0.32.0`, `redis 8.2.0`, `dlib 20.0.1`)
- **PostgreSQL (Isolated Container):** `postgres:18-alpine` -> `PostgreSQL 18.7` on `127.0.0.1:55432`, disposable DB `payroll_verify_f0d28ca51a70`
- **Redis (Isolated Container):** `redis:7-alpine` -> `Redis server v=7.4.12` on `127.0.0.1:56379` (authenticated, AOF enabled)

## Compose Defect Found & Fixed
- `deploy/docker-compose.payroll.yml` originally mounted `pgdata_payroll:/var/lib/postgresql/data` on `postgres:18-alpine`, which fails to boot on PostgreSQL 18+ (`Error: in 18+, these Docker images are configured to store database data in a format which is compatible with "pg_ctlcluster"`).
- Fixed volume mount to `pgdata_payroll:/var/lib/postgresql`, after which `postgres:18-alpine` booted healthy.

