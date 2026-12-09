# OFC360 Attendance Backend — Production Release Checklist

- [x] Strict 4-role RBAC (`employee`, `manager`, `hr_admin`, `it_admin`) enforced
- [x] `super_admin`, `organization_owner`, `admin`, `executive` denied
- [x] `it_admin` denied company/team/analytics HR endpoints
- [ ] Fresh `alembic upgrade head` on PostgreSQL 18 with `btree_gist` (BLOCKED on Windows)
- [ ] Full PostgreSQL 18 concurrency & E2E regression in Linux (BLOCKED: no WSL/Docker)
- [ ] Performance benchmarks (100–50,000 employees)
