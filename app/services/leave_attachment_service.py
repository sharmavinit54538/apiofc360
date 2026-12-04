"""Secure leave attachment management service."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import BadRequestException, NotFoundException
from app.models.leave import LeaveAttachment

logger = logging.getLogger(__name__)

# Allowed file types and max size
ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
UPLOAD_DIR = Path(settings.UPLOAD_DIR) / "leave_attachments" if hasattr(settings, "UPLOAD_DIR") else Path("uploads/leave_attachments")


class LeaveAttachmentService:
    """Service for managing leave attachments securely."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.upload_dir = UPLOAD_DIR
        self.upload_dir.mkdir(parents=True, exist_ok=True)

    async def upload_attachment(
        self,
        leave_request_id: uuid.UUID,
        file: UploadFile,
        uploader_id: uuid.UUID,
        uploader_role: str,
        description: Optional[str] = None,
    ) -> LeaveAttachment:
        """Upload a leave attachment with validation."""
        # Validate file
        await self._validate_file(file)

        # Check leave request exists and user has access
        from app.models.leave import LeaveRequest
        from app.models.employee import Employee

        leave = await self.session.get(LeaveRequest, leave_request_id)
        if not leave:
            raise NotFoundException(message="Leave request not found.")

        # Check tenant isolation
        uploader = await self.session.get(Employee, uploader_id)
        if not uploader or uploader.company_id != leave.employee.company_id:
            raise NotFoundException(message="Leave request not found.")

        # Check authorization: only leave owner, manager, or HR can upload
        is_owner = leave.employee_id == uploader_id
        is_manager = uploader_role in ("manager", "hr_admin")
        if not (is_owner or is_manager):
            raise BadRequestException(message="You can only upload attachments to your own leave requests.")

        # Read file content
        content = await file.read()
        await file.seek(0)

        # Generate secure filename
        file_hash = hashlib.sha256(content).hexdigest()[:16]
        ext = self._get_safe_extension(file.filename, file.content_type)
        safe_filename = f"{uuid.uuid4().hex}_{file_hash}{ext}"
        file_path = self.upload_dir / safe_filename

        # Save file
        with open(file_path, "wb") as f:
            f.write(content)

        # Create attachment record
        attachment = LeaveAttachment(
            id=uuid.uuid4(),
            leave_request_id=leave_request_id,
            filename=safe_filename,
            original_filename=file.filename,
            mime_type=file.content_type,
            file_size=len(content),
            file_path=str(file_path),
            uploaded_by_id=uploader_id,
            description=description,
            is_medical=self._is_medical_attachment(file.filename, description),
        )
        self.session.add(attachment)
        await self.session.flush()

        await self.session.commit()
        await self.session.refresh(attachment)
        return attachment

    async def _validate_file(self, file: UploadFile) -> None:
        """Validate uploaded file."""
        if not file.filename:
            raise BadRequestException(message="No filename provided.")

        # Check MIME type
        if file.content_type not in ALLOWED_MIME_TYPES:
            # Also check by extension
            ext = self._get_extension(file.filename)
            guessed_type, _ = mimetypes.guess_type(file.filename)
            if guessed_type not in ALLOWED_MIME_TYPES and ext.lower() not in {".pdf", ".png", ".jpg", ".jpeg"}:
                raise BadRequestException(
                    message=f"File type '{file.content_type}' not allowed. Allowed: PDF, PNG, JPEG."
                )

        # Check file size
        file.file.seek(0, 2)
        size = file.file.tell()
        file.file.seek(0)
        if size > MAX_FILE_SIZE:
            raise BadRequestException(
                message=f"File size ({size / (1024*1024):.1f}MB) exceeds maximum allowed ({MAX_FILE_SIZE / (1024*1024)}MB)."
            )

    def _get_extension(self, filename: str) -> str:
        """Get file extension."""
        return os.path.splitext(filename)[1].lower()

    def _get_safe_extension(self, filename: Optional[str], content_type: Optional[str]) -> str:
        """Get safe extension based on filename or content type."""
        if filename:
            ext = self._get_extension(filename)
            if ext in {".pdf", ".png", ".jpg", ".jpeg"}:
                return ext

        if content_type:
            if content_type == "application/pdf":
                return ".pdf"
            elif content_type == "image/png":
                return ".png"
            elif content_type in ("image/jpeg", "image/jpg"):
                return ".jpg"

        return ".pdf"  # Default

    def _is_medical_attachment(self, filename: Optional[str], description: Optional[str]) -> bool:
        """Detect if attachment is likely medical."""
        keywords = ["medical", "doctor", "hospital", "certificate", "prescription", "diagnosis", "sick"]
        text = f"{filename or ''} {description or ''}".lower()
        return any(kw in text for kw in keywords)

    async def get_attachment(
        self,
        attachment_id: uuid.UUID,
        requester_id: uuid.UUID,
        requester_role: str,
    ) -> LeaveAttachment:
        """Get attachment with authorization check."""
        attachment = await self.session.get(LeaveAttachment, attachment_id)
        if not attachment:
            raise NotFoundException(message="Attachment not found.")

        # Check authorization
        leave = await self.session.get(LeaveRequest, attachment.leave_request_id)
        if not leave:
            raise NotFoundException(message="Leave request not found.")

        # Check tenant isolation
        from app.models.employee import Employee
        requester = await self.session.get(Employee, requester_id)
        if not requester or requester.company_id != leave.employee.company_id:
            raise NotFoundException(message="Attachment not found.")

        # Check access rights
        is_owner = leave.employee_id == requester_id
        is_manager = requester_role in ("manager", "hr_admin")
        is_uploader = attachment.uploaded_by_id == requester_id

        # Medical attachments: only owner, uploader, and HR can view
        if attachment.is_medical and not (is_owner or is_uploader or requester_role == "hr_admin"):
            raise NotFoundException(message="Attachment not found.")

        if not (is_owner or is_manager or is_uploader):
            raise NotFoundException(message="Attachment not found.")

        return attachment

    async def download_attachment(
        self,
        attachment_id: uuid.UUID,
        requester_id: uuid.UUID,
        requester_role: str,
    ) -> tuple[bytes, str, str]:
        """Download attachment content with authorization."""
        attachment = await self.get_attachment(attachment_id, requester_id, requester_role)

        file_path = Path(attachment.file_path)
        if not file_path.exists():
            raise NotFoundException(message="File not found on disk.")

        with open(file_path, "rb") as f:
            content = f.read()

        return content, attachment.original_filename, attachment.mime_type

    async def delete_attachment(
        self,
        attachment_id: uuid.UUID,
        requester_id: uuid.UUID,
        requester_role: str,
    ) -> bool:
        """Delete attachment with authorization."""
        attachment = await self.session.get(LeaveAttachment, attachment_id)
        if not attachment:
            raise NotFoundException(message="Attachment not found.")

        leave = await self.session.get(LeaveRequest, attachment.leave_request_id)
        if not leave:
            raise NotFoundException(message="Leave request not found.")

        # Check authorization: only uploader, leave owner, or HR admin can delete
        is_uploader = attachment.uploaded_by_id == requester_id
        is_owner = leave.employee_id == requester_id
        is_hr = requester_role == "hr_admin"

        if not (is_uploader or is_owner or is_hr):
            raise BadRequestException(message="You can only delete your own attachments.")

        # Delete file from disk
        file_path = Path(attachment.file_path)
        if file_path.exists():
            file_path.unlink()

        # Delete record
        await self.session.delete(attachment)
        await self.session.commit()
        return True

    async def list_attachments(
        self,
        leave_request_id: uuid.UUID,
        requester_id: uuid.UUID,
        requester_role: str,
    ) -> list[LeaveAttachment]:
        """List attachments for a leave request."""
        leave = await self.session.get(LeaveRequest, leave_request_id)
        if not leave:
            raise NotFoundException(message="Leave request not found.")

        # Check tenant isolation
        from app.models.employee import Employee
        requester = await self.session.get(Employee, requester_id)
        if not requester or requester.company_id != leave.employee.company_id:
            raise NotFoundException(message="Leave request not found.")

        # Check authorization
        is_owner = leave.employee_id == requester_id
        is_manager = requester_role in ("manager", "hr_admin")
        if not (is_owner or is_manager):
            raise BadRequestException(message="You can only view attachments for your own leave requests.")

        stmt = select(LeaveAttachment).where(LeaveAttachment.leave_request_id == leave_request_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


# Add LeaveAttachment model if not exists
# This should be in models/leave.py but adding here for completeness
class LeaveAttachment(Base):
    """Attachment for leave request supporting documents."""

    __tablename__ = "leave_attachments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    leave_request_id = Column(UUID(as_uuid=True), ForeignKey("leave_requests.id", ondelete="CASCADE"), nullable=False)
    filename = Column(String(255), nullable=False)  # Stored filename
    original_filename = Column(String(255), nullable=False)  # User-provided filename
    mime_type = Column(String(100), nullable=False)
    file_size = Column(Integer, nullable=False)
    file_path = Column(String(500), nullable=False)
    uploaded_by_id = Column(UUID(as_uuid=True), ForeignKey("employees.id", ondelete="SET NULL"), nullable=True)
    description = Column(Text, nullable=True)
    is_medical = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    leave_request = relationship("LeaveRequest", back_populates="attachments")
    uploaded_by = relationship("Employee", lazy="select")
