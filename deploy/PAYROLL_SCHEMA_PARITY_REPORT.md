# OFC360 Payroll — Schema Parity Report

- **Command 1:** `python scripts/check_schema.py`
  - `Total Models in Codebase: 415`
  - `Tables Found in Database: 416` (`415` model tables + `alembic_version`)
  - `Matched Models with DB Table: 415`
  - Result: **`[OK] SUCCESS: All model tables and columns exist in the database.`**
- **Command 2:** `python scripts/schema_diff.py` & `pytest tests/test_migrations_match_models.py`
  - **Payroll Schema Differences:** **0**
  - **Non-Payroll Schema Differences:** **25** across 13 non-payroll tables/entities:
    - `applications`: `city`, `country`, `state` server default `None` vs `''` (3)
    - `asset_damage_reports`: `status` server default + `ix_asset_damage_reports_status` index (2)
    - `asset_requests`: `ix_asset_requests_status` index (1)
    - `asset_returns`: `uq_exit_asset_return` `TRIM(BOTH FROM ...)` expression formatting (2)
    - `branches`: `ix_branches_company_id`, `ix_branches_legal_entity_id` indexes (2)
    - `departmental_clearances`: `uq_exit_department_clearance` `TRIM(BOTH FROM ...)` expression formatting (2)
    - `employees`: `ix_employees_branch_id`, `ix_employees_legal_entity_id` indexes (2)
    - `exit_documents`: `uq_exit_document_standard_letter` `TRIM(BOTH FROM ...)` expression formatting (2)
    - `interview_invitations`: 5 server defaults (`status`, `device_check_completed`, `consent_given`, `reconnect_count`, `max_reconnects`) (5)
    - `legal_entities`: `ix_legal_entities_company_id` index (1)
    - `managers`: `can_manage_announcements` column comment (1)
    - `users`: `ux_single_platform_owner` partial unique index (1)
    - `visitors`: `status` server default (1)

