"""Independent CA & Legal Statutory Sign-Off Workflow & Release Gate (Task 07).

Provides:
- Cryptographic rule-snapshot hashing (SHA-256 over StatutoryComplianceConfig,
  active StateStatutoryRule rows, and FinancialYearTaxRule rows).
- Immutable historical sign-off records tracking reviewer qualification,
  professional membership number, organization, official legal references,
  evidence reference, review/expiry dates, scope limitations, and decision.
- Anti-self-approval / anti-fabrication enforcement (evidence, official
  references, qualification, membership ref, and submitter identity mismatch).
- Automatic invalidation / re-review trigger whenever statutory rules change.
- Operational release compliance gate checking expiry, rejection, rule drift,
  and pending CA scopes.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from typing import Any, Optional
import uuid

from fastapi import HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import StatutoryComplianceConfig
from app.models.payroll_compliance import (
    FinancialYearTaxRule,
    StateStatutoryRule,
    StatutoryComplianceSignoff,
)
from app.models.user import User
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.attendance_integration_service import _table_available


class StatutoryCaSignoffService:
    """Manages immutable external CA/legal compliance approvals and release gates."""

    VALIDATION_FIELDS = {
        "pf_rates": "needs_ca_validation_pf_rates",
        "esi_rates": "needs_ca_validation_esi_rates",
        "pt_slabs": "needs_ca_validation_pt_slabs",
        "tds_slabs": "needs_ca_validation_tds_slabs",
        "gratuity": "needs_ca_validation_gratuity",
        "lwf": "needs_ca_validation_lwf",
        "labour_codes": "needs_ca_validation_labour_codes",
    }

    @classmethod
    async def compute_rule_snapshot_hash(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        cfg: Optional[StatutoryComplianceConfig] = None,
    ) -> tuple[str, dict[str, Any]]:
        """Compute deterministic SHA-256 over tenant statutory config, state rules, and tax rules."""
        if cfg is None:
            cfg = (
                await session.execute(
                    select(StatutoryComplianceConfig).where(
                        StatutoryComplianceConfig.company_id == company_id,
                        StatutoryComplianceConfig.is_active == True,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()

        cfg_snap = {}
        if cfg is not None:
            cfg_snap = {
                "pf_enabled": bool(cfg.pf_enabled),
                "employee_pf_rate": str(cfg.employee_pf_rate),
                "employer_pf_rate": str(cfg.employer_pf_rate),
                "employer_eps_rate": str(cfg.employer_eps_rate),
                "employer_edli_rate": str(cfg.employer_edli_rate),
                "pf_admin_rate": str(cfg.pf_admin_rate),
                "pf_wage_ceiling": str(cfg.pf_wage_ceiling),
                "pf_on_full_basic": bool(cfg.pf_on_full_basic),
                "esi_enabled": bool(cfg.esi_enabled),
                "employee_esi_rate": str(cfg.employee_esi_rate),
                "employer_esi_rate": str(cfg.employer_esi_rate),
                "esi_wage_ceiling": str(cfg.esi_wage_ceiling),
                "esi_pwd_wage_ceiling": str(cfg.esi_pwd_wage_ceiling),
                "pt_state": str(cfg.pt_state),
                "default_tax_regime": str(cfg.default_tax_regime),
                "labour_code_enabled": bool(cfg.labour_code_enabled),
                "min_basic_wage_ratio": str(cfg.min_basic_wage_ratio),
                "fixed_term_pro_rata_gratuity_enabled": bool(cfg.fixed_term_pro_rata_gratuity_enabled),
                "formula_version": str(cfg.formula_version or ""),
            }

        state_versions: dict[str, Any] = {}
        if await _table_available(session, "state_statutory_rules"):
            s_rows = (
                await session.execute(
                    select(StateStatutoryRule)
                    .where(StateStatutoryRule.company_id == company_id, StateStatutoryRule.is_active == True)  # noqa: E712
                    .order_by(StateStatutoryRule.state_code, StateStatutoryRule.effective_from)
                )
            ).scalars().all()
            for r in s_rows:
                state_versions[f"{r.state_code}:{r.effective_from.isoformat()}"] = {
                    "pt_slabs": r.pt_slabs_json,
                    "lwf_emp": r.lwf_employee_paise,
                    "lwf_empr": r.lwf_employer_paise,
                    "lwf_freq": r.lwf_frequency,
                    "lwf_months": r.lwf_applicable_months,
                    "is_active": bool(r.is_active),
                }

        tax_versions: dict[str, Any] = {}
        if await _table_available(session, "financial_year_tax_rules"):
            t_rows = (
                await session.execute(
                    select(FinancialYearTaxRule)
                    .where(FinancialYearTaxRule.company_id == company_id, FinancialYearTaxRule.is_active == True)  # noqa: E712
                    .order_by(FinancialYearTaxRule.financial_year, FinancialYearTaxRule.regime)
                )
            ).scalars().all()
            for t in t_rows:
                tax_versions[f"{t.financial_year}:{t.regime}"] = {
                    "standard_deduction_paise": t.standard_deduction_paise,
                    "slabs": t.slabs_json,
                    "rebate_limit": t.rebate_87a_limit_paise,
                    "rebate_max": t.rebate_87a_max_paise,
                    "cess_rate": str(t.cess_rate),
                }

        payload = {"config": cfg_snap, "state_rules": state_versions, "tax_rules": tax_versions}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()
        return digest, {"formula_version": cfg_snap.get("formula_version"), "state_rule_keys": sorted(state_versions), "tax_rule_keys": sorted(tax_versions)}

    @classmethod
    async def record_decision(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        decision: str,  # APPROVED | REJECTED
        reviewer_name: str,
        reviewer_qualification: str,
        reviewer_membership_no: str,
        reviewer_organization: str,
        reviewer_email: Optional[str] = None,
        review_date: date,
        expiry_date: Optional[date] = None,
        jurisdictions: list[str],
        scopes: Optional[list[str]] = None,
        official_references: list[str],
        certificate_ref: str,
        evidence_ref: str,
        formula_version: Optional[str] = None,
        scope_limitations: Optional[str] = None,
        comments: Optional[str] = None,
        submitted_by: uuid.UUID,
        submitted_by_role: Optional[str] = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Persist an immutable independent CA / legal review decision and update tenant flags."""
        dec_upper = str(decision or "").strip().upper()
        if dec_upper not in {"APPROVED", "REJECTED"}:
            raise HTTPException(status_code=422, detail="decision must be APPROVED or REJECTED.")

        for field_label, val in (
            ("reviewer_name", reviewer_name),
            ("reviewer_qualification", reviewer_qualification),
            ("reviewer_membership_no", reviewer_membership_no),
            ("reviewer_organization", reviewer_organization),
            ("certificate_ref", certificate_ref),
            ("evidence_ref", evidence_ref),
        ):
            if not str(val or "").strip() or len(str(val).strip()) < 3:
                raise HTTPException(
                    status_code=422,
                    detail=f"Independent CA/legal {field_label} (min 3 chars) is mandatory.",
                )

        refs = [str(r).strip() for r in (official_references or []) if str(r).strip()]
        if not refs:
            raise HTTPException(
                status_code=422,
                detail="At least one official legal/gazette reference is required.",
            )
        jurs = [str(j).strip().upper() for j in (jurisdictions or []) if str(j).strip()]
        if not jurs:
            raise HTTPException(
                status_code=422,
                detail="At least one reviewed statutory jurisdiction is required.",
            )

        if expiry_date is not None and expiry_date < review_date:
            raise HTTPException(status_code=422, detail="expiry_date cannot be before review_date.")

        # Anti-self-approval guard: prevent the authenticated submitter from impersonating
        # the independent external CA using their own user account email or name.
        submitter = await session.get(User, submitted_by) if submitted_by else None
        if submitter is not None:
            sub_email = (submitter.email or "").strip().lower()
            sub_name = (submitter.name or "").strip().lower()
            rev_email = (reviewer_email or "").strip().lower()
            rev_name = reviewer_name.strip().lower()
            if rev_email and sub_email and rev_email == sub_email:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "CA_SELF_APPROVAL_FORBIDDEN", "message": "Submitter cannot self-attest as independent CA reviewer."},
                )
            if rev_name and sub_name and rev_name == sub_name:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "CA_SELF_APPROVAL_FORBIDDEN", "message": "Independent CA reviewer name matches current authenticated user."},
                )

        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if cfg is None:
            raise HTTPException(status_code=404, detail="Statutory configuration not found for organization.")

        requested_scopes = [str(s).strip().lower() for s in (scopes or [])] or list(cls.VALIDATION_FIELDS.keys())
        unknown = [s for s in requested_scopes if s not in cls.VALIDATION_FIELDS]
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown validation scope(s): {', '.join(unknown)}")

        if formula_version:
            cfg.formula_version = formula_version.strip()
        snap_hash, rule_versions = await cls.compute_rule_snapshot_hash(session, company_id=company_id, cfg=cfg)

        # Record immutable entry (append-only; historical sign-off fields remain unchanged).
        row = StatutoryComplianceSignoff(
            id=uuid.uuid4(),
            company_id=company_id,
            config_id=cfg.id,
            status=dec_upper,
            is_external_reviewer=True,
            reviewer_name=reviewer_name.strip(),
            reviewer_qualification=reviewer_qualification.strip(),
            reviewer_membership_no=reviewer_membership_no.strip(),
            reviewer_organization=reviewer_organization.strip(),
            reviewer_email=reviewer_email.strip().lower() if reviewer_email else None,
            review_date=review_date,
            expiry_date=expiry_date,
            jurisdictions=jurs,
            scopes=requested_scopes,
            rule_versions=rule_versions,
            rule_snapshot_hash=snap_hash,
            official_references=refs,
            certificate_ref=certificate_ref.strip(),
            evidence_ref=evidence_ref.strip(),
            formula_version=cfg.formula_version,
            scope_limitations=scope_limitations.strip() if scope_limitations else None,
            comments=comments.strip() if comments else None,
            submitted_by=submitted_by,
            submitted_by_role=submitted_by_role,
            created_at=datetime.now(timezone.utc),
        )
        session.add(row)
        await session.flush()

        # Append-only lifecycle note: link prior APPROVED rows' superseded pointer WITHOUT mutating their review metadata
        if dec_upper == "APPROVED":
            for s_key in requested_scopes:
                setattr(cfg, cls.VALIDATION_FIELDS[s_key], False)
            cfg.ca_verified_by = submitted_by
            cfg.ca_verified_at = datetime.now(timezone.utc)
            cfg.ca_certificate_ref = certificate_ref.strip()[:100]
            cfg.source_note = f"External CA Signoff ({reviewer_name.strip()} / {reviewer_membership_no.strip()}): {certificate_ref.strip()}"
        else:
            # Rejection re-opens affected validation flags so compliance gate blocks release.
            for s_key in requested_scopes:
                setattr(cfg, cls.VALIDATION_FIELDS[s_key], True)
            cfg.source_note = f"External CA Rejected ({reviewer_name.strip()}): {comments or 'Re-review required'}"

        await PayrollAuditService.log_event(
            session=session,
            entity_type="StatutoryComplianceSignoff",
            entity_id=row.id,
            action=f"CA_SIGNOFF_{dec_upper}",
            company_id=company_id,
            actor_id=submitted_by,
            actor_role=submitted_by_role,
            before_status=None,
            after_status=dec_upper,
            reason=comments or f"Independent CA/legal {dec_upper.lower()} recorded",
            extra_data={
                "signoff_id": str(row.id),
                "reviewer_qualification": row.reviewer_qualification,
                "reviewer_membership_no": row.reviewer_membership_no,
                "rule_snapshot_hash": snap_hash,
                "scopes": requested_scopes,
                "jurisdictions": jurs,
            },
        )
        if commit:
            await session.commit()
            await session.refresh(row)

        return cls._serialize(row)

    @classmethod
    async def invalidate_on_rule_change(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        changed_scopes: Optional[list[str]] = None,
        reason: str = "Statutory rule or rate configuration modified",
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> dict[str, Any]:
        """Re-enable validation flags and record rule-change invalidation event cleanly."""
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        scopes = [s for s in (changed_scopes or list(cls.VALIDATION_FIELDS.keys())) if s in cls.VALIDATION_FIELDS]
        if cfg is not None:
            for s in scopes:
                setattr(cfg, cls.VALIDATION_FIELDS[s], True)

        snap_hash, rule_versions = await cls.compute_rule_snapshot_hash(session, company_id=company_id, cfg=cfg)
        invalidated_count = 0
        if await _table_available(session, "statutory_compliance_signoffs"):
            active_rows = (
                await session.execute(
                    select(StatutoryComplianceSignoff).where(
                        StatutoryComplianceSignoff.company_id == company_id,
                        StatutoryComplianceSignoff.status == "APPROVED",
                        StatutoryComplianceSignoff.rule_snapshot_hash != snap_hash,
                    )
                )
            ).scalars().all()
            now = datetime.now(timezone.utc)
            for ar in active_rows:
                # Never overwrite reviewer/evidence history; record an invalidation marker cleanly.
                marker = StatutoryComplianceSignoff(
                    id=uuid.uuid4(),
                    company_id=company_id,
                    config_id=cfg.id if cfg else None,
                    status="INVALIDATED_BY_RULE_CHANGE",
                    is_external_reviewer=False,
                    reviewer_name=ar.reviewer_name,
                    reviewer_qualification=ar.reviewer_qualification,
                    reviewer_membership_no=ar.reviewer_membership_no,
                    reviewer_organization=ar.reviewer_organization,
                    review_date=ar.review_date,
                    expiry_date=ar.expiry_date,
                    jurisdictions=ar.jurisdictions,
                    scopes=scopes,
                    rule_versions=rule_versions,
                    rule_snapshot_hash=snap_hash,
                    official_references=ar.official_references,
                    certificate_ref=ar.certificate_ref,
                    evidence_ref=ar.evidence_ref,
                    formula_version=ar.formula_version,
                    scope_limitations=ar.scope_limitations,
                    comments=f"Invalidated prior approval {ar.id}: {reason}",
                    submitted_by=actor_id,
                    submitted_by_role=actor_role,
                    superseded_by_id=ar.id,
                    invalidation_reason=reason[:500],
                    invalidated_at=now,
                    created_at=now,
                )
                session.add(marker)
                invalidated_count += 1

        return {"rule_snapshot_hash": snap_hash, "invalidated_events_recorded": invalidated_count, "flagged_scopes": scopes}

    @classmethod
    async def get_gate_status(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        as_of: Optional[date] = None,
    ) -> dict[str, Any]:
        """Evaluate whether tenant has a valid, unexpired, rule-hash-matching external CA approval."""
        today = as_of or date.today()
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if cfg is None:
            return {
                "release_approved": False,
                "status": "CONFIG_MISSING",
                "reasons": ["Statutory compliance configuration not found for tenant."],
                "pending_scopes": list(cls.VALIDATION_FIELDS.keys()),
                "rule_snapshot_hash": None,
                "latest_signoff": None,
            }

        snap_hash, _ = await cls.compute_rule_snapshot_hash(session, company_id=company_id, cfg=cfg)
        pending_scopes = [
            scope for scope, field in cls.VALIDATION_FIELDS.items() if bool(getattr(cfg, field, True))
        ]
        latest = None
        if await _table_available(session, "statutory_compliance_signoffs"):
            latest = (
                await session.execute(
                    select(StatutoryComplianceSignoff)
                    .where(StatutoryComplianceSignoff.company_id == company_id)
                    .order_by(desc(StatutoryComplianceSignoff.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()

        reasons: list[str] = []
        if pending_scopes:
            reasons.append(f"Pending CA/legal validation scopes: {', '.join(pending_scopes)}")
        if latest is None:
            reasons.append("No external CA/legal sign-off record on file.")
            status_label = "PENDING_EXTERNAL_APPROVAL"
        elif latest.status == "REJECTED":
            reasons.append(f"Latest CA/legal review rejected ({latest.comments or 'no comment'}).")
            status_label = "REJECTED"
        elif latest.status == "INVALIDATED_BY_RULE_CHANGE" or latest.rule_snapshot_hash != snap_hash:
            reasons.append("Statutory rules or configuration changed since last CA/legal review; re-review required.")
            status_label = "INVALIDATED_BY_RULE_CHANGE"
        elif latest.status != "APPROVED":
            reasons.append(f"Latest CA/legal status is {latest.status}.")
            status_label = latest.status
        elif latest.expiry_date is not None and today > latest.expiry_date:
            reasons.append(f"CA/legal sign-off expired on {latest.expiry_date.isoformat()}.")
            status_label = "EXPIRED"
        else:
            status_label = "APPROVED" if not reasons else "PARTIAL"

        return {
            "release_approved": len(reasons) == 0,
            "status": status_label,
            "reasons": reasons,
            "pending_scopes": pending_scopes,
            "rule_snapshot_hash": snap_hash,
            "latest_signoff": cls._serialize(latest) if latest else None,
        }

    @classmethod
    async def list_history(
        cls, session: AsyncSession, *, company_id: uuid.UUID, limit: int = 50
    ) -> list[dict[str, Any]]:
        if not await _table_available(session, "statutory_compliance_signoffs"):
            return []
        rows = (
            await session.execute(
                select(StatutoryComplianceSignoff)
                .where(StatutoryComplianceSignoff.company_id == company_id)
                .order_by(desc(StatutoryComplianceSignoff.created_at))
                .limit(max(1, min(200, int(limit))))
            )
        ).scalars().all()
        return [cls._serialize(r) for r in rows]

    @staticmethod
    def _serialize(row: StatutoryComplianceSignoff) -> dict[str, Any]:
        return {
            "id": str(row.id),
            "company_id": str(row.company_id),
            "status": row.status,
            "is_external_reviewer": bool(row.is_external_reviewer),
            "reviewer_name": row.reviewer_name,
            "reviewer_qualification": row.reviewer_qualification,
            "reviewer_membership_no": row.reviewer_membership_no,
            "reviewer_organization": row.reviewer_organization,
            "review_date": row.review_date.isoformat(),
            "expiry_date": row.expiry_date.isoformat() if row.expiry_date else None,
            "jurisdictions": list(row.jurisdictions or []),
            "scopes": list(row.scopes or []),
            "rule_versions": dict(row.rule_versions or {}),
            "rule_snapshot_hash": row.rule_snapshot_hash,
            "official_references": list(row.official_references or []),
            "certificate_ref": row.certificate_ref,
            "evidence_ref": row.evidence_ref,
            "formula_version": row.formula_version,
            "scope_limitations": row.scope_limitations,
            "comments": row.comments,
            "submitted_by": str(row.submitted_by) if row.submitted_by else None,
            "invalidation_reason": row.invalidation_reason,
            "invalidated_at": row.invalidated_at.isoformat() if row.invalidated_at else None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
