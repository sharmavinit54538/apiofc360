# OFC360 Payroll CA & Legal Statutory Sign-Off Status Report (Task 07)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Workflow Engineering & PG Persistence**: **`COMPLETE`** (verified on PG 18 via `tests/test_ca_signoff_workflow.py`)
- **External Independent CA / Legal Approval**: **`PENDING_EXTERNAL_APPROVAL` (`NO-GO` until accredited CA / legal counsel submits real sign-off)**

## 1. Persistent Workflow, Anti-Self-Approval & Invalidation Architecture

| Component | File / Implementation | Behavior Verified |
| :--- | :--- | :--- |
| **Immutable Audit Model** | [`StatutoryComplianceSignoff`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_compliance.py#L280) (`statutory_compliance_signoffs`, migration `20261207100002`) | Append-only log capturing `reviewer_name`, `reviewer_qualification`, `reviewer_membership_no`, `reviewer_organization`, `reviewer_email`, `review_date`, `expiry_date`, `jurisdictions`, `scopes`, `rule_versions`, `rule_snapshot_hash`, `official_references`, `certificate_ref`, `evidence_ref`, `scope_limitations`, `submitted_by`, `superseded_by_id`, `invalidation_reason` |
| **Cryptographic Snapshot Hash** | [`StatutoryCaSignoffService.compute_rule_snapshot_hash`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_ca_signoff_service.py#L53-L135) | Deterministic SHA-256 across active `StatutoryComplianceConfig`, active tenant `StateStatutoryRule` rows, and active `FinancialYearTaxRule` rows |
| **Anti-Self-Approval Guard** | [`StatutoryCaSignoffService.record_decision`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_ca_signoff_service.py#L199-L214) | Rejects `403 CA_SELF_APPROVAL_FORBIDDEN` if authenticated submitter's name or email matches `reviewer_name` or `reviewer_email`; rejects `<3`-char qualifications/evidence or empty `official_references` with `422` |
| **Automatic Rule-Change Invalidation** | [`StatutoryCaSignoffService.invalidate_on_rule_change`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_ca_signoff_service.py#L308-L378) | Wired into `StatutoryService.update_config`, `seed_state_statutory_rules`, `upsert_state_statutory_rule`, and `upsert_financial_year_tax_rule`; automatically re-enables validation flags & records an `INVALIDATED_BY_RULE_CHANGE` marker while leaving historical `APPROVED` records untouched |
| **Release Compliance Gate** | [`StatutoryCaSignoffService.get_gate_status`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_ca_signoff_service.py#L381-L450) | Enforces `release_approved == True` only when zero `pending_scopes` exist, latest status is `APPROVED`, expiry date is valid, AND current rule snapshot hash matches approved hash; surfaced in `/api/v2/payroll/monitoring/health` (`CA_COMPLIANCE_GATE_OPEN` alert when unapproved) |
| **V2 Endpoints** | [`app/api/v2/payroll/statutory.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/statutory.py#L132-L225) | `POST /statutory/ca-signoff`, `POST /statutory/ca-signoff/external`, `GET /statutory/ca-signoff/status`, `GET /statutory/ca-signoff/history` |

## 2. Sign-Off Record Matrix (Pending Independent External Reviewers)

| Scope | Code / Formula Status | Required Reviewer Authority | Current Status |
| :--- | :--- | :--- | :--- |
| PF & EPS (`S.O. 5109(E)` ₹25k eff. 2026-09-17, EPF 2026) | Software implemented & unit/PG tested | Accredited Chartered Accountant (FCA/ACA) / Social Security Counsel | **`PENDING_EXTERNAL_APPROVAL`** |
| ESI (`0.75% / 3.25%`, PwD ceiling, contribution period lock-in) | Software implemented & tested | Accredited CA / Labour Counsel | **`PENDING_EXTERNAL_APPROVAL`** |
| All-India LWF (36 States/UTs, HR CPI, KA/MH/MP/WB revisions) | Software implemented & tested | Accredited CA / Labour Counsel | **`PENDING_EXTERNAL_APPROVAL`** |
| All-India PT (36 States/UTs, TN 25 Corporations, MP Annual, KL/PY) | Software implemented & tested | Accredited CA / Indirect-State Tax Counsel | **`PENDING_EXTERNAL_APPROVAL`** |
| TDS New/Old Regime (`Form 24Q <= FY25-26`, `Form 138 / Form 130 >= FY26-27`) | Software implemented & tested | Accredited Chartered Accountant (Tax Practice) | **`PENDING_EXTERNAL_APPROVAL`** |
| Payment of Gratuity Act & 4-Labour-Code Wage-Floor (`50%`) | Software implemented & tested | Accredited CA / Employment Counsel | **`PENDING_EXTERNAL_APPROVAL`** |

> **Honesty Statement**: Neither this agent nor automated tests certify legal statutory compliance. The production statutory release gate remains intentionally **`BLOCKED` (`NO-GO`)** until real external CA/legal attestation is submitted via `POST /api/v2/payroll/statutory/ca-signoff/external`.
