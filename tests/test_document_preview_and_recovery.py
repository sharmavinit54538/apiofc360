"""Comprehensive backend tests for secure document path resolution, inline preview, RBAC, tenant isolation, and verification workflow."""

from __future__ import annotations

from datetime import date
import io
import os
from pathlib import Path
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.utils.jwt import create_access_token
from app.db.database import AsyncSessionLocal
from app.main import app
from app.models.company import Company
from app.models.document import DocumentAuditLog, DocumentCategory, DocumentVerification
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.user import User, UserRole
from app.services.storage_service import StorageService


def _minimal_pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF"


def _minimal_png() -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"


def _minimal_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00\xff\xd9"


def _minimal_docx() -> bytes:
    return b"PK\x03\x04\x14\x00\x06\x00\x08\x00\x00\x00!\x00mockdocxcontent"


async def _seed_actor(
    session,
    *,
    company_id: uuid.UUID,
    role: str,
) -> dict:
    uid = uuid.uuid4()
    eid = uuid.uuid4()
    email = f"{role}_{uid.hex[:8]}@docpreview.test"
    phone_10 = f"97{(uid.int % 100000000):08d}"

    emp = Employee(
        id=eid,
        user_id=uid,
        company_id=company_id,
        employee_id=f"DP-{eid.hex[:6]}",
        first_name="Preview",
        last_name=role.upper(),
        personal_email=email,
        company_email=email,
        phone=phone_10,
        department="Engineering",
        branch="Bengaluru",
        designation="Engineer",
        joining_date=date(2025, 1, 1),
        status="ACTIVE",
        is_active=True,
    )
    session.add(emp)

    user = User(
        id=uid,
        company_id=company_id,
        name=f"Preview {role} {uid.hex[:4]}",
        email=email,
        phone=phone_10,
        password_hash=hash_password("Password#123"),
        role=UserRole(role),
        is_active=True,
        is_verified=True,
        account_status="ACTIVE",
    )
    session.add(user)
    await session.flush()

    token = create_access_token(user_id=uid, role=role, company_id=company_id, email=email)
    return {"uid": uid, "eid": eid, "headers": {"Authorization": f"Bearer {token}"}}


def test_storage_service_path_resolution_and_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Validate pathlib-based resolution for authorized subdirs, legacy paths, missing files, traversal, and symlink escapes."""
    upload_root = tmp_path / "uploads"
    docs_dir = upload_root / "documents"
    onb_dir = upload_root / "onboarding_documents"
    mob_dir = upload_root / "mobile-documents"
    avatars_dir = upload_root / "avatars"
    outside_dir = tmp_path / "outside"
    for d in (docs_dir, onb_dir, mob_dir, avatars_dir, outside_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_root))
    storage = StorageService()

    doc_file = docs_dir / "doc1.pdf"
    doc_file.write_bytes(_minimal_pdf())
    onb_file = onb_dir / "pan_123.png"
    onb_file.write_bytes(_minimal_png())
    mob_file = mob_dir / "cam_456.jpg"
    mob_file.write_bytes(_minimal_jpeg())
    avatar_file = avatars_dir / "avatar.png"
    avatar_file.write_bytes(_minimal_png())
    secret_file = outside_dir / "secrets.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    # 1. Valid authorized directories resolve safely
    assert storage.resolve_existing_document_file(str(doc_file)) == doc_file.resolve()
    assert storage.resolve_existing_document_file(str(onb_file)) == onb_file.resolve()
    assert storage.resolve_existing_document_file(str(mob_file)) == mob_file.resolve()

    # 2. Relative storage hints (forward/backward slash) resolve safely
    assert storage.resolve_existing_document_file("uploads/onboarding_documents/pan_123.png") == onb_file.resolve()
    assert storage.resolve_existing_document_file(r"onboarding_documents\pan_123.png") == onb_file.resolve()
    assert storage.resolve_existing_document_file("pan_123.png") == onb_file.resolve()

    # 3. Legacy moved-workspace path resolves to current upload root (present or clean 404 when missing)
    assert storage.resolve_existing_document_file(r"D:\new\uploads\onboarding_documents\pan_123.png") == onb_file.resolve()
    assert storage.resolve_existing_document_file("/old/var/uploads/documents/doc1.pdf") == doc_file.resolve()

    with pytest.raises(AppException) as missing_exc:
        storage.resolve_existing_document_file(r"D:\new\uploads\onboarding_documents\does_not_exist.pdf")
    assert missing_exc.value.status_code == 404
    assert "missing from storage" in missing_exc.value.message.lower()

    # 4. Path traversal, null bytes, UNC paths, off-root files, and unauthorized subdirs remain blocked (400)
    malicious_inputs = [
        "../../outside/secrets.txt",
        r"..\..\outside\secrets.txt",
        "%2e%2e/%2e%2e/outside/secrets.txt",
        "doc1.pdf\x00.png",
        str(secret_file),
        str(avatar_file),
        "uploads/avatars/avatar.png",
        r"\\attacker\share\doc.pdf",
        str(docs_dir),  # directory itself is blocked
    ]
    for bad in malicious_inputs:
        with pytest.raises(AppException) as exc:
            storage.resolve_existing_document_file(bad)
        assert exc.value.status_code == 400
        assert "traversal" in exc.value.message.lower()

    # 5. All traversal tests passed without skipping!


def test_storage_service_symlink_escape_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify symlinks inside document storage pointing outside authorized roots are blocked."""
    upload_root = tmp_path / "uploads"
    docs_dir = upload_root / "documents"
    outside_dir = tmp_path / "outside"
    docs_dir.mkdir(parents=True, exist_ok=True)
    outside_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_root))

    secret_file = outside_dir / "secrets.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")
    symlink_path = docs_dir / "evil_symlink.pdf"
    storage = StorageService()

    try:
        os.symlink(secret_file, symlink_path)
    except OSError:
        # Windows non-elevated environment without symlink privilege: simulate symlink escape via Path.resolve/lexists
        orig_lexists = os.path.lexists
        orig_resolve = Path.resolve

        def fake_lexists(path):
            if str(path) == str(symlink_path):
                return True
            return orig_lexists(path)

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            if str(self) == str(symlink_path):
                return orig_resolve(secret_file, strict=strict)
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(os.path, "lexists", fake_lexists)
        monkeypatch.setattr(Path, "resolve", fake_resolve)

    with pytest.raises(AppException) as sym_exc:
        storage.resolve_existing_document_file(str(symlink_path))
    assert sym_exc.value.status_code == 400
    assert "traversal" in sym_exc.value.message.lower()


