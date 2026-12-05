"""Biometric encryption key rotation & leaked profile photo audit script (A09 & A19).

Usage:
  python scripts/migrate_biometric_encryption.py --dry-run
  python scripts/migrate_biometric_encryption.py --apply

Requires ``BIOMETRIC_ENCRYPTION_KEY`` to be configured, plus any legacy keys in
``BIOMETRIC_LEGACY_ENCRYPTION_KEYS`` to re-encrypt existing employee face embeddings
with zero template loss and verify decryption round-trips before updating rows.
Also audits any ``employees.profile_photo_url`` rows polluted by private biometric
object keys (``biometric/`` or ``face_attendance/``) without automatically deleting data.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from sqlalchemy import and_, select

from app.attendance.utils.biometric_crypto import (
    BiometricDecryptionError,
    BiometricEncryptionError,
    active_biometric_key_id,
    migrate_biometric_payload,
)
from app.db.database import async_session_factory
from app.models.employee import Employee


def _is_biometric_photo_url(val: str | None) -> bool:
    if not isinstance(val, str):
        return False
    norm = val.strip()
    return (
        norm.startswith("biometric/")
        or norm.startswith("face_attendance/")
        or "/biometric/" in norm
    )


async def run_migration(*, apply_changes: bool) -> dict:
    # Validate active encryption key upfront (fail closed)
    active_key_id = active_biometric_key_id()
    report = {
        "mode": "apply" if apply_changes else "dry-run",
        "active_key_id": active_key_id,
        "enrolled_rows_scanned": 0,
        "migrated": 0,
        "already_current": 0,
        "decrypt_errors": [],
        "polluted_profile_photo_rows": [],
    }

    async with async_session_factory() as session:
        stmt = select(Employee).where(
            and_(Employee.is_deleted == False, Employee.face_embedding.isnot(None))
        )
        employees = (await session.execute(stmt)).scalars().all()
        for emp in employees:
            report["enrolled_rows_scanned"] += 1
            try:
                updated_payload, changed = migrate_biometric_payload(emp.face_embedding)
            except (BiometricDecryptionError, BiometricEncryptionError) as exc:
                report["decrypt_errors"].append(
                    {"employee_id": str(emp.id), "company_id": str(emp.company_id), "error": str(exc)}
                )
                continue

            if not changed:
                report["already_current"] += 1
            else:
                if apply_changes:
                    emp.face_embedding = updated_payload
                report["migrated"] += 1

        # Audit A19 profile_photo_url leaks (report only; do not auto-delete)
        photo_stmt = select(
            Employee.id, Employee.company_id, Employee.employee_id, Employee.profile_photo_url
        ).where(and_(Employee.is_deleted == False, Employee.profile_photo_url.isnot(None)))
        for emp_id, cid, emp_code, photo_url in (await session.execute(photo_stmt)).all():
            if _is_biometric_photo_url(photo_url):
                report["polluted_profile_photo_rows"].append(
                    {
                        "employee_id": str(emp_id),
                        "company_id": str(cid),
                        "employee_code": emp_code,
                        "profile_photo_url": photo_url,
                    }
                )

        if apply_changes:
            await session.commit()

    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate employee face embeddings to active AES-256 key and audit biometric photo URLs."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="Inspect & verify without committing updates.")
    group.add_argument("--apply", action="store_true", help="Persist re-encrypted biometric payloads.")
    args = parser.parse_args()

    try:
        report = asyncio.run(run_migration(apply_changes=bool(args.apply)))
    except BiometricEncryptionError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps(report, indent=2))
    return 1 if report["decrypt_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
