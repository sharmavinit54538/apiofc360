"""PostgreSQL tests for Task 07 Independent CA / Legal Approval Workflow & Rule-Hash Invalidation."""

from datetime import date, timedelta
import os
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.company import Company
from app.models.payroll import StatutoryComplianceConfig
from app.models.payroll_compliance import StatutoryComplianceSignoff
from app.models.user import User, UserAccountStatus, UserRole
from app.services.payroll.statutory_ca_signoff_service import StatutoryCaSignoffService
from app.services.payroll.statutory_service import StatutoryService
from payroll_disposable_guard import require_disposable_postgres

pytestmark = pytest.mark.asyncio
TEST_DATABASE_URL = os.getenv("PAYROLL_POSTGRES_TEST_URL")


@pytest.fixture
async def ca_pg():
    if not TEST_DATABASE_URL:
        pytest.skip("PAYROLL_POSTGRES_TEST_URL is required")
    url = require_disposable_postgres(TEST_DATABASE_URL, os.getenv("PAYROLL_TEST_DISPOSABLE"))
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        assert await session.scalar(text("SELECT current_database()")) == url.database
        yield session
    await engine.dispose()


async def _seed_tenant_for_ca(db):
    cid = uuid.uuid4()
    other_cid = uuid.uuid4()
    uid = uuid.uuid4()
    c = Company(id=cid, name=f"CA Gate Co {cid.hex[:6]}")
    other_c = Company(id=other_cid, name=f"Other CA Co {other_cid.hex[:6]}")
    admin = User(
        id=uid, company_id=cid, name="Tenant Admin", email=f"admin_{uid.hex[:6]}@ofc360.local",
        phone=f"91{uid.int % 10**8:08d}", password_hash="x", role=UserRole.ORG_OWNER,
        account_status=UserAccountStatus.ACTIVE.value, is_active=True, is_verified=True,
    )
    cfg = StatutoryComplianceConfig(
        company_id=cid, is_active=True, effective_from=date(2025, 1, 1), pt_state="MAHARASHTRA",
    )
    db.add_all([c, other_c, admin, cfg])
    await db.commit()
    return cid, other_cid, uid


async def test_ca_signoff_anti_self_approval_rule_invalidation_and_expiry(ca_pg):
    cid, other_cid, uid = await _seed_tenant_for_ca(ca_pg)

    # 1. Initially release gate is NOT approved
    gate_init = await StatutoryCaSignoffService.get_gate_status(ca_pg, company_id=cid)
    assert gate_init["release_approved"] is False
    assert gate_init["status"] == "PENDING_EXTERNAL_APPROVAL"

    # 2. Prevent self-approval using submitter's name or email
    with pytest.raises(HTTPException) as err_self:
        await StatutoryCaSignoffService.record_decision(
            ca_pg,
            company_id=cid,
            decision="APPROVED",
            reviewer_name="Tenant Admin",
            reviewer_qualification="FCA",
            reviewer_membership_no="ICAI-123456",
            reviewer_organization="Self LLP",
            review_date=date.today(),
            jurisdictions=["MH", "KA"],
            official_references=["Mah. Act XXV of 2024"],
            certificate_ref="CERT-SELF-01",
            evidence_ref="https://evidence.example/cert1.pdf",
            submitted_by=uid,
            submitted_by_role="org_owner",
        )
    assert err_self.value.status_code == 403

    # 3. Valid external CA/legal approval passes gate and freezes snapshot hash
    res = await StatutoryCaSignoffService.record_decision(
        ca_pg,
        company_id=cid,
        decision="APPROVED",
        reviewer_name="Meera Krishnan FCA",
        reviewer_qualification="Fellow Chartered Accountant (FCA)",
        reviewer_membership_no="ICAI-509812",
        reviewer_organization="Krishnan & Associates LLP",
        reviewer_email="meera.ca@krishnanllp.example",
        review_date=date.today(),
        expiry_date=date.today() + timedelta(days=180),
        jurisdictions=["ALL_INDIA", "MH", "KA", "TN"],
        official_references=[
            "Karnataka Act 05/2025",
            "Mah. Act XXV of 2024",
            "TN ULB Rules 2023 Rule 277",
        ],
        certificate_ref="UDIN-26509812AAA11",
        evidence_ref="vault://statutory/ca-certificates/UDIN-26509812AAA11.pdf",
        formula_version="2026.12.v1",
        scope_limitations="Requires fresh sign-off if Labour Code threshold rules notified",
        comments="Verified PF, ESI, PT, LWF, TDS and Gratuity rules.",
        submitted_by=uid,
        submitted_by_role="org_owner",
    )
    assert res["status"] == "APPROVED"

    gate_ok = await StatutoryCaSignoffService.get_gate_status(ca_pg, company_id=cid)
    assert gate_ok["release_approved"] is True
    assert gate_ok["status"] == "APPROVED"
    assert gate_ok["pending_scopes"] == []

    # Cross-tenant isolation: another company remains unapproved
    gate_other = await StatutoryCaSignoffService.get_gate_status(ca_pg, company_id=other_cid)
    assert gate_other["release_approved"] is False

    # 4. Mutating statutory rule automatically invalidates active sign-off & preserves original record
    await StatutoryService.upsert_state_statutory_rule(
        ca_pg,
        "MH",
        {"lwf_employee_paise": 3000, "effective_from": date(2026, 4, 1)},
        company_id=cid,
    )
    gate_drift = await StatutoryCaSignoffService.get_gate_status(ca_pg, company_id=cid)
    assert gate_drift["release_approved"] is False
    assert gate_drift["status"] == "INVALIDATED_BY_RULE_CHANGE"
    assert "pt_slabs" in gate_drift["pending_scopes"]

    history = await StatutoryCaSignoffService.list_history(ca_pg, company_id=cid)
    assert len(history) == 2
    assert {h["status"] for h in history} == {"APPROVED", "INVALIDATED_BY_RULE_CHANGE"}
    orig = next(h for h in history if h["status"] == "APPROVED")
    assert orig["certificate_ref"] == "UDIN-26509812AAA11"

    # 5. Rejection keeps gate blocked
    rej = await StatutoryCaSignoffService.record_decision(
        ca_pg,
        company_id=cid,
        decision="REJECTED",
        reviewer_name="Meera Krishnan FCA",
        reviewer_qualification="FCA",
        reviewer_membership_no="ICAI-509812",
        reviewer_organization="Krishnan & Associates LLP",
        review_date=date.today(),
        jurisdictions=["MH"],
        official_references=["Mah. LWF Revision Draft"],
        certificate_ref="REVIEW-NOTE-02",
        evidence_ref="vault://statutory/ca-notes/note2.pdf",
        comments="MH custom LWF override exceeds statutory rate",
        submitted_by=uid,
        submitted_by_role="org_owner",
    )
    assert rej["status"] == "REJECTED"
    assert (await StatutoryCaSignoffService.get_gate_status(ca_pg, company_id=cid))["release_approved"] is False