async def test_end_to_end_preview_rbac_onboarding_and_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """End-to-end tests for upload -> pending -> preview -> verify/reject, onboarding docs, DOCX, 401/404, and isolation."""
    upload_root = tmp_path / "e2e_uploads"
    (upload_root / "documents").mkdir(parents=True, exist_ok=True)
    (upload_root / "onboarding_documents").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_root))

    comp_a = uuid.uuid4()
    comp_b = uuid.uuid4()
    cat_a = uuid.uuid4()
    created_doc_ids: list[uuid.UUID] = []

    try:
        async with AsyncSessionLocal() as session:
            session.add(Company(id=comp_a, name="Preview Test Corp A"))
            session.add(Company(id=comp_b, name="Preview Test Corp B"))
            session.add(DocumentCategory(id=cat_a, name="Identity", code=f"ID_{cat_a.hex[:6]}", group="Identity & KYC", is_company=False))
            await session.flush()

            hr_a = await _seed_actor(session, company_id=comp_a, role="hr_admin")
            emp_a1 = await _seed_actor(session, company_id=comp_a, role="employee")
            emp_a2 = await _seed_actor(session, company_id=comp_a, role="employee")
            hr_b = await _seed_actor(session, company_id=comp_b, role="hr_admin")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Employee A1 uploads PDF document -> stays PENDING
            r_up = await client.post(
                "/api/v1/documents/employees",
                headers=emp_a1["headers"],
                data={
                    "employee_id": str(emp_a1["eid"]),
                    "category_id": str(cat_a),
                    "title": "PAN PDF Proof",
                    "document_type": "PAN",
                },
                files={"file": ("pan.pdf", io.BytesIO(_minimal_pdf()), "application/pdf")},
            )
            assert r_up.status_code == 201, r_up.text
            pdf_doc = r_up.json()["data"]
            pdf_doc_id = uuid.UUID(pdf_doc["id"])
            created_doc_ids.append(pdf_doc_id)
            assert pdf_doc["status"] == "PENDING"
            assert pdf_doc["is_verified"] is False
            assert pdf_doc["preview_url"] == f"/documents/employees/{pdf_doc_id}/preview"

            # 2. Employee A1 uploads onboarding JPEG -> stored securely under onboarding_documents & non-static URL
            r_onb = await client.post(
                "/api/v1/employee-onboarding/step/8/upload",
                headers=emp_a1["headers"],
                data={"document_type": "PHOTO"},
                files={"file": ("passport_photo.jpg", io.BytesIO(_minimal_jpeg()), "image/jpeg")},
            )
            assert r_onb.status_code == 200, r_onb.text
            onb_doc_id = uuid.UUID(r_onb.json()["data"]["document_id"])
            created_doc_ids.append(onb_doc_id)
            assert r_onb.json()["data"]["url"] == f"/api/v1/documents/employees/{onb_doc_id}/download"
            assert "/uploads/onboarding_documents" not in r_onb.json()["data"]["url"]

            # Static URLs must NOT serve private onboarding documents
            r_static = await client.get("/uploads/onboarding_documents/any.jpg")
            assert r_static.status_code == 404

            # 3. Unauthenticated preview/download returns 401
            r_unauth = await client.get(f"/api/v1/documents/employees/{pdf_doc_id}/preview")
            assert r_unauth.status_code == 401

            # 4. HR Admin A can preview BOTH regular PDF and onboarding JPEG inline
            r_prev_pdf = await client.get(f"/api/v1/documents/employees/{pdf_doc_id}/preview", headers=hr_a["headers"])
            assert r_prev_pdf.status_code == 200
            assert r_prev_pdf.headers["content-type"].startswith("application/pdf")
            assert "inline" in r_prev_pdf.headers["content-disposition"].lower()
            assert r_prev_pdf.headers["x-content-type-options"] == "nosniff"
            assert r_prev_pdf.content.startswith(b"%PDF")

            r_prev_onb = await client.get(f"/api/v1/documents/employees/{onb_doc_id}/preview", headers=hr_a["headers"])
            assert r_prev_onb.status_code == 200
            assert r_prev_onb.headers["content-type"].startswith("image/jpeg")
            assert "inline" in r_prev_onb.headers["content-disposition"].lower()

            # Previewing does NOT auto-approve PENDING document
            r_meta = await client.get(f"/api/v1/documents/employees/{pdf_doc_id}", headers=hr_a["headers"])
            assert r_meta.status_code == 200
            assert r_meta.json()["data"]["status"] == "PENDING"
            assert r_meta.json()["data"]["is_verified"] is False

            # 5. Another employee (A2) in same tenant and HR Admin B (cross-tenant) cannot preview or download -> 404
            assert (await client.get(f"/api/v1/documents/employees/{pdf_doc_id}/preview", headers=emp_a2["headers"])).status_code == 404
            assert (await client.get(f"/api/v1/documents/employees/{pdf_doc_id}/download", headers=emp_a2["headers"])).status_code == 404
            assert (await client.get(f"/api/v1/documents/employees/{pdf_doc_id}/preview", headers=hr_b["headers"])).status_code == 404
            assert (await client.get(f"/api/v1/documents/employees/{onb_doc_id}/preview", headers=hr_b["headers"])).status_code == 404

            # 6. DOCX uploaded -> preview returns attachment download disposition cleanly
            r_docx = await client.post(
                "/api/v1/documents/employees",
                headers=emp_a1["headers"],
                data={
                    "employee_id": str(emp_a1["eid"]),
                    "category_id": str(cat_a),
                    "title": "Offer Letter DOCX",
                    "document_type": "OFFER",
                },
                files={
                    "file": (
                        "offer.docx",
                        io.BytesIO(_minimal_docx()),
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
            )
            assert r_docx.status_code == 201, r_docx.text
            docx_id = uuid.UUID(r_docx.json()["data"]["id"])
            created_doc_ids.append(docx_id)

            r_docx_dl = await client.get(f"/api/v1/documents/employees/{docx_id}/preview", headers=hr_a["headers"])
            assert r_docx_dl.status_code == 200
            assert "attachment" in r_docx_dl.headers["content-disposition"].lower()
            assert "wordprocessingml" in r_docx_dl.headers["content-type"]

            # 7. Legacy moved-workspace row whose file is missing -> 404 "File missing from storage.", NOT 400 traversal
            missing_legacy_id = uuid.uuid4()
            async with AsyncSessionLocal() as session:
                session.add(
                    EmployeeDocument(
                        id=missing_legacy_id,
                        employee_id=emp_a1["eid"],
                        uploaded_by=emp_a1["uid"],
                        category_id=cat_a,
                        title="Legacy Missing File",
                        document_type="ID",
                        file_path=r"D:\new\uploads\onboarding_documents\missing_legacy_file.png",
                        document_url=f"/api/v1/documents/employees/{missing_legacy_id}/download",
                        file_name="missing_legacy_file.png",
                        file_size=1234,
                        status="PENDING",
                        visibility="PRIVATE",
                    )
                )
                await session.commit()
            created_doc_ids.append(missing_legacy_id)

            r_missing_legacy = await client.get(f"/api/v1/documents/employees/{missing_legacy_id}/preview", headers=hr_a["headers"])
            assert r_missing_legacy.status_code == 404
            assert "missing from storage" in r_missing_legacy.json()["message"].lower()

            # 7b. Replacing the missing legacy file via PUT /employees/{id} restores inline preview immediately
            r_replace = await client.put(
                f"/api/v1/documents/employees/{missing_legacy_id}",
                headers=hr_a["headers"],
                files={"file": ("recovered_pan.png", io.BytesIO(_minimal_png()), "image/png")},
            )
            assert r_replace.status_code == 200, r_replace.text
            assert r_replace.json()["data"]["status"] == "PENDING"
            r_recovered_prev = await client.get(f"/api/v1/documents/employees/{missing_legacy_id}/preview", headers=hr_a["headers"])
            assert r_recovered_prev.status_code == 200
            assert r_recovered_prev.headers["content-type"].startswith("image/png")

            # 8. Actual traversal / off-root DB tampering -> blocked with 400 traversal error
            tampered_id = uuid.uuid4()
            async with AsyncSessionLocal() as session:
                session.add(
                    EmployeeDocument(
                        id=tampered_id,
                        employee_id=emp_a1["eid"],
                        uploaded_by=emp_a1["uid"],
                        category_id=cat_a,
                        title="Tampered Escape",
                        document_type="ID",
                        file_path="../../etc/passwd",
                        file_name="passwd",
                        file_size=100,
                        status="PENDING",
                        visibility="PRIVATE",
                    )
                )
                await session.commit()
            created_doc_ids.append(tampered_id)

            r_tampered = await client.get(f"/api/v1/documents/employees/{tampered_id}/preview", headers=hr_a["headers"])
            assert r_tampered.status_code == 400
            assert "traversal" in r_tampered.json()["message"].lower()

            # 9. Verification workflow: Unauthorized self-verify (403) & cross-tenant verify (404), then HR Admin A Approve & Reject
            r_emp_verify = await client.patch(
                f"/api/v1/documents/{pdf_doc_id}/verify",
                headers=emp_a1["headers"],
                json={"comments": "Self approve attempt"},
            )
            assert r_emp_verify.status_code == 403

            r_cross_verify = await client.patch(
                f"/api/v1/documents/{pdf_doc_id}/verify",
                headers=hr_b["headers"],
                json={"comments": "Cross-tenant verify attempt"},
            )
            assert r_cross_verify.status_code == 404

            r_verify = await client.patch(
                f"/api/v1/documents/{pdf_doc_id}/verify",
                headers=hr_a["headers"],
                json={"comments": "Clear PAN proof."},
            )
            assert r_verify.status_code == 200
            assert r_verify.json()["data"]["status"] == "VERIFIED"
            assert r_verify.json()["data"]["is_verified"] is True

            r_reject = await client.patch(
                f"/api/v1/documents/{onb_doc_id}/reject",
                headers=hr_a["headers"],
                json={"comments": "Image too blurry, please re-upload."},
            )
            assert r_reject.status_code == 200
            assert r_reject.json()["data"]["status"] == "REJECTED"
            assert r_reject.json()["data"]["is_verified"] is False

            # Force attachment download works on PDF as well (?download=true)
            r_dl_attach = await client.get(
                f"/api/v1/documents/employees/{pdf_doc_id}/download?download=true",
                headers=hr_a["headers"],
            )
            assert r_dl_attach.status_code == 200
            assert "attachment" in r_dl_attach.headers["content-disposition"].lower()

            # Onboarding admin verification endpoint updates status cleanly without path issues
            r_onb_verify = await client.put(
                f"/api/v1/admin/employee-onboarding/{emp_a1['eid']}/document/{onb_doc_id}/verify",
                headers=hr_a["headers"],
                json={"status": "VERIFIED", "comments": "Verified via onboarding review."},
            )
            assert r_onb_verify.status_code == 200
            assert r_onb_verify.json()["data"]["status"] == "VERIFIED"
            assert r_onb_verify.json()["data"]["is_verified"] is True
    finally:
        # Clean up test records safely in FK order
        async with AsyncSessionLocal() as session:
            comp_ids_subq = select(Company.id).where(Company.name.in_(["Preview Test Corp A", "Preview Test Corp B"]))
            emp_ids_subq = select(Employee.id).where(Employee.company_id.in_(comp_ids_subq))
            await session.execute(delete(DocumentAuditLog).where(DocumentAuditLog.company_id.in_(comp_ids_subq)))
            await session.execute(
                delete(DocumentVerification).where(
                    DocumentVerification.employee_doc_id.in_(
                        select(EmployeeDocument.id).where(EmployeeDocument.employee_id.in_(emp_ids_subq))
                    )
                )
            )
            await session.execute(delete(EmployeeDocument).where(EmployeeDocument.employee_id.in_(emp_ids_subq)))
            await session.execute(delete(DocumentCategory).where(DocumentCategory.id == cat_a))
            await session.execute(delete(Employee).where(Employee.company_id.in_(comp_ids_subq)))
            await session.execute(delete(User).where(User.company_id.in_(comp_ids_subq)))
            await session.execute(delete(Company).where(Company.id.in_(comp_ids_subq)))
            await session.commit()
