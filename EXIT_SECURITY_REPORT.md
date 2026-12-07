# OFC360 Exit Management Security Report (E01–E08)

- **E01–E04 (Tenant Isolation & Hierarchy)**: Verified in `app/api/exits.py` (`_tenant_context`, `_tenant_exit`, `_direct_report`, `_authorize_read`) and `app/repositories/exit_repository.py`.
- **E05 (Super Admin Operational Removal)**: `_tenant_context` and `update_clearance` explicitly reject `super_admin` (403/404).
- **E06 (Self-Approval Prevention)**: `_direct_report`, `_verify_hr_actor_tenant`, and `update_clearance` block self-approval. Verified by `test_e06_hr_cannot_approve_own_exit`.
- **E07 (Document & Asset Ownership)**: `get_exit_documents` enforces `_authorize_read`.
- **E08 (Department-Specific Clearance RBAC)**: `update_clearance` enforces `role_by_field` mapping. Verified by `test_e08_finance_cannot_approve_it_clearance`.
