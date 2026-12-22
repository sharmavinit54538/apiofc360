"""Tests for Documents Management PDF optimization, HR letter data, compensation fallback, Send status, and KPI summary."""

from __future__ import annotations

import io
import os
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.repositories.document_repository import DocumentRepository  # noqa: E402
from app.services.document_service import DocumentService, get_document_service  # noqa: E402
from app.services.letter_service import dedupe_location  # noqa: E402


def test_document_routes_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v1/hr-ops/documents/generate" in routes
    assert "/api/v1/hr-ops/documents/{document_id}/send" in routes
    assert "/api/v1/documents/employees/{id}/send" in routes
    assert "/api/v1/documents/summary" in routes
    assert "/api/v2/payroll/employees/{employeeId}/compensation" in routes


def test_pdf_compression_shrinks_large_branding_images():
    from PIL import Image as PILImage

    # Create a large high-res RGBA PNG (simulating a multi-hundred KB / MB company logo)
    img = PILImage.new("RGBA", (2000, 1000), (20, 80, 160, 255))
    # Add noise/gradient so PNG isn't trivially 1-color
    px = img.load()
    for x in range(0, 2000, 4):
        for y in range(0, 1000, 4):
            px[x, y] = ((x * 7) % 256, (y * 13) % 256, ((x + y) * 3) % 256, 255)
    raw_buf = io.BytesIO()
    img.save(raw_buf, format="PNG")
    large_logo_bytes = raw_buf.getvalue()

    pdf_bytes = DocumentService._render_text_to_pdf(
        "Employment Verification Letter",
        "This is to certify that Test Employee works at Hyderabad, Telangana, India.",
        branding={
            "display_name": "Acme Corp",
            "pdf_header": {"text": "Acme Corp HQ"},
            "logo_bytes": large_logo_bytes,
            "stamp_bytes": large_logo_bytes,
        },
    )
    assert pdf_bytes.startswith(b"%PDF")
    assert len(pdf_bytes) < 100 * 1024  # Must be well under 100 KB


def test_dedupe_location_removes_repeated_segments():
    assert (
        dedupe_location("Hyderabad, Telangana, India, Hyderabad, Telangana, India")
        == "Hyderabad, Telangana, India"
    )
    assert dedupe_location("Bengaluru, Karnataka, India") == "Bengaluru, Karnataka, India"
    assert dedupe_location("") == ""


def test_hr_ops_generate_letter_dedupes_location_and_populates_annual_ctc():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    tpl_id = uuid.uuid4()
    doc_id = uuid.uuid4()

    template = SimpleNamespace(
        id=tpl_id,
        company_id=company_id,
        name="Employment Verification Letter",
        template_body="Employee: {{employee_name}}\nLocation: {{work_location}}\nAnnual CTC: {{annual_ctc}}",
    )
    emp = SimpleNamespace(
        id=emp_id,
        company_id=company_id,
        first_name="Aarav",
        last_name="Patel",
        work_location="Hyderabad, Telangana, India",
        branch="HQ",
        ctc=1800000,
        is_deleted=False,
    )
    company = SimpleNamespace(id=company_id, name="Acme Corp", company_profile={})
    saved_doc = SimpleNamespace(id=doc_id, status="PENDING")

    mock_db = AsyncMock()
    res_tpl = MagicMock()
    res_tpl.scalar_one_or_none.return_value = template
    res_emp = MagicMock()
    res_emp.scalar_one_or_none.return_value = emp
    mock_db.execute = AsyncMock(side_effect=[res_tpl, res_emp])
    mock_db.scalar = AsyncMock(return_value=company)

    captured_text = {}

    def _capture_render(title, text, branding=None):
        captured_text["text"] = text
        return b"%PDF-1.4\n%%EOF"

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "hr_admin",
    }

    try:
        with (
            patch("app.services.letter_service.resolve_employee_annual_ctc", new=AsyncMock(return_value=1800000.0)),
            patch("app.services.document_service.DocumentService._render_text_to_pdf", side_effect=_capture_render),
            patch("app.services.letter_service.LetterService.save_employee_pdf", new=AsyncMock(return_value=saved_doc)),
        ):
            client = TestClient(app)
            resp = client.post(
                "/api/v1/hr-ops/documents/generate",
                json={
                    "template_id": str(tpl_id),
                    "employee_id": str(emp_id),
                    "variables": {
                        "work_location": "Hyderabad, Telangana, India, Hyderabad, Telangana, India",
                    },
                },
            )
        assert resp.status_code == 201, resp.text
        assert "Location: Hyderabad, Telangana, India\n" in captured_text["text"]
        assert "Annual CTC: 1,800,000.00" in captured_text["text"]
        assert resp.json()["data"]["status"] == "PENDING"
    finally:
        app.dependency_overrides.clear()


