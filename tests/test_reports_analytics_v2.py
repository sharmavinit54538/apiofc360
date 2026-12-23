"""Tests for /api/v2/reports/analytics/* export endpoint and department query filtering."""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from sqlalchemy import select

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.api.v2.reports_api import get_analytics_service  # noqa: E402
from app.main import app  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.repositories.analytics_reports_repository import _apply_department_filter  # noqa: E402
from app.services.analytics_access import AnalyticsContext, require_analytics_access  # noqa: E402


def _mock_ctx() -> AnalyticsContext:
    return AnalyticsContext(
        user_id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        role="hr_admin",
        allowed_employee_ids=None,
    )


def test_analytics_export_route_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v2/reports/analytics/export" in routes
    assert "/api/v2/reports/export" in routes


def test_analytics_export_probe_and_csv_and_pdf():
    mock_service = AsyncMock()
    mock_service.export_dataset_csv = AsyncMock(return_value="Month,Headcount\nJan,5\n")
    mock_service.export_dataset_pdf = AsyncMock(return_value=b"%PDF-1.4\n%%EOF")

    app.dependency_overrides[require_analytics_access] = _mock_ctx
    app.dependency_overrides[get_analytics_service] = lambda: mock_service

    try:
        client = TestClient(app)

        # 1. Probe check
        probe_resp = client.get("/api/v2/reports/analytics/export?probe=1")
        assert probe_resp.status_code == 200, probe_resp.text
        assert probe_resp.json()["data"]["available"] is True
        assert "csv" in probe_resp.json()["data"]["formats"]

        # 2. CSV export with department filter
        csv_resp = client.get(
            "/api/v2/reports/analytics/export?dataset=headcount&department=Engineering&start_date=2026-01-01&end_date=2026-12-31"
        )
        assert csv_resp.status_code == 200, csv_resp.text
        assert "text/csv" in csv_resp.headers["content-type"]
        assert "Month,Headcount" in csv_resp.text
        assert mock_service.export_dataset_csv.call_args.kwargs["department"] == "Engineering"

        # 3. PDF export with department filter
        pdf_resp = client.get(
            "/api/v2/reports/analytics/export?dataset=department&department=Engineering&format=pdf"
        )
        assert pdf_resp.status_code == 200, pdf_resp.text
        assert pdf_resp.headers["content-type"] == "application/pdf"
        assert pdf_resp.content.startswith(b"%PDF")
        assert mock_service.export_dataset_pdf.call_args.kwargs["department"] == "Engineering"
    finally:
        app.dependency_overrides.clear()


def test_all_analytics_endpoints_forward_department_filter():
    mock_service = AsyncMock()
    mock_service.get_headcount_analytics = AsyncMock(return_value=[{"m": "Jan", "n": 3}])
    mock_service.get_department_analytics = AsyncMock(return_value=[{"name": "Engineering", "value": 3}])
    mock_service.get_tenure_analytics = AsyncMock(return_value=[{"range": "0–1y", "n": 3}])
    mock_service.get_turnover_analytics = AsyncMock(return_value=[{"period": "2026-01", "separations": 1, "headcount": 3, "rate": 33.33}])
    mock_service.get_payroll_cost_analytics = AsyncMock(return_value=[{"period": "2026-01", "total_gross": 100000.0, "total_net": 85000.0, "total_employees": 3}])
    mock_service.get_compliance_analytics = AsyncMock(return_value={"total": 2, "compliant": 2, "pending": 0, "overdue": 0, "by_type": []})

    app.dependency_overrides[require_analytics_access] = _mock_ctx
    app.dependency_overrides[get_analytics_service] = lambda: mock_service

    try:
        client = TestClient(app)
        endpoints = [
            ("/api/v2/reports/analytics/headcount", mock_service.get_headcount_analytics),
            ("/api/v2/reports/analytics/department", mock_service.get_department_analytics),
            ("/api/v2/reports/analytics/tenure", mock_service.get_tenure_analytics),
            ("/api/v2/reports/analytics/turnover", mock_service.get_turnover_analytics),
            ("/api/v2/reports/analytics/payroll-cost", mock_service.get_payroll_cost_analytics),
            ("/api/v2/reports/analytics/compliance", mock_service.get_compliance_analytics),
        ]
        for path, method_mock in endpoints:
            resp = client.get(f"{path}?department=Engineering")
            assert resp.status_code == 200, f"{path} failed: {resp.text}"
            assert method_mock.call_args.kwargs["department"] == "Engineering"

            resp_all = client.get(f"{path}?department=all")
            assert resp_all.status_code == 200
            assert method_mock.call_args.kwargs["department"] is None
    finally:
        app.dependency_overrides.clear()


def test_apply_department_filter_sql_generation():
    base = select(Employee.id)
    assert str(_apply_department_filter(base, None)) == str(base)
    assert str(_apply_department_filter(base, "all")) == str(base)

    by_name = str(_apply_department_filter(base, "Engineering"))
    assert "lower(trim(employees.department))" in by_name

    dept_uuid = str(uuid.uuid4())
    by_uuid = str(_apply_department_filter(base, dept_uuid))
    assert "employees.department_id" in by_uuid
