# Government Statutory Return Filing Verification Report

## Status: PASS (Draft / Export-Only Returns & Posted Payroll Reconciliation Verified; No External Portal Auto-Submission)

Implemented in [statutory_returns_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_returns_service.py), [statutory_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_service.py), and [statutory.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/statutory.py).

## 1. Safety & Portal Boundary Guarantees

- All return generators operate in strictly **`DRAFT_EXPORT_ONLY`** mode with **`auto_submitted = False`**. No automated HTTP submission to EPFO, ESIC, TRACES, Income Tax e-Filing, or State PT/LWF portals is performed.
- `_load_period_reconciliation_context` reconciles every posted `Payslip` (`employee_pf`, `employee_esi`, `professional_tax`, `tds`) against finalized `PayrollRunEmployee.deductions_breakup` snapshots in integer paise and reports `reconciled`, `reconciliation_mismatches`, and `runs_finalized_or_processed`.

## 2. Verified Return & Register Formats

| Jurisdiction / Obligation | Method & Route | Legislative Versioning / Format Verified |
| :--- | :--- | :--- |
| **PF ECR v2.0 + EDLI/EPS** | `StatutoryReturnsService.generate_pf_reconciled_ecr_package` / `GET /api/v2/payroll/statutory/pf-ecr` & `/pf-ecr/download` | `#\|~\|#` & `#~#` delimited EPFO text formats, A/c 1/2/10/21/22 breakup, strict member validation toggle, run-snapshot reconciliation |
| **ESI Monthly Return & Challan** | `GET /api/v2/payroll/statutory/esi-return` & `/esi-challan` | CSV/TXT & JSON metadata, IP wage/days/exemption consistency against stored snapshots |
| **State & Municipal PT** | `StatutoryReturnsService.generate_pt_state_return` / `GET /api/v2/payroll/statutory/returns/pt` | Grouped by state & Tamil Nadu ULB municipality (`TN ULB Rule 277 Form 14`, `Form III-B Mahagst`, `Form 5-A`, `Form 10 MPCTD`, etc.) with due dates & CSV export |
| **State LWF Returns** | `StatutoryReturnsService.generate_lwf_state_return` / `GET /api/v2/payroll/statutory/returns/lwf` | State form headers (`Form A`, `Form A-1`, `Form D`, `HLWB`, etc.), MP floor awareness, frequency, exempt reasons & CSV export |
| **TDS Quarterly Return** | `StatutoryReturnsService.generate_tds_quarterly_return` / `GET /api/v2/payroll/statutory/returns/tds-quarterly` | FY-routed: `FORM_24Q` (`Income-tax Act, 1961 Sec 192 / Rule 31A`) for `FY <= 2025-26` vs `FORM_138` (`Income-tax Act, 2025 & Rules, 2026 Sec 392`) for `Tax Year >= 2026-27` |
| **TDS Annual Certificate** | `StatutoryReturnsService.generate_tds_annual_certificate` / `POST /api/v2/payroll/statutory/form-130/generate` | FY-routed: `FORM_16` (`Rule 31`) for `FY <= 2025-26` vs `FORM_130` (`Income-tax Rules, 2026`) for `FY >= 2026-27`, PDF & structured export |
| **Gratuity Register** | `StatutoryReturnsService.generate_gratuity_return_pack` / `GET /api/v2/payroll/statutory/returns/gratuity` | Pre-Code `Payment of Gratuity Form I/L` vs post-2025-11-21 `Social Security Rules 2026 Form III/IV/V`, exempt vs taxable breakup, payment due dates & finance authorization flag |
| **Challan & Filing Calendar** | `/statutory/challan/record`, `/challan/upload`, `/filing-calendar`, `/compliance-calendar`, `/filings/{due_date_id}/track`, `/challans/archive` | Persisted `ComplianceChallan` / TRRN / Bank UTR / uploaded PDF proof and due-date tracking |

## 3. Reproducible Verification Evidence

Verified post-final-edit in Batch 1 (command exited `0`, **`386 passed`**), specifically:
- `tests/test_statutory_returns_task11.py` (verifies Form 24Q vs Form 138, Form 16 vs Form 130, TN GCC PT CSV + LWF MP CSV + PF ECR reconciliation + Gratuity register + mismatch detection)
- `tests/test_statutory_pf_esi_pt_lwf_tds_form138_130.py`