def test_send_to_employee_updates_status_to_sent():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    doc_id = uuid.uuid4()

    mock_service = AsyncMock()
    mock_service.send_employee_document = AsyncMock(
        return_value=SimpleNamespace(
            id=doc_id,
            employee_id=uuid.uuid4(),
            category_id=None,
            uploaded_by=user_id,
            title="Employment Verification Letter",
            description=None,
            document_type="GENERATED",
            document_number=None,
            document_url=f"/api/v1/documents/employees/{doc_id}/download",
            preview_url=f"/api/v1/documents/employees/{doc_id}/preview",
            file_name="Employment_Verification_Letter.pdf",
            file_size=12345,
            is_verified=False,
            verified_by=None,
            verified_at=None,
            ocr_status="NOT_STARTED",
            ocr_extracted_json=None,
            ocr_confidence=None,
            ocr_validated_at=None,
            ocr_error=None,
            issue_date=None,
            expiry_date=None,
            version=1,
            status="SENT",
            visibility="PRIVATE",
            tags=None,
            last_review=None,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
    )

    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "hr_admin",
    }
    app.dependency_overrides[get_document_service] = lambda: mock_service

    try:
        client = TestClient(app)
        resp = client.post(f"/api/v1/documents/employees/{doc_id}/send")
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "SENT"
    finally:
        app.dependency_overrides.clear()


def test_compensation_endpoint_returns_fallback_instead_of_404():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    emp = SimpleNamespace(id=emp_id, company_id=company_id, ctc=1500000, is_deleted=False)

    mock_db = AsyncMock()
    res_emp = MagicMock()
    res_emp.scalar_one_or_none.return_value = emp
    mock_db.execute = AsyncMock(return_value=res_emp)

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "hr_admin",
    }

    try:
        with (
            patch("app.api.v2.payroll.employee_payroll._require_payroll_permission"),
            patch("app.api.v2.payroll.employee_payroll._authorize_employee_scope", new=AsyncMock()),
            patch(
                "app.api.v2.payroll.employee_payroll.CompensationService.get_employee_compensation",
                new=AsyncMock(side_effect=HTTPException(status_code=404, detail="Active compensation not found.")),
            ),
            patch("app.services.letter_service.resolve_employee_annual_ctc", new=AsyncMock(return_value=1500000.0)),
        ):
            client = TestClient(app)
            resp = client.get(f"/api/v2/payroll/employees/{emp_id}/compensation")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["annual_ctc"] == 1500000.0
        assert data["monthly_ctc"] == 125000.0
    finally:
        app.dependency_overrides.clear()


async def test_document_repository_summary_returns_canonical_kpi_keys():
    row = SimpleNamespace(
        total_documents=10,
        verified_documents=4,
        pending_verification=3,
        rejected_documents=1,
        requires_signature=2,
        expiring_soon=2,
        expiring_90_days=3,
        expired_documents=1,
    )
    mock_res = MagicMock()
    mock_res.one.return_value = row
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=mock_res)

    repo = DocumentRepository(mock_db)
    summary = await repo.get_summary(company_id=uuid.uuid4())
    assert summary["total"] == 10
    assert summary["pending"] == 3
    assert summary["verified"] == 4
    assert summary["rejected"] == 1
    assert summary["expiring_soon"] == 2
    assert summary["expired"] == 1
