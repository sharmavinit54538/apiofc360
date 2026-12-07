"""Payroll production monitoring, alerting, and dependency diagnostics router (Task 11).

Strictly read-only telemetry free of employee PII, salary figures, bank details,
and connection secrets. Never reports healthy when critical dependencies fail.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_READ,
    PAYROLL_REPORTS,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
)
from app.core.readiness import readiness
from app.db.database import engine, get_db_session
from app.models.payroll import PayrollRun
from app.models.payroll_models import PaymentBatch, PaymentBatchItem
from app.services.payroll.statutory_ca_signoff_service import StatutoryCaSignoffService
from app.workers.celery_app import check_celery_worker_health

router = APIRouter(tags=["Payroll v2 - Monitoring"])


@router.get("/monitoring/health", summary="Inspect payroll dependency readiness and operational alerts")
async def get_payroll_monitoring_health(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_REPORTS, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(minutes=15)

    dep_status = await readiness(engine)
    pg_version = None
    try:
        pg_version = str((await db.execute(text("SHOW server_version"))).scalar() or "")
    except Exception:
        pg_version = None

    celery_health = await asyncio.to_thread(check_celery_worker_health, 1.0)

    stuck_runs = int(
        (
            await db.scalar(
                select(func.count(PayrollRun.id)).where(
                    PayrollRun.company_id == c_uuid,
                    PayrollRun.status == "PROCESSING",
                    PayrollRun.updated_at < stale_cutoff,
                )
            )
        )
        or 0
    )
    failed_runs = int(
        (
            await db.scalar(
                select(func.count(PayrollRun.id)).where(
                    PayrollRun.company_id == c_uuid,
                    PayrollRun.status == "FAILED",
                )
            )
        )
        or 0
    )
    failed_payment_items = int(
        (
            await db.scalar(
                select(func.count(PaymentBatchItem.id)).where(
                    PaymentBatchItem.company_id == c_uuid,
                    PaymentBatchItem.status == "FAILED",
                    PaymentBatchItem.repayout_batch_id.is_(None),
                )
            )
        )
        or 0
    )
    unknown_payout_items = int(
        (
            await db.scalar(
                select(func.count(PaymentBatchItem.id)).where(
                    PaymentBatchItem.company_id == c_uuid,
                    PaymentBatchItem.status == "UNKNOWN",
                )
            )
        )
        or 0
    )
    unreconciled_batches = int(
        (
            await db.scalar(
                select(func.count(PaymentBatch.id)).where(
                    PaymentBatch.company_id == c_uuid,
                    PaymentBatch.status.in_(("SUBMITTED", "PROCESSING", "PARTIAL", "PAID", "FAILED")),
                )
            )
        )
        or 0
    )
    ca_gate = await StatutoryCaSignoffService.get_gate_status(db, company_id=c_uuid, as_of=now.date())

    alerts: list[dict[str, Any]] = []
    if dep_status.get("schema_drift"):
        alerts.append({"severity": "CRITICAL", "code": "DB_SCHEMA_DRIFT", "message": "Alembic schema drift or pending migrations detected."})
    if not dep_status.get("database"):
        alerts.append({"severity": "CRITICAL", "code": "DB_UNAVAILABLE", "message": "Database connectivity check failed."})
    if stuck_runs > 0:
        alerts.append({"severity": "HIGH", "code": "STUCK_PAYROLL_RUNS", "count": stuck_runs, "message": "One or more payroll runs stuck in PROCESSING > 15m."})
    if failed_runs > 0:
        alerts.append({"severity": "MEDIUM", "code": "FAILED_PAYROLL_RUNS", "count": failed_runs, "message": "Payroll runs in FAILED state require review."})
    if unknown_payout_items > 0:
        alerts.append({"severity": "CRITICAL", "code": "UNKNOWN_PAYOUT_ITEMS", "count": unknown_payout_items, "message": "Legacy unconfirmed payout items require manual bank-statement / UTR reconciliation before retry."})
    if failed_payment_items > 0:
        alerts.append({"severity": "MEDIUM", "code": "FAILED_PAYMENT_ITEMS", "count": failed_payment_items, "message": "Unreplaced failed salary payout items require re-payout review."})
    if not ca_gate.get("release_approved"):
        alerts.append({"severity": "HIGH", "code": "CA_COMPLIANCE_GATE_OPEN", "status": ca_gate.get("status"), "message": "Independent CA/legal approval pending or requires re-review."})

    rss_mb = None
    try:
        import psutil
        rss_mb = round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 2)
    except Exception:
        try:
            if os.name == "nt":
                import ctypes
                from ctypes import wintypes

                class _PMC(ctypes.Structure):
                    _fields_ = [
                        ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                pmc = _PMC()
                pmc.cb = ctypes.sizeof(_PMC)
                k32 = ctypes.windll.kernel32
                k32.GetCurrentProcess.restype = ctypes.c_void_p
                k32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
                k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
                handle = k32.GetCurrentProcess()
                if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                    rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 2)
            else:
                import resource
                rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)
        except Exception:
            rss_mb = None

    healthy_core = bool(dep_status.get("database") and dep_status.get("schema"))
    payload = {
        "success": True,
        "data": {
            "healthy_core": healthy_core,
            "ready": bool(dep_status.get("ready")),
            "postgresql_version": pg_version,
            "dependencies": dep_status,
            "celery": celery_health,
            "metrics": {
                "stuck_processing_runs": stuck_runs,
                "failed_runs": failed_runs,
                "failed_payment_items": failed_payment_items,
                "unknown_payout_items": unknown_payout_items,
                "unreconciled_payment_batches": unreconciled_batches,
                "ca_compliance_gate_approved": bool(ca_gate.get("release_approved")),
                "ca_compliance_gate_status": ca_gate.get("status"),
                "process_rss_mb": rss_mb,
            },
            "alerts": alerts,
            "checked_at": now.isoformat(),
        },
        "message": "Payroll monitoring telemetry retrieved",
    }
    return JSONResponse(status_code=200 if healthy_core else 503, content=payload)
