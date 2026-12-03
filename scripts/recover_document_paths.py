"""Safe idempotent recovery & audit utility for stored document paths and private URLs.

Usage:
    python scripts/recover_document_paths.py --dry-run
    python scripts/recover_document_paths.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
from pathlib import Path
import re
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.exceptions import AppException  # noqa: E402
from app.db.database import AsyncSessionLocal  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.document import CompanyDocument, DocumentVersion  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.employee_document import EmployeeDocument  # noqa: E402
from app.services.storage_service import StorageService  # noqa: E402


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_recovered_file(
    storage: StorageService,
    raw_file_path: str | None,
    document_url: str | None,
    expected_hash: str | None = None,
) -> tuple[Path | None, str]:
    """Return (resolved_existing_path, classification)."""
    try:
        resolved = storage.resolve_document_path(raw_file_path, document_url=document_url)
    except AppException:
        return None, "INVALID_OR_UNSAFE_PATH"

    if resolved.is_file():
        if raw_file_path and str(Path(raw_file_path)) == str(resolved):
            return resolved, "VALID"
        return resolved, "RECOVERABLE_PATH"

    # Search authorized storage subdirectories for an exact stored basename or SHA-256 match
    candidate_names: list[str] = []
    if raw_file_path:
        tail = re.split(r"[\\/]+", raw_file_path.strip())[-1]
        if tail:
            candidate_names.append(tail)

    roots = storage.get_allowed_document_roots()
    if candidate_names:
        matches: list[Path] = []
        for root in roots:
            for name in candidate_names:
                probe = (root / name).resolve()
                if probe != root and probe.is_relative_to(root) and probe.is_file():
                    matches.append(probe)
        if len(matches) == 1:
            if expected_hash and _sha256_file(matches[0]) != expected_hash:
                return None, "PHYSICALLY_MISSING"
            return matches[0], "RECOVERABLE_BASENAME"
        if len(matches) > 1 and expected_hash:
            for m in matches:
                if _sha256_file(m) == expected_hash:
                    return m, "RECOVERABLE_BASENAME"

    return None, "PHYSICALLY_MISSING"


def _needs_private_url_migration(doc: EmployeeDocument) -> bool:
    expected = f"/api/v1/documents/employees/{doc.id}/download"
    url = (doc.document_url or "").strip()
    if not url:
        return True
    if url.startswith("/uploads/") or url.startswith("/api/documents/"):
        return True
    return False


async def run_recovery(*, apply: bool) -> dict[str, int]:
    storage = StorageService()
    stats = {
        "employee_docs_total": 0,
        "employee_docs_valid": 0,
        "employee_docs_path_recovered": 0,
        "employee_docs_url_migrated": 0,
        "employee_docs_missing_files": 0,
        "employee_docs_invalid_paths": 0,
        "company_docs_total": 0,
        "company_docs_valid": 0,
        "company_docs_path_recovered": 0,
        "company_docs_missing_files": 0,
        "versions_total": 0,
        "versions_valid": 0,
        "versions_path_recovered": 0,
        "versions_missing_files": 0,
    }
    missing_report: list[str] = []
    path_recovered_report: list[str] = []
    url_migrated_report: list[str] = []

    async with AsyncSessionLocal() as db:
        emp_res = await db.execute(
            select(EmployeeDocument, Company.name)
            .outerjoin(Employee, Employee.id == EmployeeDocument.employee_id)
            .outerjoin(Company, Company.id == Employee.company_id)
            .order_by(EmployeeDocument.created_at.desc())
        )
        emp_rows = emp_res.all()

        for doc, company_name in emp_rows:
            stats["employee_docs_total"] += 1
            comp_name = company_name or "Unknown Company"
            found_path, kind = _find_recovered_file(
                storage,
                doc.file_path,
                doc.document_url,
                expected_hash=doc.document_hash,
            )
            if kind == "VALID":
                stats["employee_docs_valid"] += 1
            elif kind in ("RECOVERABLE_PATH", "RECOVERABLE_BASENAME", "RECOVERABLE_HASH") and found_path is not None:
                stats["employee_docs_path_recovered"] += 1
                path_recovered_report.append(
                    f"[EMPLOYEE_DOC] id={doc.id} company={comp_name!r} title={doc.title!r}: "
                    f"{doc.file_path!r} -> {str(found_path)!r} ({kind})"
                )
                if apply:
                    doc.file_path = str(found_path)
            elif kind == "INVALID_OR_UNSAFE_PATH":
                stats["employee_docs_invalid_paths"] += 1
                missing_report.append(
                    f"[EMPLOYEE_DOC][INVALID_PATH] id={doc.id} company={comp_name!r} "
                    f"status={doc.status} deleted={doc.is_deleted} file_path={doc.file_path!r}"
                )
            else:
                stats["employee_docs_missing_files"] += 1
                missing_report.append(
                    f"[EMPLOYEE_DOC][MISSING_FILE] id={doc.id} company={comp_name!r} "
                    f"emp_id={doc.employee_id} status={doc.status} deleted={doc.is_deleted} "
                    f"file_name={doc.file_name!r} file_path={doc.file_path!r}"
                )

            if _needs_private_url_migration(doc):
                new_url = f"/api/v1/documents/employees/{doc.id}/download"
                stats["employee_docs_url_migrated"] += 1
                url_migrated_report.append(
                    f"[EMPLOYEE_DOC_URL] id={doc.id} company={comp_name!r}: {doc.document_url!r} -> {new_url!r}"
                )
                if apply:
                    doc.document_url = new_url

        comp_res = await db.execute(select(CompanyDocument).order_by(CompanyDocument.created_at.desc()))
        comp_docs = comp_res.scalars().all()
        for doc in comp_docs:
            stats["company_docs_total"] += 1
            found_path, kind = _find_recovered_file(storage, doc.file_path, None, expected_hash=None)
            if kind == "VALID":
                stats["company_docs_valid"] += 1
            elif kind in ("RECOVERABLE_PATH", "RECOVERABLE_BASENAME", "RECOVERABLE_HASH") and found_path is not None:
                stats["company_docs_path_recovered"] += 1
                path_recovered_report.append(
                    f"[COMPANY_DOC] id={doc.id} title={doc.title!r}: {doc.file_path!r} -> {str(found_path)!r} ({kind})"
                )
                if apply:
                    doc.file_path = str(found_path)
            else:
                stats["company_docs_missing_files"] += 1
                missing_report.append(
                    f"[COMPANY_DOC][{kind}] id={doc.id} deleted={doc.is_deleted} "
                    f"file_name={doc.file_name!r} file_path={doc.file_path!r}"
                )

        ver_res = await db.execute(select(DocumentVersion))
        versions = ver_res.scalars().all()
        for ver in versions:
            stats["versions_total"] += 1
            found_path, kind = _find_recovered_file(storage, ver.file_path, None, expected_hash=ver.document_hash)
            if kind == "VALID":
                stats["versions_valid"] += 1
            elif kind in ("RECOVERABLE_PATH", "RECOVERABLE_BASENAME", "RECOVERABLE_HASH") and found_path is not None:
                stats["versions_path_recovered"] += 1
                path_recovered_report.append(
                    f"[VERSION] id={ver.id} doc={ver.employee_doc_id} v{ver.version_number}: "
                    f"{ver.file_path!r} -> {str(found_path)!r} ({kind})"
                )
                if apply:
                    ver.file_path = str(found_path)
            else:
                stats["versions_missing_files"] += 1
                missing_report.append(
                    f"[VERSION][{kind}] id={ver.id} doc={ver.employee_doc_id} v{ver.version_number} file_path={ver.file_path!r}"
                )

        if apply:
            await db.commit()
        else:
            await db.rollback()

    mode_label = "APPLIED" if apply else "DRY-RUN"
    print(f"=== Document Path Recovery Report ({mode_label}) ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    print(f"\n--- File Path Recoveries ({len(path_recovered_report)}) ---")
    for line in path_recovered_report:
        print(" ", line)
    print(f"\n--- Private URL Migrations ({len(url_migrated_report)}) ---")
    for line in url_migrated_report[:15]:
        print(" ", line)
    if len(url_migrated_report) > 15:
        print(f"  ... ({len(url_migrated_report) - 15} more)")
    print(f"\n--- Physically Missing / Invalid Files ({len(missing_report)}) ---")
    for line in missing_report[:60]:
        print(" ", line)
    if len(missing_report) > 60:
        print(f"  ... ({len(missing_report) - 60} more)")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Safely audit and recover legacy document paths in DB.")
    parser.add_argument("--apply", action="store_true", help="Apply validated DB recovery updates.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without committing (default).")
    args = parser.parse_args()
    apply_changes = bool(args.apply and not args.dry_run)
    asyncio.run(run_recovery(apply=apply_changes))


if __name__ == "__main__":
    main()
