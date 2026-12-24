"""Tests for POST /api/v1/document-templates/{id}/generate placeholder substitution."""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.api.templates import get_document_service  # noqa: E402
from app.core.rbac import require_tenant_admin  # noqa: E402
from app.main import app  # noqa: E402
from app.services.document_service import DocumentService  # noqa: E402


def _make_doc_service(template_body: str, company_id: uuid.UUID, emp_id: uuid.UUID):
    template = SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        name="Employment Verification Letter",
        template_body=template_body,
    )
    emp = SimpleNamespace(
        id=emp_id,
        company_id=company_id,
        first_name="Ruble",
        last_name="Thakur",
        employee_id="EMP001",
        email="rublethakur14@ofc360.com",
        department="Engineering",
        designation="QA Engineer",
        joining_date=date(2024, 1, 15),
        basic_salary=Decimal("1200000"),
        ctc=Decimal("1200000"),
        reporting_manager_id=None,
        manager_id=None,
        work_location="Hyderabad, Telangana, India",
        branch="Hyderabad",
    )
    company = SimpleNamespace(
        id=company_id,
        name="OFC360 Tech",
        company_profile={"address": "HITEC City, Hyderabad, Telangana"},
    )

    mock_session = AsyncMock()
    comp_result = MagicMock()
    comp_result.scalar_one_or_none.return_value = company
    mock_session.execute = AsyncMock(return_value=comp_result)

    svc = DocumentService.__new__(DocumentService)
    svc.session = mock_session
    svc.repo = AsyncMock()
    svc.repo.get_template_by_id = AsyncMock(return_value=template)
    svc.employee_repo = AsyncMock()
    svc.employee_repo.get_by_id = AsyncMock(return_value=emp)
    return svc


def test_generate_document_substitutes_all_request_and_default_placeholders():
    company_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    tmpl_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    template_body = (
        "To: {{recipient_org}}\n"
        "Employee: {{employee_name}} ({{email}})\n"
        "Effective Date: {{effective_date}}\n"
        "CTC: {{ctc}}\n"
        "Purpose: {{purpose}}\n"
        "Company: {{company_name}}, {{company_address}}\n"
        "Extra: {{custom_note}}"
    )
    svc = _make_doc_service(template_body, company_id, emp_id)

    app.dependency_overrides[require_tenant_admin] = lambda: claims
    app.dependency_overrides[get_document_service] = lambda: svc
    try:
        client = TestClient(app)
        # 1) Top-level variables + fields
        resp = client.post(
            f"/api/v1/document-templates/{tmpl_id}/generate",
            json={
                "employee_id": str(emp_id),
                "recipient_org": "HDFC Bank",
                "purpose": "Home Loan",
                "effective_date": "2026-12-24",
                "fields": {"custom_note": "Verified"},
            },
        )
        assert resp.status_code == 200, resp.text
        content = resp.json()["data"]["content"]
        assert "{{" not in content and "}}" not in content
        assert "HDFC Bank" in content
        assert "Home Loan" in content
        assert "2026-12-24" in content
        assert "rublethakur14@ofc360.com" in content
        assert "1200000.00" in content
        assert "HITEC City, Hyderabad, Telangana" in content
        assert "Verified" in content

        # 2) Without optional extra fields: defaults populate cleanly with zero raw {{...}}
        resp2 = client.post(
            f"/api/v1/document-templates/{tmpl_id}/generate",
            json={"employee_id": str(emp_id)},
        )
        assert resp2.status_code == 200, resp2.text
        content2 = resp2.json()["data"]["content"]
        assert "{{" not in content2 and "}}" not in content2
        assert "To Whom It May Concern" in content2
        assert "Employment Verification" in content2
    finally:
        app.dependency_overrides.clear()
