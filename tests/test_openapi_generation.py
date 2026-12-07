"""Global OpenAPI schema generation, serialization, docs, and Payroll v2 route tests (Task 03)."""

from collections import Counter
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v2.payroll.router import router as payroll_v2_router
from app.core.config import settings
from app.main import create_app


def test_global_openapi_generation_and_json_serialization(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_DOCS", True)
    app = create_app()
    spec = app.openapi()

    assert isinstance(spec, dict)
    assert len(spec.get("paths", {})) >= 2000
    assert len(spec.get("components", {}).get("schemas", {})) >= 1500

    # Ensure no unresolved ForwardRef strings leaked into serialized OpenAPI schema
    raw_json = json.dumps(spec)
    assert "ForwardRef(" not in raw_json

    # Payroll v2 endpoints must have zero duplicate operation IDs
    payroll_op_ids = [
        op.get("operationId")
        for path, methods in spec["paths"].items()
        if "/api/v2/payroll" in path
        for op in methods.values()
        if isinstance(op, dict) and op.get("operationId")
    ]
    dup_payroll = [k for k, v in Counter(payroll_op_ids).items() if v > 1]
    assert dup_payroll == []

    # Verify /openapi.json and /docs return 200 when docs enabled
    with TestClient(app) as client:
        openapi_resp = client.get("/openapi.json")
        docs_resp = client.get("/docs")
    assert openapi_resp.status_code == 200
    assert "/api/v2/payroll/statutory/config" in openapi_resp.json()["paths"]
    assert docs_resp.status_code == 200
    assert "SwaggerUIBundle" in docs_resp.text


def test_isolated_payroll_v2_router_openapi_paths():
    sub = FastAPI()
    sub.include_router(payroll_v2_router, prefix="/api/v2")
    spec = sub.openapi()
    assert len(spec["paths"]) >= 206
    for required in (
        "/api/v2/payroll/statutory/ca-signoff",
        "/api/v2/payroll/statutory/form11/{employee_id}",
        "/api/v2/payroll/statutory/international-worker/{employee_id}",
        "/api/v2/payroll/statutory/higher-pension/{employee_id}",
        "/api/v2/payroll/statutory/returns/pt",
        "/api/v2/payroll/statutory/returns/lwf",
        "/api/v2/payroll/statutory/returns/tds-quarterly",
        "/api/v2/payroll/statutory/returns/gratuity",
        "/api/v2/payroll/payment-batches/capabilities",
        "/api/v2/payroll/payment-batches/{batchId}/bank-file",
        "/api/v2/payroll/payment-batches/{batchId}/reconcile",
        "/api/v2/payroll/full-and-final/{fnfId}/finalize",
    ):
        assert required in spec["paths"]

    # Retired direct PSP payout and webhook routes must not appear in published OpenAPI
    for retired in (
        "/api/v2/payroll/payment-batches/{batchId}/dispatch-psp",
        "/api/v2/payroll/payment-batches/{batchId}/sync-psp-status",
        "/api/v2/payroll/payment-batches/webhooks/{provider}",
    ):
        assert retired not in spec["paths"]
