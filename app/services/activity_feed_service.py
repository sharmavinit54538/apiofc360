"""Centralized Smart Activity Feed service for OFC360.

Transforms raw audit records into tenant-isolated, role-scoped, human-readable
business activity events without mutating or deleting historical audit logs.
Supports batched entity/actor resolution (no N+1 queries) and real-time SSE
fanout via Redis Pub/Sub with an in-memory subscriber fallback.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any
import uuid

from sqlalchemy import and_, or_, select, func, event
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.employee import Employee
from app.models.user import User
from app.schemas.activity_feed import (
    ActivityFeedItem,
    ActivityFeedListResponse,
    ActivityFeedPaginationMeta,
)

logger = logging.getLogger(__name__)

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
CHANGED_FIELDS_RE = re.compile(r"Changed fields:\s*(.+)$", re.IGNORECASE)
UPDATED_EMP_RE = re.compile(
    r"Updated employee\s+([0-9a-fA-F-]{36})", re.IGNORECASE
)

OPERATIONAL_ROLES = {"hr_admin", "employee", "manager", "it_admin", "executive"}

ROLE_DISPLAY_LABELS: dict[str, str] = {
    "hr_admin": "HR Admin",
    "employee": "Employee",
    "manager": "Manager",
    "it_admin": "IT Admin",
    "executive": "Executive",
    "system": "System",
}

FIELD_DISPLAY_LABELS: dict[str, str] = {
    "company_email": "work email",
    "personal_email": "personal email",
    "phone_number": "phone number",
    "phone": "phone number",
    "department_id": "department",
    "department": "department",
    "designation_id": "designation",
    "designation": "designation",
    "reporting_manager_id": "reporting manager",
    "manager_id": "department head",
    "joining_date": "joining date",
    "employment_status": "employment status",
    "status": "status",
    "salary_structure_id": "salary structure",
    "company_logo": "company logo",
    "company_stamp": "company stamp",
    "office_latitude": "office location",
    "office_longitude": "office location",
    "geofence_radius_meters": "attendance location settings",
    "role": "role",
    "shift": "shift",
    "shift_id": "shift",
    "employee_capacity": "work capacity",
    "cost_center_id": "cost center",
    "bank_accounts": "bank details",
    "first_name": "first name",
    "last_name": "last name",
    "full_name": "full name",
    "name": "name",
    "work_location": "work location",
    "location": "work location",
    "cin": "CIN",
    "gst_number": "GSTIN",
    "hr_signature": "authorized signature",
}

SENSITIVE_FIELD_KEYWORDS = {
    "password",
    "token",
    "secret",
    "salary",
    "ctc",
    "bank",
    "pan",
    "aadhaar",
    "account_number",
    "ifsc",
}


@dataclass(frozen=True)
class EventSpec:
    module: str
    title: str
    default_desc: str
    severity: str = "info"
    visibility_scope: str = "company"
    resource_prefix: str | None = None


ACTIVITY_EVENT_CATALOG: dict[str, EventSpec] = {
    # Employee Management
    "CREATE_EMPLOYEE": EventSpec("employee", "New employee added", "{target} joined the organization.", "info", "company", "/dashboard/workforce/employees"),
    "EMPLOYEE_CREATED": EventSpec("employee", "New employee added", "{target} joined the organization.", "info", "company", "/dashboard/workforce/employees"),
    "Employee Created": EventSpec("employee", "New employee added", "{target} joined the organization.", "info", "company", "/dashboard/workforce/employees"),
    "UPDATE_EMPLOYEE": EventSpec("employee", "Employee profile updated", "{target}'s profile was updated.", "info", "company", "/dashboard/workforce/employees"),
    "EMPLOYEE_UPDATED": EventSpec("employee", "Employee profile updated", "{target}'s profile was updated.", "info", "company", "/dashboard/workforce/employees"),
    "Employee Updated": EventSpec("employee", "Employee profile updated", "{target}'s profile was updated.", "info", "company", "/dashboard/workforce/employees"),
    "DELETE_EMPLOYEE": EventSpec("employee", "Employee record removed", "{target}'s employee record was removed.", "warning", "hr_only", "/dashboard/workforce/employees"),
    "EMPLOYEE_DELETED": EventSpec("employee", "Employee record removed", "{target}'s employee record was removed.", "warning", "hr_only", "/dashboard/workforce/employees"),
    "PROFILE_UPDATED": EventSpec("employee", "Profile updated", "{actor} updated their profile details.", "info", "self", "/dashboard/workforce/employees"),
    "CREATE_INTERNAL_USER": EventSpec("employee", "User account created", "A new workspace account was created.", "info", "hr_only", "/dashboard/workforce/employees"),
    "DEPARTMENT_CHANGED": EventSpec("employee", "Department changed", "{target} was moved to a new department.", "info", "company", "/dashboard/workforce/employees"),
    "DESIGNATION_CHANGED": EventSpec("employee", "Designation updated", "{target}'s designation was updated.", "info", "company", "/dashboard/workforce/employees"),
    "MANAGER_CHANGED": EventSpec("employee", "Reporting manager updated", "{target}'s reporting manager was updated.", "info", "company", "/dashboard/workforce/employees"),
    "EMPLOYEE_PROMOTED": EventSpec("employee", "Employee promoted", "{target} was promoted.", "success", "company", "/dashboard/workforce/employees"),
    "EMPLOYEE_TRANSFERRED": EventSpec("employee", "Employee transferred", "{target} was transferred.", "info", "company", "/dashboard/workforce/employees"),
    "EMPLOYEE_ACTIVATED": EventSpec("employee", "Employee account activated", "{target}'s account was activated.", "success", "company", "/dashboard/workforce/employees"),
    "EMPLOYEE_DEACTIVATED": EventSpec("employee", "Employee account deactivated", "{target}'s account was deactivated.", "warning", "hr_only", "/dashboard/workforce/employees"),

    # Onboarding
    "ONBOARDING_INVITED": EventSpec("onboarding", "Onboarding invitation sent", "An onboarding invitation was sent to {target}.", "info", "hr_only", "/dashboard/workforce/onboarding"),
    "INVITATION_ACCEPTED": EventSpec("onboarding", "Onboarding invitation accepted", "{target} accepted the onboarding invitation.", "success", "hr_only", "/dashboard/workforce/onboarding"),
    "ONBOARDING_STARTED": EventSpec("onboarding", "Employee onboarding started", "{target} started onboarding.", "info", "hr_only", "/dashboard/workforce/onboarding"),
    "ONBOARDING_DOCUMENTS_SUBMITTED": EventSpec("onboarding", "Onboarding documents submitted", "{target} submitted onboarding documents.", "info", "hr_only", "/dashboard/workforce/onboarding"),
    "ONBOARDING_COMPLETED": EventSpec("onboarding", "Employee onboarding completed", "{target} completed onboarding.", "success", "company", "/dashboard/workforce/onboarding"),

    # Attendance
    "FACE_CHECK_IN": EventSpec("attendance", "Employee checked in", "{actor} checked in for the day.", "info", "team", "/dashboard/attendance"),
    "AI_FACE_CHECK_IN": EventSpec("attendance", "Employee checked in", "{actor} checked in via face verification.", "info", "team", "/dashboard/attendance"),
    "FACE_CHECK_OUT": EventSpec("attendance", "Employee checked out", "{actor} checked out for the day.", "info", "team", "/dashboard/attendance"),
    "BREAK_START": EventSpec("attendance", "Break started", "{actor} started a break.", "info", "self", "/dashboard/attendance"),
    "BREAK_END": EventSpec("attendance", "Break ended", "{actor} resumed work from break.", "info", "self", "/dashboard/attendance"),
    "FACE_ENROLLED": EventSpec("attendance", "Face profile enrolled", "{actor} enrolled face attendance.", "info", "self", "/dashboard/attendance"),
    "ATTENDANCE_REGULARIZATION_REQUESTED": EventSpec("attendance", "Regularization requested", "{actor} requested attendance regularization.", "info", "team", "/dashboard/attendance"),
    "ATTENDANCE_REGULARIZATION_APPROVED": EventSpec("attendance", "Regularization approved", "Attendance regularization for {target} was approved.", "success", "team", "/dashboard/attendance"),
    "ATTENDANCE_REGULARIZATION_REJECTED": EventSpec("attendance", "Regularization rejected", "Attendance regularization for {target} was rejected.", "warning", "team", "/dashboard/attendance"),
    "ATTENDANCE_POLICY_UPDATED": EventSpec("attendance", "Attendance policy updated", "Organization attendance policy settings were updated.", "info", "company", "/dashboard/settings"),
    "GENERATED_QR": EventSpec("attendance", "Attendance QR generated", "A new attendance check-in QR code was generated.", "info", "hr_only", "/dashboard/attendance"),
    "COPIED_LINK": EventSpec("attendance", "Check-in link shared", "An attendance check-in link was copied.", "info", "hr_only", "/dashboard/attendance"),

    # Leave Management
    "LEAVE_APPLIED": EventSpec("leave", "Leave request submitted", "{actor} submitted a leave request.", "info", "team", "/dashboard/leave"),
    "LEAVE_APPROVED": EventSpec("leave", "Leave request approved", "Leave request for {target} was approved.", "success", "team", "/dashboard/leave"),
    "LEAVE_REJECTED": EventSpec("leave", "Leave request rejected", "Leave request for {target} was rejected.", "warning", "team", "/dashboard/leave"),
    "LEAVE_CANCELLED": EventSpec("leave", "Leave request cancelled", "{actor} cancelled a leave request.", "info", "team", "/dashboard/leave"),
    "LEAVE_POLICY_UPDATED": EventSpec("leave", "Leave policy updated", "Organization leave policy was updated.", "info", "company", "/dashboard/leave"),

    # Payroll
    "PAYROLL_INITIATED": EventSpec("payroll", "Payroll run initiated", "A new payroll run was initiated.", "info", "executive_hr", "/dashboard/payroll"),
    "PAYROLL_GENERATED": EventSpec("payroll", "Payroll generated", "Payroll calculation was generated.", "info", "executive_hr", "/dashboard/payroll"),
    "PAYROLL_COMPLETED": EventSpec("payroll", "Payroll processing completed", "Payroll processing finished successfully.", "success", "executive_hr", "/dashboard/payroll"),
    "PAYROLL_APPROVED": EventSpec("payroll", "Payroll approved", "Payroll run was approved.", "success", "executive_hr", "/dashboard/payroll"),
    "PAYROLL_FINALIZED": EventSpec("payroll", "Payroll finalized", "Payroll run was finalized for disbursement.", "success", "executive_hr", "/dashboard/payroll"),
    "PAYSLIP_GENERATED": EventSpec("payroll", "Payslip generated", "Payslips were generated for employees.", "info", "executive_hr", "/dashboard/payroll"),
    "PAYROLL_FAILED": EventSpec("payroll", "Payroll processing failed", "A payroll run encountered an error.", "error", "executive_hr", "/dashboard/payroll"),

    # Recruitment
    "JOB_CREATED": EventSpec("recruitment", "New job created", "A new job opening was created.", "info", "executive_hr", "/dashboard/recruitment"),
    "JOB_APPROVED": EventSpec("recruitment", "Job requisition approved", "A job requisition was approved.", "success", "executive_hr", "/dashboard/recruitment"),
    "PUBLISHED_JOB": EventSpec("recruitment", "New job published", "A job opening was published to candidates.", "success", "company", "/dashboard/recruitment"),
    "JOB_PUBLISHED": EventSpec("recruitment", "New job published", "A job opening was published to candidates.", "success", "company", "/dashboard/recruitment"),
    "CLOSED_JOB": EventSpec("recruitment", "Job opening closed", "A job opening was closed.", "info", "executive_hr", "/dashboard/recruitment"),
    "CANDIDATE_APPLIED": EventSpec("recruitment", "Candidate application received", "A new candidate application was received.", "info", "hr_only", "/dashboard/recruitment"),
    "INTERVIEW_SCHEDULED": EventSpec("recruitment", "Interview scheduled", "A candidate interview was scheduled.", "info", "hr_only", "/dashboard/recruitment"),
    "CANDIDATE_SELECTED": EventSpec("recruitment", "Candidate selected", "A candidate was selected for an offer.", "success", "executive_hr", "/dashboard/recruitment"),
    "OFFER_ISSUED": EventSpec("recruitment", "Offer letter issued", "An employment offer was issued.", "info", "hr_only", "/dashboard/recruitment"),
    "OFFER_ACCEPTED": EventSpec("recruitment", "Offer accepted", "A candidate accepted the job offer.", "success", "executive_hr", "/dashboard/recruitment"),
    "CANDIDATE_ONBOARDED": EventSpec("recruitment", "Candidate onboarding completed", "A hired candidate completed onboarding.", "success", "company", "/dashboard/recruitment"),

    # Assets
    "ASSET_CREATED": EventSpec("assets", "IT asset registered", "A new IT asset was added to inventory.", "info", "it_hr", "/dashboard/assets"),
    "ASSET_ASSIGNED": EventSpec("assets", "IT asset assigned", "An IT asset was assigned to {target}.", "info", "it_hr", "/dashboard/assets"),
    "ASSET_RETURNED": EventSpec("assets", "IT asset returned", "An IT asset was returned by {target}.", "info", "it_hr", "/dashboard/assets"),
    "ASSET_TRANSFERRED": EventSpec("assets", "IT asset transferred", "An IT asset was transferred.", "info", "it_hr", "/dashboard/assets"),
    "ASSET_MAINTENANCE_REQUESTED": EventSpec("assets", "Asset maintenance requested", "Maintenance was requested for an IT asset.", "warning", "it_hr", "/dashboard/assets"),
    "ASSET_DAMAGED": EventSpec("assets", "Asset reported damaged", "An IT asset was reported damaged.", "warning", "it_hr", "/dashboard/assets"),
    "ASSET_LOST": EventSpec("assets", "Asset reported lost", "An IT asset was reported lost.", "error", "it_hr", "/dashboard/assets"),

    # Documents
    "DOCUMENT_UPLOADED": EventSpec("documents", "Document uploaded", "A document was uploaded for {target}.", "info", "hr_only", "/dashboard/documents"),
    "DOCUMENT_VERIFIED": EventSpec("documents", "Employee document verified", "{target}'s document was verified.", "success", "hr_only", "/dashboard/documents"),
    "DOCUMENT_REJECTED": EventSpec("documents", "Employee document rejected", "{target}'s document was rejected.", "warning", "hr_only", "/dashboard/documents"),
    "DOCUMENT_EXPIRED": EventSpec("documents", "Document expired", "An employee document has expired.", "warning", "hr_only", "/dashboard/documents"),
    "LETTER_ISSUED": EventSpec("documents", "Official letter issued", "An official HR letter was issued to {target}.", "info", "hr_only", "/dashboard/documents"),
    "ID_CARD_ISSUED": EventSpec("documents", "Employee ID card issued", "An employee ID card was issued for {target}.", "info", "hr_only", "/dashboard/documents"),
    "ID_CARD_REVOKED": EventSpec("documents", "Employee ID card revoked", "An employee ID card for {target} was revoked.", "warning", "hr_only", "/dashboard/documents"),
    "EXPORT": EventSpec("documents", "Report exported", "{actor} exported an organization report.", "info", "hr_only", "/dashboard/documents"),

    # Exit Management
    "RESIGNATION_SUBMITTED": EventSpec("exit", "Resignation submitted", "{actor} submitted a resignation request.", "warning", "hr_only", "/dashboard/workforce/exits"),
    "RESIGNATION_APPROVED": EventSpec("exit", "Resignation approved", "Resignation for {target} was approved.", "info", "hr_only", "/dashboard/workforce/exits"),
    "OFFBOARDING_INITIATED": EventSpec("exit", "Offboarding initiated", "Offboarding workflow started for {target}.", "info", "hr_only", "/dashboard/workforce/exits"),
    "EXIT_INTERVIEW_COMPLETED": EventSpec("exit", "Exit interview completed", "Exit interview was completed for {target}.", "info", "hr_only", "/dashboard/workforce/exits"),
    "FNF_PROCESSED": EventSpec("exit", "Full & final settlement processed", "Full and final settlement was processed for {target}.", "success", "executive_hr", "/dashboard/workforce/exits"),
    "EMPLOYEE_SEPARATED": EventSpec("exit", "Employee separated", "{target} completed separation.", "info", "hr_only", "/dashboard/workforce/exits"),

    # Announcements
    "ANNOUNCEMENT_CREATED": EventSpec("announcements", "Announcement created", "A new company announcement was drafted.", "info", "company", "/dashboard/announcements"),
    "ANNOUNCEMENT_PUBLISHED": EventSpec("announcements", "Announcement published", "A company announcement was published.", "info", "company", "/dashboard/announcements"),
    "ANNOUNCEMENT_UPDATED": EventSpec("announcements", "Announcement updated", "A company announcement was updated.", "info", "company", "/dashboard/announcements"),

    # Security
    "LOGIN_SUCCESS": EventSpec("security", "Workspace sign-in", "{actor} signed in.", "info", "self", "/dashboard/audit-logs"),
    "LOGIN_FAILED": EventSpec("security", "Failed sign-in attempt", "A failed sign-in attempt was detected.", "warning", "it_hr", "/dashboard/audit-logs"),
    "PASSWORD_RESET": EventSpec("security", "Password reset", "{actor} completed a password reset.", "info", "self", "/dashboard/audit-logs"),
    "ROLE_CREATED": EventSpec("security", "Role created", "A new workspace role was created.", "info", "it_hr", "/dashboard/settings"),
    "ROLE_UPDATED": EventSpec("security", "Role permissions updated", "Workspace role permissions were updated.", "info", "it_hr", "/dashboard/settings"),
    "ROLE_DELETED": EventSpec("security", "Role removed", "A workspace role was removed.", "warning", "it_hr", "/dashboard/settings"),
    "SECURITY_UPDATED": EventSpec("security", "Security settings updated", "Workspace security policies were updated.", "info", "it_hr", "/dashboard/settings"),
    "PII_UNMASK_ACCESS": EventSpec("security", "Sensitive record accessed", "{actor} viewed protected employee details.", "warning", "hr_only", "/dashboard/audit-logs"),

    # Company Settings & Operations
    "UPDATE_COMPANY_SETTINGS": EventSpec("company_settings", "Company settings updated", "Organization settings were updated.", "info", "company", "/dashboard/settings"),
    "UPDATE_GENERAL_SETTINGS": EventSpec("company_settings", "General settings updated", "Workspace preferences were updated.", "info", "company", "/dashboard/settings"),
    "UPDATE_COMPANY_LOGO": EventSpec("company_settings", "Company logo updated", "Company branding logo was updated.", "info", "company", "/dashboard/settings"),
    "UPDATE_COMPANY_STAMP": EventSpec("company_settings", "Company stamp updated", "Official company stamp was updated.", "info", "hr_only", "/dashboard/settings"),
    "NOTIFICATIONS_UPDATED": EventSpec("company_settings", "Notification preferences updated", "Organization notification settings were updated.", "info", "company", "/dashboard/settings"),
    "INTEGRATION_TOGGLED": EventSpec("company_settings", "Integration updated", "A workspace integration setting was changed.", "info", "it_hr", "/dashboard/settings"),
    "DEPARTMENT_CREATED": EventSpec("company_settings", "Department created", "A new department was created.", "info", "company", "/dashboard/workforce/departments"),
    "DEPARTMENT_UPDATED": EventSpec("company_settings", "Department updated", "Department configuration was updated.", "info", "company", "/dashboard/workforce/departments"),
    "DESIGNATION_CREATED": EventSpec("company_settings", "Designation created", "A new designation was added.", "info", "company", "/dashboard/workforce/departments"),
    "DESIGNATION_UPDATED": EventSpec("company_settings", "Designation updated", "Designation configuration was updated.", "info", "company", "/dashboard/workforce/departments"),
    "SHIFT_CREATED": EventSpec("company_settings", "Shift created", "A new work shift was created.", "info", "company", "/dashboard/attendance/shifts"),
    "SHIFT_UPDATED": EventSpec("company_settings", "Shift updated", "Work shift schedule was updated.", "info", "company", "/dashboard/attendance/shifts"),
    "ROSTER_UPDATED": EventSpec("company_settings", "Roster updated", "Team shift roster was updated.", "info", "team", "/dashboard/attendance/rosters"),
    "HOLIDAY_CREATED": EventSpec("company_settings", "Holiday added", "A new organization holiday was added.", "info", "company", "/dashboard/attendance/holidays"),
    "HELPDESK_TICKET_CREATED": EventSpec("company_settings", "Helpdesk ticket opened", "{actor} opened a helpdesk ticket.", "info", "it_hr", "/dashboard/helpdesk"),
    "HELPDESK_TICKET_RESOLVED": EventSpec("company_settings", "Helpdesk ticket resolved", "A helpdesk ticket was resolved.", "success", "it_hr", "/dashboard/helpdesk"),
    "PERFORMANCE_REVIEW_SUBMITTED": EventSpec("company_settings", "Performance review submitted", "A performance review was submitted.", "info", "team", "/dashboard/performance"),
}

ALL_MODULES = [
    "employee",
    "onboarding",
    "attendance",
    "leave",
    "payroll",
    "recruitment",
    "assets",
    "documents",
    "exit",
    "announcements",
    "security",
    "company_settings",
]

# In-memory SSE subscriber registry per company_id (fallback / local fanout alongside Redis)
_COMPANY_SUBSCRIBERS: dict[uuid.UUID, set[asyncio.Queue[dict[str, Any]]]] = {}


def subscribe_company(company_id: uuid.UUID) -> asyncio.Queue[dict[str, Any]]:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
    _COMPANY_SUBSCRIBERS.setdefault(company_id, set()).add(queue)
    return queue


def unsubscribe_company(company_id: uuid.UUID, queue: asyncio.Queue[dict[str, Any]]) -> None:
    subs = _COMPANY_SUBSCRIBERS.get(company_id)
    if not subs:
        return
    subs.discard(queue)
    if not subs:
        _COMPANY_SUBSCRIBERS.pop(company_id, None)


def _format_changed_fields(raw_fields: list[str]) -> list[str]:
    labels: list[str] = []
    for raw in raw_fields:
        clean = raw.strip().lower()
        if not clean:
            continue
        if any(s in clean for s in SENSITIVE_FIELD_KEYWORDS) and clean not in FIELD_DISPLAY_LABELS:
            labels.append("protected details")
            continue
        label = FIELD_DISPLAY_LABELS.get(clean, clean.replace("_", " "))
        if label not in labels:
            labels.append(label)
    return labels


def _sanitize_text(text: str, id_to_name: dict[str, str], company_name: str | None) -> str:
    """Replace any UUIDs in legacy text with resolved entity names or safe fallbacks."""
    if not text:
        return ""

    def _replace_uuid(match: re.Match[str]) -> str:
        uid = match.group(0).lower()
        if uid in id_to_name:
            return id_to_name[uid]
        return "record"

    cleaned = UUID_RE.sub(_replace_uuid, text)
    if company_name:
        cleaned = cleaned.replace("company record", company_name)
    return cleaned.strip()


def _resolve_event_spec(action: str) -> EventSpec:
    if action in ACTIVITY_EVENT_CATALOG:
        return ACTIVITY_EVENT_CATALOG[action]
    upper = action.strip().upper()
    if upper in ACTIVITY_EVENT_CATALOG:
        return ACTIVITY_EVENT_CATALOG[upper]
    # Infer module cleanly from action keywords without inventing fake events
    lower = action.lower()
    if "payroll" in lower or "payslip" in lower:
        mod = "payroll"
    elif "leave" in lower:
        mod = "leave"
    elif "asset" in lower:
        mod = "assets"
    elif "doc" in lower or "letter" in lower or "export" in lower:
        mod = "documents"
    elif "job" in lower or "candidate" in lower or "interview" in lower or "offer" in lower:
        mod = "recruitment"
    elif "resign" in lower or "exit" in lower or "fnf" in lower or "offboard" in lower:
        mod = "exit"
    elif "onboard" in lower:
        mod = "onboarding"
    elif "face" in lower or "check" in lower or "break" in lower or "attendance" in lower:
        mod = "attendance"
    elif "announce" in lower:
        mod = "announcements"
    elif "security" in lower or "login" in lower or "role" in lower or "password" in lower:
        mod = "security"
    elif "employee" in lower or "profile" in lower:
        mod = "employee"
    else:
        mod = "company_settings"
    title = action.replace("_", " ").strip().title()
    return EventSpec(mod, title, f"{title} completed.", "info", "company", None)


class ActivityFeedService:
    """Centralized service for reading, normalizing, filtering, and streaming activities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_feed(
        self,
        *,
        company_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        caller_role: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        module: str | None = None,
        event_type: str | None = None,
        actor_id: str | None = None,
        severity: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> ActivityFeedListResponse:
        role = (caller_role or "employee").strip().lower()
        if role not in OPERATIONAL_ROLES:
            return ActivityFeedListResponse(
                items=[],
                meta=ActivityFeedPaginationMeta(
                    page=page, limit=limit, total=0, has_more=False, company_timezone="UTC"
                ),
                available_modules=[],
            )

        # Fetch caller's employee profile & team IDs for strict RBAC scoping
        caller_emp_id, team_user_ids, team_emp_ids, company_tz, company_name = (
            await self._load_caller_context(company_id, caller_user_id, role)
        )

        stmt = select(AuditLog).where(AuditLog.company_id == company_id)

        # Exclude super_admin platform actions from tenant feed
        stmt = stmt.where(~AuditLog.action.ilike("SUPER_ADMIN_%"))

        # Role-based visibility filters at SQL level
        stmt = self._apply_rbac_sql_filter(
            stmt,
            role=role,
            caller_user_id=caller_user_id,
            caller_emp_id=caller_emp_id,
            team_user_ids=team_user_ids,
            team_emp_ids=team_emp_ids,
        )

        if event_type and event_type != "all":
            stmt = stmt.where(AuditLog.action == event_type)

        if module and module != "all":
            matching_actions = [
                k for k, v in ACTIVITY_EVENT_CATALOG.items() if v.module == module
            ]
            if matching_actions:
                stmt = stmt.where(
                    or_(
                        AuditLog.action.in_(matching_actions),
                        AuditLog.action.ilike(f"%{module}%"),
                    )
                )
            else:
                stmt = stmt.where(AuditLog.action.ilike(f"%{module}%"))

        if actor_id and actor_id != "all":
            try:
                actor_uuid = uuid.UUID(actor_id)
                stmt = stmt.where(
                    or_(AuditLog.user_id == actor_uuid, AuditLog.actor_id == str(actor_uuid))
                )
            except ValueError:
                pass

        if date_from is not None:
            stmt = stmt.where(AuditLog.created_at >= date_from)
        if date_to is not None:
            stmt = stmt.where(AuditLog.created_at <= date_to)

        if search and search.strip():
            term = f"%{search.strip()}%"
            # Also match employees by name so searching "Rohit" finds their activities
            emp_match_res = await self.session.execute(
                select(Employee.id, Employee.user_id).where(
                    Employee.company_id == company_id,
                    or_(
                        Employee.first_name.ilike(term),
                        Employee.last_name.ilike(term),
                        Employee.company_email.ilike(term),
                        Employee.employee_code.ilike(term),
                    ),
                )
            )
            emp_rows = emp_match_res.all()
            matched_ids = [str(r[0]) for r in emp_rows] + [str(r[1]) for r in emp_rows if r[1]]
            matched_uuids = [r[1] for r in emp_rows if r[1]]

            search_clauses = [
                AuditLog.action.ilike(term),
                AuditLog.details.ilike(term),
                AuditLog.email.ilike(term),
            ]
            if matched_ids:
                search_clauses.append(AuditLog.entity_id.in_(matched_ids))
                for mid in matched_ids[:10]:
                    search_clauses.append(AuditLog.details.ilike(f"%{mid}%"))
            if matched_uuids:
                search_clauses.append(AuditLog.user_id.in_(matched_uuids))
            stmt = stmt.where(or_(*search_clauses))

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = int((await self.session.execute(count_stmt)).scalar() or 0)

        offset = (page - 1) * limit
        paged_stmt = (
            stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset(offset)
            .limit(limit)
        )
        logs = list((await self.session.execute(paged_stmt)).scalars().all())

        items = await self.normalize_logs(logs, company_id=company_id, company_name=company_name)

        if severity and severity != "all":
            items = [item for item in items if item.severity == severity]

        return ActivityFeedListResponse(
            items=items,
            meta=ActivityFeedPaginationMeta(
                page=page,
                limit=limit,
                total=total,
                has_more=(offset + len(logs)) < total,
                company_timezone=company_tz,
            ),
            available_modules=ALL_MODULES,
        )

    async def normalize_logs(
        self,
        logs: list[AuditLog],
        *,
        company_id: uuid.UUID,
        company_name: str | None = None,
    ) -> list[ActivityFeedItem]:
        if not logs:
            return []

        actor_uuids: set[uuid.UUID] = set()
        candidate_entity_uuids: set[uuid.UUID] = set()

        for log in logs:
            if log.user_id:
                actor_uuids.add(log.user_id)
            if log.actor_id:
                try:
                    actor_uuids.add(uuid.UUID(str(log.actor_id)))
                except ValueError:
                    pass
            if log.entity_id:
                try:
                    candidate_entity_uuids.add(uuid.UUID(str(log.entity_id)))
                except ValueError:
                    pass
            if log.details:
                for m in UUID_RE.findall(log.details):
                    try:
                        candidate_entity_uuids.add(uuid.UUID(m))
                    except ValueError:
                        pass

        # Batched query 1: Users (actors) scoped to company
        user_map: dict[str, tuple[str, str | None]] = {}
        all_user_lookup = actor_uuids | candidate_entity_uuids
        if all_user_lookup:
            u_res = await self.session.execute(
                select(User.id, User.name, User.email, User.role).where(
                    User.id.in_(list(all_user_lookup)),
                    or_(User.company_id == company_id, User.company_id.is_(None)),
                )
            )
            for uid, uname, uemail, urole in u_res.all():
                display = (uname or "").strip() or (
                    uemail.split("@")[0].replace(".", " ").title() if uemail else "Workspace User"
                )
                role_str = urole.value if hasattr(urole, "value") else (str(urole) if urole else None)
                user_map[str(uid).lower()] = (display, role_str)

        # Batched query 2: Employees (targets) scoped to company
        emp_map: dict[str, str] = {}
        if candidate_entity_uuids:
            e_res = await self.session.execute(
                select(Employee.id, Employee.user_id, Employee.first_name, Employee.last_name).where(
                    Employee.company_id == company_id,
                    or_(
                        Employee.id.in_(list(candidate_entity_uuids)),
                        Employee.user_id.in_(list(candidate_entity_uuids)),
                    ),
                )
            )
            for eid, euid, fn, ln in e_res.all():
                full = f"{fn or ''} {ln or ''}".strip() or "Employee"
                emp_map[str(eid).lower()] = full
                if euid:
                    emp_map[str(euid).lower()] = full

        # Batched query 3: Company name if not already loaded
        if not company_name:
            comp_res = await self.session.execute(
                select(Company.name).where(Company.id == company_id)
            )
            company_name = comp_res.scalar_one_or_none() or "Organization"

        id_to_name: dict[str, str] = {**{k: v[0] for k, v in user_map.items()}, **emp_map}
        id_to_name[str(company_id).lower()] = company_name

        normalized: list[ActivityFeedItem] = []
        for log in logs:
            spec = _resolve_event_spec(log.action)

            # Resolve actor
            actor_key = str(log.user_id or log.actor_id or "").lower()
            if actor_key and actor_key in user_map:
                actor_name, raw_role = user_map[actor_key]
                actor_role = ROLE_DISPLAY_LABELS.get((raw_role or "").lower(), raw_role)
                resolved_actor_id = uuid.UUID(actor_key)
            elif log.email:
                actor_name = log.email.split("@")[0].replace(".", " ").title()
                actor_role = None
                resolved_actor_id = None
            else:
                actor_name = "System"
                actor_role = "System"
                resolved_actor_id = None

            # Resolve target
            target_id = log.entity_id
            if not target_id and log.details:
                emp_match = UPDATED_EMP_RE.search(log.details)
                if emp_match:
                    target_id = emp_match.group(1)

            target_display_name: str | None = None
            if target_id:
                target_display_name = id_to_name.get(target_id.lower())
                if not target_display_name and spec.module == "employee":
                    target_display_name = "Former employee"

            # Build human-readable description without raw UUIDs or sensitive data
            description = self._build_description(
                log=log,
                spec=spec,
                actor_name=actor_name,
                target_name=target_display_name or "Employee",
                id_to_name=id_to_name,
                company_name=company_name,
            )

            resource_path = spec.resource_prefix
            if resource_path and target_id and spec.module == "employee" and target_display_name != "Former employee":
                resource_path = f"/dashboard/workforce/employees/{target_id}"

            normalized.append(
                ActivityFeedItem(
                    id=log.id,
                    company_id=company_id,
                    event_type=log.action,
                    module=spec.module,
                    actor_id=resolved_actor_id,
                    actor_name=actor_name,
                    actor_role=actor_role,
                    target_entity_type=log.entity_type or ("employee" if spec.module == "employee" else None),
                    target_entity_id=target_id,
                    target_display_name=target_display_name,
                    title=spec.title,
                    description=description,
                    severity=spec.severity,
                    created_at=log.created_at or datetime.now(timezone.utc),
                    resource_path=resource_path,
                    visibility_scope=spec.visibility_scope,
                    metadata={"module": spec.module},
                )
            )

        return normalized

    def _build_description(
        self,
        *,
        log: AuditLog,
        spec: EventSpec,
        actor_name: str,
        target_name: str,
        id_to_name: dict[str, str],
        company_name: str | None,
    ) -> str:
        details = (log.details or "").strip()

        # Special clean handling for "Employee Updated" / "UPDATE_EMPLOYEE"
        if log.action in ("Employee Updated", "UPDATE_EMPLOYEE", "EMPLOYEE_UPDATED"):
            fields_match = CHANGED_FIELDS_RE.search(details)
            if fields_match:
                raw_fields = [f.strip() for f in fields_match.group(1).split(",") if f.strip()]
                labels = _format_changed_fields(raw_fields)
                if labels:
                    if len(labels) == 1:
                        return f"{target_name}'s {labels[0]} was updated."
                    if len(labels) == 2:
                        return f"{target_name}'s {labels[0]} and {labels[1]} were updated."
                    return f"{target_name}'s {', '.join(labels[:-1])}, and {labels[-1]} were updated."
            return f"{target_name}'s profile was updated."

        # If metadata_json has structured safe summary, prefer it
        if log.metadata_json:
            try:
                meta = json.loads(log.metadata_json)
                if isinstance(meta, dict) and meta.get("summary"):
                    return _sanitize_text(str(meta["summary"]), id_to_name, company_name)
            except Exception:
                pass

        # Format template description
        if spec.default_desc:
            formatted = spec.default_desc.format(actor=actor_name, target=target_name)
            # If details has extra safe context without UUIDs and isn't redundant, use sanitized details for generic events
            if details and log.action not in ACTIVITY_EVENT_CATALOG:
                sanitized = _sanitize_text(details, id_to_name, company_name)
                if sanitized and len(sanitized) <= 180:
                    return sanitized
            return formatted

        return _sanitize_text(details, id_to_name, company_name) or spec.title

    async def _load_caller_context(
        self,
        company_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        role: str,
    ) -> tuple[uuid.UUID | None, list[uuid.UUID], list[uuid.UUID], str, str | None]:
        emp_res = await self.session.execute(
            select(Employee.id).where(
                Employee.company_id == company_id,
                Employee.user_id == caller_user_id,
            )
        )
        caller_emp_id = emp_res.scalar_one_or_none()

        team_user_ids: list[uuid.UUID] = []
        team_emp_ids: list[uuid.UUID] = []
        if role == "manager":
            team_stmt = select(Employee.id, Employee.user_id).where(
                Employee.company_id == company_id,
                or_(
                    Employee.reporting_manager_id == caller_user_id,
                    *( [Employee.manager_id == caller_emp_id] if caller_emp_id else [] ),
                ),
            )
            for eid, euid in (await self.session.execute(team_stmt)).all():
                team_emp_ids.append(eid)
                if euid:
                    team_user_ids.append(euid)

        comp_res = await self.session.execute(
            select(Company.name, Company.timezone).where(Company.id == company_id)
        )
        comp_row = comp_res.first()
        company_name = comp_row[0] if comp_row else None
        company_tz = (comp_row[1] if comp_row and comp_row[1] else "UTC")
        return caller_emp_id, team_user_ids, team_emp_ids, company_tz, company_name

    def _apply_rbac_sql_filter(
        self,
        stmt,
        *,
        role: str,
        caller_user_id: uuid.UUID,
        caller_emp_id: uuid.UUID | None,
        team_user_ids: list[uuid.UUID],
        team_emp_ids: list[uuid.UUID],
    ):
        if role == "hr_admin":
            return stmt

        if role == "employee":
            self_clauses = [
                AuditLog.user_id == caller_user_id,
                AuditLog.actor_id == str(caller_user_id),
                AuditLog.action.in_(["ANNOUNCEMENT_CREATED", "ANNOUNCEMENT_PUBLISHED", "ANNOUNCEMENT_UPDATED", "HOLIDAY_CREATED"]),
            ]
            if caller_emp_id:
                self_clauses.append(AuditLog.entity_id == str(caller_emp_id))
            return stmt.where(or_(*self_clauses))

        if role == "manager":
            allowed_user_ids = [caller_user_id, *team_user_ids]
            allowed_entity_ids = [str(uid) for uid in allowed_user_ids] + [str(eid) for eid in team_emp_ids]
            if caller_emp_id:
                allowed_entity_ids.append(str(caller_emp_id))
            # Managers see own + reporting team + announcements/holidays, never payroll/security admin
            excluded_actions = [
                k for k, v in ACTIVITY_EVENT_CATALOG.items()
                if v.visibility_scope in ("executive_hr", "hr_only") and v.module in ("payroll", "security")
            ]
            if excluded_actions:
                stmt = stmt.where(~AuditLog.action.in_(excluded_actions))
            return stmt.where(
                or_(
                    AuditLog.user_id.in_(allowed_user_ids),
                    AuditLog.actor_id.in_([str(u) for u in allowed_user_ids]),
                    AuditLog.entity_id.in_(allowed_entity_ids),
                    AuditLog.action.in_(["ANNOUNCEMENT_CREATED", "ANNOUNCEMENT_PUBLISHED", "HOLIDAY_CREATED", "ROSTER_UPDATED"]),
                )
            )

        if role == "it_admin":
            it_actions = [
                k for k, v in ACTIVITY_EVENT_CATALOG.items()
                if v.module in ("assets", "security")
                or k in ("INTEGRATION_TOGGLED", "HELPDESK_TICKET_CREATED", "HELPDESK_TICKET_RESOLVED")
            ]
            return stmt.where(
                or_(
                    AuditLog.action.in_(it_actions),
                    AuditLog.user_id == caller_user_id,
                    AuditLog.actor_id == str(caller_user_id),
                )
            )

        if role == "executive":
            # Executives see company-wide operational & summary events, not individual login/break noise
            noisy_or_sensitive = {"LOGIN_SUCCESS", "BREAK_START", "BREAK_END", "PII_UNMASK_ACCESS"}
            return stmt.where(~AuditLog.action.in_(list(noisy_or_sensitive)))

        return stmt


def can_role_view_activity(
    item: ActivityFeedItem,
    *,
    role: str,
    caller_user_id: uuid.UUID,
    caller_emp_id: uuid.UUID | None,
    team_user_ids: set[uuid.UUID],
    team_emp_ids: set[uuid.UUID],
) -> bool:
    """Enforce identical 5-role RBAC on real-time SSE events."""
    r = (role or "employee").lower()
    if r == "hr_admin":
        return True
    if r == "employee":
        if item.module == "announcements" or item.event_type == "HOLIDAY_CREATED":
            return True
        if item.actor_id == caller_user_id:
            return True
        if caller_emp_id and item.target_entity_id == str(caller_emp_id):
            return True
        return False
    if r == "manager":
        if item.visibility_scope in ("executive_hr", "hr_only") and item.module in ("payroll", "security"):
            return False
        if item.module == "announcements" or item.event_type in ("HOLIDAY_CREATED", "ROSTER_UPDATED"):
            return True
        if item.actor_id == caller_user_id or (item.actor_id and item.actor_id in team_user_ids):
            return True
        if item.target_entity_id and (
            item.target_entity_id in {str(e) for e in team_emp_ids}
            or (caller_emp_id and item.target_entity_id == str(caller_emp_id))
        ):
            return True
        return False
    if r == "it_admin":
        return (
            item.module in ("assets", "security")
            or item.event_type in ("INTEGRATION_TOGGLED", "HELPDESK_TICKET_CREATED", "HELPDESK_TICKET_RESOLVED")
            or item.actor_id == caller_user_id
        )
    if r == "executive":
        return item.event_type not in {"LOGIN_SUCCESS", "BREAK_START", "BREAK_END", "PII_UNMASK_ACCESS"}
    return False


async def publish_activity_event(company_id: uuid.UUID, payload: dict[str, Any]) -> None:
    """Broadcast a committed activity item to in-memory SSE subscribers and Redis Pub/Sub."""
    subs = _COMPANY_SUBSCRIBERS.get(company_id)
    if subs:
        for q in list(subs):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    try:
        from app.core.redis_client import redis_client
        if redis_client.is_connected() and getattr(redis_client, "_client", None):
            await redis_client._client.publish(
                f"ofc360:activity:{company_id}",
                json.dumps(payload, default=str),
            )
    except Exception as exc:
        logger.debug("Redis activity publish skipped: %s", exc)


async def record_activity(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    action: str,
    user_id: uuid.UUID | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    details: str | None = None,
    metadata: dict[str, Any] | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> AuditLog:
    """Record an AuditLog entry and schedule real-time publication ONLY after commit succeeds."""
    entry = AuditLog(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user_id,
        actor_id=str(user_id) if user_id else None,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
        metadata_json=json.dumps(metadata) if metadata else None,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    session.add(entry)

    sync_session = session.sync_session
    pending_list = sync_session.info.setdefault("_pending_activity_events", [])
    pending_list.append((company_id, entry.id))

    if not sync_session.info.get("_activity_commit_hook_registered"):
        sync_session.info["_activity_commit_hook_registered"] = True

        @event.listens_for(sync_session, "after_commit")
        def _on_after_commit(sess):
            events_to_emit = list(sess.info.pop("_pending_activity_events", []))
            if not events_to_emit:
                return
            try:
                loop = asyncio.get_running_loop()
                for cid, eid in events_to_emit:
                    loop.create_task(_emit_committed_activity(cid, eid))
            except RuntimeError:
                pass

        @event.listens_for(sync_session, "after_rollback")
        def _on_after_rollback(sess):
            sess.info.pop("_pending_activity_events", None)

    return entry


async def _emit_committed_activity(company_id: uuid.UUID, activity_id: uuid.UUID) -> None:
    try:
        from app.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as session:
            res = await session.execute(
                select(AuditLog).where(
                    AuditLog.id == activity_id,
                    AuditLog.company_id == company_id,
                )
            )
            log = res.scalar_one_or_none()
            if not log:
                return
            service = ActivityFeedService(session)
            items = await service.normalize_logs([log], company_id=company_id)
            if items:
                await publish_activity_event(
                    company_id,
                    items[0].model_dump(mode="json"),
                )
    except Exception as exc:
        logger.debug("Failed emitting committed activity %s: %s", activity_id, exc)
