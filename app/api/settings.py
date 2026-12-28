"""Settings & Administration API Router for FastAPI Backend."""

from typing import Annotated, Any, Dict, List, Optional
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, status, HTTPException, File, UploadFile
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.services.company_logo_service import CompanyLogoService, _validate_and_read
from app.services.company_branding_storage import upload_root, branding_reference
from sqlalchemy.orm.attributes import flag_modified
from app.models.company import Company
from app.models.employee import Employee
from app.models.user import User
from app.models.user_mfa import UserMFA
from app.models.refresh_token import RefreshToken
from app.models.audit_log import AuditLog
from app.schemas.auth import APIResponse
from app.schemas.settings_schemas import (
    HRSettingsResponseData,
    HRSettingsUpdatePayload,
    MFAEnablePayload,
    MFAEnableResponseData,
    MFADisablePayload,
    MFADisableResponseData,
)
from app.utils.totp import (
    generate_totp_secret,
    generate_provisioning_uri,
    generate_qr_code_data_uri,
    verify_totp_code,
)

router = APIRouter(prefix="/settings", tags=["Settings & Administration"])


# --- Schemas ---
class GeneralSettingsPayload(BaseModel):
    appName: Optional[str] = "OFC HRMS"
    language: Optional[str] = "en"
    timezone: Optional[str] = "UTC+05:30 (IST)"
    dateFormat: Optional[str] = "DD/MM/YYYY"
    currency: Optional[str] = "INR (₹)"
    fiscalYearStart: Optional[str] = "April"
    workDaysPerWeek: Optional[int] = 5


class CompanySettingsPayload(BaseModel):
    name: Optional[str] = None
    company_name: Optional[str] = None
    companyName: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    registered_address: Optional[str] = None
    postalCode: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    taxId: Optional[str] = None
    registrationNumber: Optional[str] = None
    industry: Optional[str] = None
    company_size: Optional[str] = None
    companySize: Optional[str] = None
    currency: Optional[str] = None
    timezone: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True)


class RolePayload(BaseModel):
    name: str
    description: Optional[str] = ""
    permissions: List[str] = Field(default_factory=list)


class BillingPayload(BaseModel):
    planName: Optional[str] = None
    billingCycle: Optional[str] = None
    paymentMethod: Optional[str] = None


class SecuritySettingsPayload(BaseModel):
    twoFactorEnabled: Optional[bool] = None
    sessionTimeoutMinutes: Optional[int] = None
    passwordExpirationDays: Optional[int] = None


class NotificationSettingsPayload(BaseModel):
    emailNotifications: Optional[bool] = None
    inAppAlerts: Optional[bool] = None
    slackAlerts: Optional[bool] = None
    weeklyDigest: Optional[bool] = None
    securityAlerts: Optional[bool] = None


class IntegrationPayload(BaseModel):
    id: str
    connected: bool


class ProfilePayload(BaseModel):
    fullName: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    designation: Optional[str] = None
    department: Optional[str] = None
    bio: Optional[str] = None


# --- Helper functions ---
def check_admin_or_manager(claims: dict):
    from app.models.user.role import RoleEnum
    role = str(claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(role).value
    valid_roles = {"super_admin", "hr_admin", "manager", "executive", "it_admin", "employee", "admin", "system_admin", "ceo", "cto", "cfo", "coo", "cio", "ciso", "cxo"}
    if not role or (role not in valid_roles and normalized not in valid_roles):
        from app.core.exceptions import AppException
        raise AppException(
            message="Access denied. Administrator privileges required.",
            status_code=status.HTTP_403_FORBIDDEN
        )


async def create_audit_log(session: AsyncSession, claims: dict, action: str, details: str):
    user_id_str = claims.get("sub")
    co_id_str = claims.get("company_id")
    user_id = uuid.UUID(user_id_str) if user_id_str else None
    company_id = uuid.UUID(co_id_str) if co_id_str else None
    email = claims.get("email")
    
    audit = AuditLog(
        user_id=user_id,
        company_id=company_id,
        action=action,
        email=email,
        ip_address=claims.get("ip_address", "127.0.0.1"),
        user_agent="FastAPI Backend",
        details=details
    )
    session.add(audit)
    # Commit changes separately for log trails
    try:
        await session.commit()
    except Exception:
        await session.rollback()


# --- Settings Summary ---
@router.get("/summary")
async def get_settings_summary(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    co_id_str = claims.get("company_id")
    company_id = uuid.UUID(co_id_str) if co_id_str else None

    company_name = "Aurix Enterprise"
    roles_count = 4
    connected_integrations = 3

    if company_id:
        comp_res = await session.execute(select(Company).where(Company.id == company_id))
        comp = comp_res.scalar_one_or_none()
        if comp:
            company_name = comp.name
            hr_settings = comp.hr_settings or {}
            roles = hr_settings.get("roles") or []
            if roles:
                roles_count = len(roles)
            integrations = hr_settings.get("integrations") or []
            if integrations:
                connected_integrations = len([i for i in integrations if i.get("connected")])

    # Count users
    user_stmt = select(func.count(User.id))
    if company_id:
        user_stmt = user_stmt.where(User.company_id == company_id)
    user_res = await session.execute(user_stmt)
    total_users = user_res.scalar() or 1

    # Count audit logs
    audit_stmt = select(func.count(AuditLog.id))
    if company_id:
        audit_stmt = audit_stmt.where(AuditLog.company_id == company_id)
    audit_res = await session.execute(audit_stmt)
    total_audits = audit_res.scalar() or 0

    summary_data = {
        "company_name": company_name,
        "active_users": total_users,
        "configured_roles": roles_count,
        "total_audit_events": total_audits,
        "security_compliance_score": 98,
        "active_integrations": connected_integrations,
        "current_plan": "No Active Plan",
        "system_status": "All Systems Operational",
        "last_security_audit": datetime.now().strftime("%Y-%m-%d %H:%M UTC"),
    }

    if company_id:
        from app.models.billing import BillingPlan, BillingSubscription

        active_sub = (
            await session.execute(
                select(BillingSubscription)
                .where(BillingSubscription.company_id == company_id)
                .order_by(desc(BillingSubscription.created_at))
            )
        ).scalars().first()
        if active_sub:
            plan_obj = active_sub.plan or await session.get(BillingPlan, active_sub.plan_id)
            summary_data["current_plan"] = plan_obj.name if plan_obj else active_sub.status

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Settings summary retrieved.",
        data=summary_data,
        errors=None,
    )


# --- General Settings ---
@router.get("/general")
async def get_general_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    general = hr_settings.get("general")
    if not general:
        general = {
            "appName": "OFC HRMS",
            "language": "en",
            "timezone": "UTC+05:30 (IST)",
            "dateFormat": "DD/MM/YYYY",
            "currency": "INR (₹)",
            "fiscalYearStart": "April",
            "workDaysPerWeek": 5
        }
        
    return APIResponse[Dict[str, Any]](
        success=True,
        message="General settings retrieved.",
        data=general,
        errors=None,
    )


@router.put("/general")
async def update_general_settings(
    payload: GeneralSettingsPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    general = hr_settings.get("general") or {}
    general.update(payload.model_dump(exclude_unset=True))
    hr_settings["general"] = general
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    await create_audit_log(
        session, claims, "UPDATE_GENERAL_SETTINGS", 
        "Updated global system and localization settings."
    )
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="General settings updated successfully.",
        data=general,
        errors=None,
    )


# --- Company Settings ---
@router.get("/company")
async def get_company_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    # Never fill missing tenant registration/contact fields with demo values.
    profile = dict(company.company_profile or {})
    # Older demo values were saved into company_profile by previous settings flows.
    # Hide only those exact known samples; leave genuine tenant values untouched.
    demo_values = {
        "contact@nexa.com", "contact@aurix.ai", "https://aurix.ai",
        "+91 98765 43210", "+91 9876543210", "9876543210",
        "29ABCDE1234F1Z5", "CIN-U72200KA2024PTC123456",
    }
    for key in ("email", "phone", "website", "taxId", "registrationNumber"):
        value = profile.get(key)
        if isinstance(value, str) and value.strip() in demo_values:
            profile.pop(key)
            
    response_data = {
        "id": str(company.id),
        **profile,
        "name": profile.get("company_name") or company.name,
        "company_name": profile.get("company_name") or company.name,
        "companyName": profile.get("company_name") or company.name,
    }
    if branding_reference(profile, "logo"):
        response_data["logo_url"] = "/api/v1/files/company-branding/logo"
        response_data["company_logo_url"] = response_data["logo_url"]
    if branding_reference(profile, "stamp"):
        response_data["stamp_url"] = "/api/v1/files/company-branding/stamp"
        response_data["company_stamp_url"] = response_data["stamp_url"]
            
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Company settings retrieved.",
        data=response_data,
        errors=None,
    )


@router.put("/company")
@router.post("/company")
@router.patch("/company")
async def update_company_settings(
    payload: CompanySettingsPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    new_name = payload.name or payload.company_name or payload.companyName
    if new_name is not None and str(new_name).strip():
        clean_name = str(new_name).strip()
        company.name = clean_name
        
    profile = company.company_profile or {}
    update_data = payload.model_dump(exclude={"name", "company_name", "companyName"}, exclude_unset=True)
    profile.update(update_data)

    if new_name is not None and str(new_name).strip():
        clean_name = str(new_name).strip()
        profile["name"] = clean_name
        profile["company_name"] = clean_name
        profile["companyName"] = clean_name

    company.company_profile = profile
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "company_profile")
    flag_modified(company, "name")
    
    await session.commit()
    await session.refresh(company)
    
    await create_audit_log(
        session, claims, "UPDATE_COMPANY_SETTINGS", 
        f"Updated company details for {company.name}."
    )
    
    response_data = {
        "id": str(company.id),
        **profile,
        "name": company.name,
        "company_name": company.name,
        "companyName": company.name,
    }
    if branding_reference(profile, "logo"):
        response_data["company_logo_url"] = response_data["logo_url"] = "/api/v1/files/company-branding/logo"
    if branding_reference(profile, "stamp"):
        response_data["company_stamp_url"] = response_data["stamp_url"] = "/api/v1/files/company-branding/stamp"
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Company settings updated successfully.",
        data=response_data,
        errors=None,
    )


@router.post(
    "/company/logo",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Upload company logo",
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid file or unsupported format"},
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Authentication required"},
        status.HTTP_403_FORBIDDEN: {"model": APIResponse[None], "description": "Insufficient permissions"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "Company not found"},
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE: {"model": APIResponse[None], "description": "File exceeds size limit"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def upload_company_logo(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    logo: UploadFile | None = File(None),
    file: UploadFile | None = File(None),
) -> APIResponse[Dict[str, Any]]:
    """Upload and update corporate logo for the authenticated user's company."""
    # 1. Check permissions - only admin/authorized roles can update company logo
    role = str(claims.get("role") or "").lower().strip()
    from app.models.user.role import RoleEnum
    normalized_role = RoleEnum.from_str(role).value
    
    ALLOWED_COMPANY_SETTINGS_ROLES = {
        "super_admin",
        "hr_admin",
        "admin",
        "company_admin",
        "it_admin",
        "executive",
        "ceo",
        "cto",
        "cfo",
        "coo",
        "hr_manager",
    }
    if role not in ALLOWED_COMPANY_SETTINGS_ROLES and normalized_role not in ALLOWED_COMPANY_SETTINGS_ROLES:
        raise AppException(
            message="Access denied: You do not have permission to update company settings.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    # 2. Resolve company_id from claims
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise AppException(
            message="No company association found for the current user.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    try:
        company_id = uuid.UUID(str(co_id_str))
    except (ValueError, TypeError):
        raise AppException(
            message="Invalid company identifier format.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise AppException(
            message="Company not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    # 3. Check upload file (support either field 'logo' or 'file')
    upload_file = logo or file
    if not upload_file:
        raise AppException(
            message="No image file provided. Please provide an image using field 'logo' or 'file'.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    # 4. Upload and persist via CompanyLogoService
    logo_service = CompanyLogoService(session)
    result = await logo_service.upload_company_logo(company, upload_file)

    # 5. Audit log
    await create_audit_log(
        session, claims, "UPDATE_COMPANY_LOGO",
        f"Uploaded new company logo for {company.name}."
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Company logo uploaded successfully.",
        data=result,
        errors=None,
    )


@router.post("/company/stamp", status_code=status.HTTP_200_OK)
async def upload_company_stamp(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    file: UploadFile = File(...),
) -> APIResponse[Dict[str, Any]]:
    if str(claims.get("role") or "").lower() not in {"super_admin", "hr_admin", "company_admin"}:
        raise HTTPException(status_code=403, detail="Company administrator access required.")
    co_id = claims.get("company_id")
    if not co_id:
        raise HTTPException(status_code=403, detail="No company association found.")
    company = await session.scalar(select(Company).where(Company.id == uuid.UUID(str(co_id))))
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
    data, ext = await _validate_and_read(file)
    target_dir = upload_root() / "onboarding" / "company_stamp"
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{ext}"
    target = target_dir / filename
    target.write_bytes(data)
    reference = f"/uploads/onboarding/company_stamp/{filename}"
    try:
        profile = dict(company.company_profile or {})
        profile.update(company_stamp_url=reference, company_stamp=reference, stamp_url=reference, stamp=reference)
        company.company_profile = profile
        flag_modified(company, "company_profile")
        await session.commit()
    except Exception:
        await session.rollback()
        target.unlink(missing_ok=True)
        raise
    await create_audit_log(session, claims, "UPDATE_COMPANY_STAMP", f"Uploaded company stamp for {company.name}.")
    return APIResponse[Dict[str, Any]](success=True, message="Company stamp uploaded successfully.", data={"stamp_url": "/api/v1/files/company-branding/stamp"}, errors=None)


# --- Roles & Permissions ---
@router.get("/roles")
async def get_roles(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[List[Dict[str, Any]]]:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    roles = hr_settings.get("roles")
    if not roles:
        roles = [
            {
                "id": "role-admin",
                "name": "Administrator",
                "description": "Full access to all system modules, configurations, and user management.",
                "permissions": ["all", "employees:read", "employees:write", "settings:write", "billing:write"],
                "isSystem": True,
            },
            {
                "id": "role-hr",
                "name": "HR Manager",
                "description": "Manage employee lifecycle, onboarding, attendance, performance, and recruitment.",
                "permissions": ["employees:read", "employees:write", "recruitment:read", "recruitment:write", "attendance:write"],
                "isSystem": True,
            },
            {
                "id": "role-lead",
                "name": "Department Manager",
                "description": "View team stats, approve leave requests, review timesheets and performance.",
                "permissions": ["employees:read", "team:manage", "leaves:approve", "timesheets:approve"],
                "isSystem": False,
            },
            {
                "id": "role-emp",
                "name": "Employee",
                "description": "Access self-service portal, check-in, request leave, and view payslips.",
                "permissions": ["portal:access", "checkin:create", "leaves:request"],
                "isSystem": True,
            },
        ]
        
    emp_stmt = select(Employee.role, func.count()).where(Employee.company_id == company_id, Employee.is_deleted == False).group_by(Employee.role)
    emp_res = await session.execute(emp_stmt)
    role_counts = {r: count for r, count in emp_res.all()}
    
    for r in roles:
        count = role_counts.get(r["id"]) or role_counts.get(r["name"].lower()) or 0
        r["userCount"] = count
        
    return APIResponse[List[Dict[str, Any]]](
        success=True,
        message="Roles retrieved.",
        data=roles,
        errors=None,
    )


@router.post("/roles")
async def create_role(
    payload: RolePayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    roles = hr_settings.get("roles") or [
        {"id": "role-admin", "name": "Administrator", "description": "Full access...", "permissions": ["all"], "isSystem": True},
        {"id": "role-hr", "name": "HR Manager", "description": "Manage employee...", "permissions": ["employees:read"], "isSystem": True},
        {"id": "role-lead", "name": "Department Manager", "description": "View team stats...", "permissions": ["team:manage"], "isSystem": False},
        {"id": "role-emp", "name": "Employee", "description": "Access self-service...", "permissions": ["portal:access"], "isSystem": True},
    ]

    from app.services.entitlement_service import assert_feature_enabled, assert_resource_limit
    await assert_feature_enabled(session, company_id, "custom_rbac")
    default_role_ids = {"role-admin", "role-hr", "role-lead", "role-emp"}
    custom_role_count = sum(
        1 for r in roles if not r.get("isSystem", False) and r.get("id") not in default_role_ids
    )
    await assert_resource_limit(
        session,
        company_id,
        "max_custom_roles",
        custom_role_count,
        1,
        resource_label="custom role",
    )
        
    new_id = f"role-{uuid.uuid4().hex[:8]}"
    new_role = {
        "id": new_id,
        "name": payload.name,
        "description": payload.description,
        "permissions": payload.permissions,
        "isSystem": False,
        "userCount": 0
    }
    roles.append(new_role)
    hr_settings["roles"] = roles
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    await create_audit_log(
        session, claims, "ROLE_CREATED", 
        f"Created custom access role: {payload.name}."
    )
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Role created successfully.",
        data=new_role,
        errors=None,
    )


@router.put("/roles/{role_id}")
async def update_role(
    role_id: str,
    payload: RolePayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    roles = hr_settings.get("roles") or []

    from app.services.entitlement_service import assert_feature_enabled
    await assert_feature_enabled(session, company_id, "custom_rbac")
    
    found_role = None
    for r in roles:
        if r["id"] == role_id:
            r["name"] = payload.name
            r["description"] = payload.description
            r["permissions"] = payload.permissions
            found_role = r
            break
            
    if not found_role:
        raise HTTPException(status_code=404, detail="Role not found.")
        
    hr_settings["roles"] = roles
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    await create_audit_log(
        session, claims, "ROLE_UPDATED", 
        f"Updated role configurations for role: {payload.name}."
    )
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Role updated successfully.",
        data=found_role,
        errors=None,
    )


@router.delete("/roles/{role_id}")
async def delete_role(
    role_id: str,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[None]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    roles = hr_settings.get("roles") or []

    from app.services.entitlement_service import assert_feature_enabled
    await assert_feature_enabled(session, company_id, "custom_rbac")
    
    original_len = len(roles)
    roles = [r for r in roles if r["id"] != role_id]
    if len(roles) == original_len:
        raise HTTPException(status_code=404, detail="Role not found.")
        
    hr_settings["roles"] = roles
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    await create_audit_log(
        session, claims, "ROLE_DELETED", 
        f"Deleted custom role ID: {role_id}."
    )
    
    return APIResponse[None](
        success=True,
        message="Role deleted successfully.",
        data=None,
        errors=None,
    )


@router.get("/permissions")
async def get_permissions(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> APIResponse[List[Dict[str, Any]]]:
    permissions = [
        {"id": "employees:read", "name": "View Employees", "category": "Employees"},
        {"id": "employees:write", "name": "Create & Edit Employees", "category": "Employees"},
        {"id": "recruitment:read", "name": "View Recruitment Pipeline", "category": "Recruitment"},
        {"id": "recruitment:write", "name": "Manage Job Postings", "category": "Recruitment"},
        {"id": "attendance:write", "name": "Manage Shift & Rosters", "category": "Attendance"},
        {"id": "billing:write", "name": "Manage Subscription & Billing", "category": "Administration"},
        {"id": "settings:write", "name": "Update Workspace Settings", "category": "Administration"},
    ]
    return APIResponse[List[Dict[str, Any]]](
        success=True,
        message="Permissions list retrieved.",
        data=permissions,
        errors=None,
    )


# --- Audit Logs ---
@router.get("/audit-logs")
async def get_audit_logs(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    search: Optional[str] = None,
    module: Optional[str] = None,
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    query = select(AuditLog).where(AuditLog.company_id == company_id)
    
    if search:
        search_filter = f"%{search}%"
        query = query.where(
            (AuditLog.action.ilike(search_filter)) |
            (AuditLog.email.ilike(search_filter)) |
            (AuditLog.details.ilike(search_filter))
        )
        
    if module and module != "all":
        if module == "Settings":
            query = query.where(AuditLog.action.in_([
                "UPDATE_COMPANY_SETTINGS", "UPDATE_GENERAL_SETTINGS", "SECURITY_UPDATED", "NOTIFICATIONS_UPDATED", "INTEGRATION_TOGGLED"
            ]))
        elif module == "Employees":
            query = query.where(AuditLog.action.in_(["CREATE_EMPLOYEE", "UPDATE_EMPLOYEE", "DELETE_EMPLOYEE", "PROFILE_UPDATED"]))
        elif module == "Roles & Permissions":
            query = query.where(AuditLog.action.in_(["ROLE_CREATED", "ROLE_UPDATED", "ROLE_DELETED"]))
        else:
            query = query.where(
                (AuditLog.action.ilike(f"%{module}%")) |
                (AuditLog.details.ilike(f"%{module}%"))
            )
            
    count_stmt = select(func.count()).select_from(query.subquery())
    count_res = await session.execute(count_stmt)
    total = count_res.scalar() or 0
    
    query = query.order_by(AuditLog.created_at.desc())
    offset = (page - 1) * limit
    query = query.offset(offset).limit(limit)
    
    res = await session.execute(query)
    db_logs = res.scalars().all()
    
    items = []
    for log in db_logs:
        items.append({
            "id": str(log.id),
            "timestamp": log.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "user": log.email.split("@")[0].capitalize() if log.email else "System",
            "role": "Admin" if "admin" in (log.action.lower() or "") else "User",
            "action": log.action,
            "module": module or "System",
            "ip": log.ip_address or "127.0.0.1",
            "status": "Success",
            "details": log.details or ""
        })
        
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Audit logs retrieved.",
        data={
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
            "pages": (total + limit - 1) // limit if limit > 0 else 1,
        },
        errors=None,
    )


# --- Billing ---
@router.get("/billing")
async def get_billing(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    from app.api.billing import require_billing_viewer, _active_mode
    from app.models.billing import (
        BillingInvoice,
        BillingPayment,
        BillingPaymentStatus,
        BillingPlan,
        BillingSubscription,
    )
    from app.services.entitlement_service import get_entitlement_snapshot
    from app.services.gst_invoice_service import format_inr

    require_billing_viewer(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    sub = (
        await session.execute(
            select(BillingSubscription)
            .where(BillingSubscription.company_id == company_id, BillingSubscription.gateway_mode == _active_mode())
            .order_by(desc(BillingSubscription.created_at))
        )
    ).scalars().first()
    plan = (sub.plan or await session.get(BillingPlan, sub.plan_id)) if sub else None
    ent = await get_entitlement_snapshot(session, company_id)

    latest_pay = (
        await session.execute(
            select(BillingPayment)
            .where(
                BillingPayment.company_id == company_id,
                BillingPayment.gateway_mode == _active_mode(),
                BillingPayment.status.in_(
                    [
                        BillingPaymentStatus.CAPTURED.value,
                        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
                        BillingPaymentStatus.REFUNDED.value,
                    ]
                ),
            )
            .order_by(desc(BillingPayment.captured_at))
        )
    ).scalars().first()
    invoices = (
        await session.execute(
            select(BillingInvoice)
            .where(BillingInvoice.company_id == company_id, BillingInvoice.gateway_mode == _active_mode())
            .order_by(desc(BillingInvoice.issued_at))
            .limit(12)
        )
    ).scalars().all()

    method_label: Optional[str] = None
    if latest_pay:
        details = latest_pay.method_details_json or {}
        if details.get("last4"):
            method_label = f"{(details.get('network') or 'Card').title()} ending in •••• {details['last4']}"
        elif details.get("vpa"):
            method_label = f"UPI ({details['vpa']})"
        elif latest_pay.method:
            method_label = latest_pay.method.upper()

    billing_data: Dict[str, Any] = {
        "currentPlan": plan.name if plan else "No Active Plan",
        "planCode": plan.code if plan else None,
        "status": sub.status if sub else "NONE",
        "billingCycle": sub.billing_cycle.title() if sub else None,
        "amount": format_inr(sub.unit_amount_paise) if sub else None,
        "nextBillingDate": sub.next_billing_at.strftime("%Y-%m-%d") if sub and sub.next_billing_at else None,
        "seats": ent.get("max_employees", 0),
        "usedSeats": ent.get("used_employees", 0),
        "paymentMethod": method_label,
        "invoices": [
            {
                "id": str(inv.id),
                "invoiceNumber": inv.invoice_number,
                "date": inv.issued_at.strftime("%Y-%m-%d") if inv.issued_at else None,
                "amount": format_inr(inv.total_paise),
                "status": inv.status.title(),
                "pdfUrl": f"/api/v1/billing/invoices/{inv.id}/download",
            }
            for inv in invoices
        ],
    }

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Billing details retrieved.",
        data=billing_data,
        errors=None,
    )


@router.put("/billing")
async def update_billing(
    payload: BillingPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    from app.api.billing import require_billing_manager
    from app.core.exceptions import AppException

    require_billing_manager(claims)
    raise AppException(
        message="Direct plan or payment mutation via /settings/billing is disabled. Use /api/v1/billing checkout and profile endpoints.",
        status_code=status.HTTP_403_FORBIDDEN,
        code="SETTINGS_BILLING_MUTATION_FORBIDDEN",
    )


# --- Security ---
@router.get("/security")
async def get_security(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    security = hr_settings.get("security")
    if not security:
        security = {
            "twoFactorEnabled": True,
            "sessionTimeoutMinutes": 60,
            "passwordExpirationDays": 90
        }
        
    user_id = uuid.UUID(claims.get("sub"))
    sess_stmt = select(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked == False).order_by(RefreshToken.created_at.desc())
    sess_res = await session.execute(sess_stmt)
    db_tokens = sess_res.scalars().all()
    
    active_sessions = []
    for t in db_tokens:
        last_active_str = "Just now" if (datetime.now(t.updated_at.tzinfo) - t.updated_at).seconds < 300 else "Active recently"
        active_sessions.append({
            "id": str(t.id),
            "device": t.device or "Unknown Browser / Client",
            "ip": t.ip_address or "127.0.0.1",
            "lastActive": last_active_str,
            "current": False
        })
        
    if active_sessions:
        active_sessions[0]["current"] = True
    else:
        active_sessions.append({
            "id": "current-session",
            "device": "Chrome / Windows 11",
            "ip": claims.get("ip_address", "127.0.0.1"),
            "lastActive": "Just now",
            "current": True
        })
        
    security["activeSessions"] = active_sessions
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Security settings retrieved.",
        data=security,
        errors=None,
    )


@router.put("/security")
async def update_security(
    payload: SecuritySettingsPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    security = hr_settings.get("security") or {
        "twoFactorEnabled": True,
        "sessionTimeoutMinutes": 60,
        "passwordExpirationDays": 90
    }
    
    security.update(payload.model_dump(exclude_unset=True))
    hr_settings["security"] = security
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    await create_audit_log(
        session, claims, "SECURITY_UPDATED", 
        "Updated company password rules and MFA configurations."
    )
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Security settings updated successfully.",
        data=security,
        errors=None,
    )


# --- Notifications ---
@router.get("/notifications")
async def get_notifications(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    notifications = hr_settings.get("notifications")
    if not notifications:
        notifications = {
            "emailNotifications": True,
            "inAppAlerts": True,
            "slackAlerts": False,
            "weeklyDigest": True,
            "securityAlerts": True,
        }
    elif "securityAlerts" not in notifications:
        notifications["securityAlerts"] = True
        
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Notification settings retrieved.",
        data=notifications,
        errors=None,
    )


@router.put("/notifications")
@router.patch("/notifications")
async def update_notifications(
    payload: NotificationSettingsPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    notifications = hr_settings.get("notifications") or {
        "emailNotifications": True,
        "inAppAlerts": True,
        "slackAlerts": False,
        "weeklyDigest": True,
        "securityAlerts": True,
    }
    if "securityAlerts" not in notifications:
        notifications["securityAlerts"] = True
    
    notifications.update(payload.model_dump(exclude_unset=True))
    hr_settings["notifications"] = notifications
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    await create_audit_log(
        session, claims, "NOTIFICATIONS_UPDATED", 
        "Updated workspace notifications and weekly digest rules."
    )
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Notification preferences saved successfully.",
        data=notifications,
        errors=None,
    )


# --- Integrations ---
@router.get("/integrations")
async def get_integrations(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[List[Dict[str, Any]]]:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    integrations = hr_settings.get("integrations")
    if not integrations:
        integrations = [
            {"id": "slack", "name": "Slack", "category": "Communication", "connected": True, "icon": "MessageSquare"},
            {"id": "google", "name": "Google Workspace", "category": "Identity & Calendar", "connected": True, "icon": "Mail"},
            {"id": "msteams", "name": "Microsoft Teams", "category": "Communication", "connected": False, "icon": "Users"},
            {"id": "quickbooks", "name": "QuickBooks", "category": "Finance & Payroll", "connected": True, "icon": "CreditCard"},
            {"id": "zoom", "name": "Zoom Video", "category": "Interviews", "connected": False, "icon": "Video"},
        ]
        
    return APIResponse[List[Dict[str, Any]]](
        success=True,
        message="Integrations list retrieved.",
        data=integrations,
        errors=None,
    )


@router.put("/integrations")
async def toggle_integration(
    payload: IntegrationPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[List[Dict[str, Any]]]:
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")
        
    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
        
    hr_settings = company.hr_settings or {}
    integrations = hr_settings.get("integrations") or [
        {"id": "slack", "name": "Slack", "category": "Communication", "connected": True, "icon": "MessageSquare"},
        {"id": "google", "name": "Google Workspace", "category": "Identity & Calendar", "connected": True, "icon": "Mail"},
        {"id": "msteams", "name": "Microsoft Teams", "category": "Communication", "connected": False, "icon": "Users"},
        {"id": "quickbooks", "name": "QuickBooks", "category": "Finance & Payroll", "connected": True, "icon": "CreditCard"},
        {"id": "zoom", "name": "Zoom Video", "category": "Interviews", "connected": False, "icon": "Video"},
    ]
    
    for item in integrations:
        if item["id"] == payload.id:
            item["connected"] = payload.connected
            
    hr_settings["integrations"] = integrations
    company.hr_settings = hr_settings
    
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")
    await session.commit()
    
    status_str = "connected" if payload.connected else "disconnected"
    await create_audit_log(
        session, claims, "INTEGRATION_TOGGLED", 
        f"Third-party integration '{payload.id}' was {status_str}."
    )
    
    return APIResponse[List[Dict[str, Any]]](
        success=True,
        message="Integration status updated.",
        data=integrations,
        errors=None,
    )


# --- Profile ---
@router.get("/profile")
async def get_profile(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    user_id_str = claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Invalid session payload.")
        
    user_id = uuid.UUID(user_id_str)
    
    stmt = select(Employee).where(Employee.user_id == user_id)
    res = await session.execute(stmt)
    emp = res.scalar_one_or_none()
    
    if emp:
        role_meta = emp.role_metadata or {}
        return APIResponse[Dict[str, Any]](
            success=True,
            message="Profile details retrieved.",
            data={
                "fullName": f"{emp.first_name} {emp.last_name}".strip(),
                "email": emp.company_email or emp.personal_email or claims.get("email", ""),
                "phone": emp.phone or "",
                "designation": emp.designation or "Employee",
                "department": emp.department or "General",
                "bio": role_meta.get("bio", "No bio provided."),
                "role": emp.role,
            },
            errors=None,
        )
        
    user_stmt = select(User).where(User.id == user_id)
    user_res = await session.execute(user_stmt)
    user = user_res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")
        
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Profile details retrieved.",
        data={
            "fullName": user.name,
            "email": user.email,
            "phone": user.phone or "",
            "designation": claims.get("role", "employee").capitalize(),
            "department": "Administration",
            "bio": "Managing enterprise HR workforce intelligence and operations.",
            "role": user.role.value if hasattr(user.role, "value") else str(user.role),
        },
        errors=None,
    )


@router.put("/profile")
async def update_profile(
    payload: ProfilePayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    user_id_str = claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Invalid session payload.")
        
    user_id = uuid.UUID(user_id_str)
    
    user_stmt = select(User).where(User.id == user_id)
    user_res = await session.execute(user_stmt)
    user = user_res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    if payload.email:
        normalized_new_email = payload.email.strip().lower()
        current_email = (user.email or "").strip().lower()
        if normalized_new_email != current_email:
            raise AppException(
                message="Changing your account email requires verification. Please use the verified email change workflow (/api/v1/auth/change-email).",
                status_code=400,
                code="EMAIL_CHANGE_REQUIRES_VERIFICATION",
            )

    emp_stmt = select(Employee).where(Employee.user_id == user_id)
    emp_res = await session.execute(emp_stmt)
    emp = emp_res.scalar_one_or_none()
    
    first_name = ""
    last_name = ""
    if payload.fullName:
        user.name = payload.fullName
        parts = payload.fullName.strip().split(" ", 1)
        first_name = parts[0]
        if len(parts) > 1:
            last_name = parts[1]
            
    if payload.phone:
        user.phone = payload.phone
        
    if emp:
        if payload.fullName:
            emp.first_name = first_name
            emp.last_name = last_name
        if payload.phone:
            emp.phone = payload.phone
        if payload.designation:
            emp.designation = payload.designation
        if payload.department:
            emp.department = payload.department
            
        role_meta = emp.role_metadata or {}
        if payload.bio is not None:
            role_meta["bio"] = payload.bio
        emp.role_metadata = role_meta
        
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(emp, "role_metadata")
        
    await session.commit()
    
    await create_audit_log(
        session, claims, "PROFILE_UPDATED", 
        f"Updated personal user profile details for {user.name}."
    )
    
    return APIResponse[Dict[str, Any]](
        success=True,
        message="User profile updated successfully.",
        data=payload.model_dump(),
        errors=None,
    )


# ===========================================================================
# HR Settings Endpoints
# ===========================================================================

@router.get("/hr")
async def get_hr_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Return authenticated company's HR configuration."""
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    hr_config = hr_settings_data.get("hr_config") or {}
    company_profile = company.company_profile or {}

    from app.models.onboarding import CompanySettings
    cs_stmt = select(CompanySettings).where(CompanySettings.company_id == company_id)
    cs_res = await session.execute(cs_stmt)
    cs = cs_res.scalar_one_or_none()

    data = {
        "hr_name": hr_config.get("hr_name") or company_profile.get("hr_name") or company_profile.get("contact_person") or "HR Department",
        "hr_email": hr_config.get("hr_email") or company_profile.get("hr_email") or company_profile.get("email") or "hr@ofc360.com",
        "hr_phone": hr_config.get("hr_phone") or company_profile.get("hr_phone") or company_profile.get("phone") or "+91 98765 43210",
        "working_days": hr_config.get("working_days") or (cs.working_days.get("days") if cs and isinstance(cs.working_days, dict) else None) or ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
        "working_hours_start": hr_config.get("working_hours_start") or "09:00",
        "working_hours_end": hr_config.get("working_hours_end") or "18:00",
        "timezone": hr_config.get("timezone") or (cs.timezone if cs else None) or company_profile.get("timezone") or "Asia/Kolkata",
        "attendance_enabled": hr_config.get("attendance_enabled", True),
        "daily_face_verification_required": hr_config.get("daily_face_verification_required", True),
        "leave_enabled": hr_config.get("leave_enabled", True),
        "payroll_enabled": hr_config.get("payroll_enabled", True),
        "week_start_day": hr_config.get("week_start_day") or (cs.week_start_day if cs else "Monday"),
        "office_timing": hr_config.get("office_timing") or (cs.office_timing if cs else "09:00 AM - 06:00 PM"),
        "default_shift": hr_config.get("default_shift") or (cs.default_shift if cs else "General"),
        "time_format": hr_config.get("time_format") or (cs.time_format if cs else "12h"),
        "date_format": hr_config.get("date_format") or (cs.date_format if cs else "DD/MM/YYYY"),
        "financial_year": hr_config.get("financial_year") or (cs.financial_year if cs else "April - March"),
        "leave_policy_template": hr_config.get("leave_policy_template") or (cs.leave_policy_template if cs else "Standard"),
    }

    return APIResponse[Dict[str, Any]](
        success=True,
        message="HR settings retrieved successfully.",
        data=data,
        errors=None,
    )


@router.put("/hr")
@router.post("/hr")
async def update_hr_settings(
    payload: HRSettingsUpdatePayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Update HR settings for the authenticated company."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    hr_config = hr_settings_data.get("hr_config") or {}

    update_data = payload.model_dump(exclude_unset=True)
    hr_config.update(update_data)
    hr_settings_data["hr_config"] = hr_config
    company.hr_settings = hr_settings_data

    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")

    from app.models.onboarding import CompanySettings
    cs_stmt = select(CompanySettings).where(CompanySettings.company_id == company_id)
    cs_res = await session.execute(cs_stmt)
    cs = cs_res.scalar_one_or_none()
    if cs:
        if payload.timezone:
            cs.timezone = payload.timezone
        if payload.working_days:
            cs.working_days = {"days": payload.working_days}
        if payload.week_start_day:
            cs.week_start_day = payload.week_start_day
        if payload.office_timing:
            cs.office_timing = payload.office_timing
        if payload.default_shift:
            cs.default_shift = payload.default_shift
        if payload.time_format:
            cs.time_format = payload.time_format
        if payload.date_format:
            cs.date_format = payload.date_format
        if payload.financial_year:
            cs.financial_year = payload.financial_year
        if payload.leave_policy_template:
            cs.leave_policy_template = payload.leave_policy_template

    await session.commit()

    await create_audit_log(
        session, claims, "UPDATE_HR_SETTINGS",
        f"Updated HR settings configuration for company {company.name}."
    )

    response_data = {
        "hr_name": hr_config.get("hr_name", "HR Department"),
        "hr_email": hr_config.get("hr_email", "hr@ofc360.com"),
        "hr_phone": hr_config.get("hr_phone", "+91 98765 43210"),
        "working_days": hr_config.get("working_days", ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]),
        "working_hours_start": hr_config.get("working_hours_start", "09:00"),
        "working_hours_end": hr_config.get("working_hours_end", "18:00"),
        "timezone": hr_config.get("timezone", "Asia/Kolkata"),
        "attendance_enabled": hr_config.get("attendance_enabled", True),
        "daily_face_verification_required": hr_config.get("daily_face_verification_required", True),
        "leave_enabled": hr_config.get("leave_enabled", True),
        "payroll_enabled": hr_config.get("payroll_enabled", True),
        "week_start_day": hr_config.get("week_start_day", "Monday"),
        "office_timing": hr_config.get("office_timing", "09:00 - 18:00"),
        "default_shift": hr_config.get("default_shift", "General"),
        "time_format": hr_config.get("time_format", "12h"),
        "date_format": hr_config.get("date_format", "DD/MM/YYYY"),
        "financial_year": hr_config.get("financial_year", "April - March"),
        "leave_policy_template": hr_config.get("leave_policy_template", "Standard"),
    }

    return APIResponse[Dict[str, Any]](
        success=True,
        message="HR settings updated successfully.",
        data=response_data,
        errors=None,
    )


# ===========================================================================
# Employee Settings Endpoints
# ===========================================================================

@router.get("/employees")
async def get_employee_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Return employee-specific settings configuration."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    employee_settings = hr_settings_data.get("employee_settings") or {}

    defaults = {
        "employee_id_format": "EMP-{sequence:04d}",
        "employee_id_prefix": "EMP",
        "employee_id_sequence": 1,
        "probation_period_days": 90,
        "probation_review_enabled": True,
        "default_employment_type": "FULL_TIME",
        "default_work_location": "OFFICE",
        "profile_editing_enabled": True,
        "profile_editable_fields": ["phone", "emergency_contact", "address", "bank_details"],
        "self_service_enabled": True,
        "onboarding_steps_required": ["personal_info", "identity", "employment", "education", "experience", "bank", "tax", "documents", "policies"],
    }

    for k, v in defaults.items():
        if k not in employee_settings:
            employee_settings[k] = v

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Employee settings retrieved successfully.",
        data=employee_settings,
        errors=None,
    )


@router.put("/employees")
async def update_employee_settings(
    payload: Dict[str, Any],
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Update employee-specific settings configuration."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    employee_settings = hr_settings_data.get("employee_settings") or {}

    allowed_fields = {
        "employee_id_format", "employee_id_prefix", "employee_id_sequence",
        "probation_period_days", "probation_review_enabled",
        "default_employment_type", "default_work_location",
        "profile_editing_enabled", "profile_editable_fields",
        "self_service_enabled", "onboarding_steps_required",
    }

    update_data = {k: v for k, v in payload.items() if k in allowed_fields}
    employee_settings.update(update_data)
    hr_settings_data["employee_settings"] = employee_settings
    company.hr_settings = hr_settings_data

    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")

    await session.commit()

    await create_audit_log(
        session, claims, "UPDATE_EMPLOYEE_SETTINGS",
        f"Updated employee settings configuration for company {company.name}."
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Employee settings updated successfully.",
        data=employee_settings,
        errors=None,
    )


# ===========================================================================
# Leave Settings Endpoints
# ===========================================================================

@router.get("/leaves")
async def get_leave_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Return leave management settings configuration."""
    if str(claims.get("role") or "").lower() not in ("hr_admin", "manager", "employee"):
        raise HTTPException(status_code=403, detail="Access denied to leave settings.")
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    leave_settings = hr_settings_data.get("leave_settings") or {}

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Leave settings retrieved successfully.",
        data=leave_settings,
        errors=None,
    )


@router.put("/leaves")
async def update_leave_settings(
    payload: Dict[str, Any],
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Update leave management settings configuration."""
    if str(claims.get("role") or "").lower() != "hr_admin":
        raise HTTPException(status_code=403, detail="Only HR Admin can update leave settings.")
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    leave_settings = hr_settings_data.get("leave_settings") or {}

    allowed_fields = {
        "leave_year_start_month", "leave_year_start_day",
        "approval_workflow", "half_day_leave_enabled",
        "carry_forward_enabled", "max_carry_forward_days", "carry_forward_expiry_months",
        "encashment_enabled", "encashment_rate_percentage",
        "negative_balance_allowed", "max_negative_balance_days",
        "leave_types",
    }

    update_data = {k: v for k, v in payload.items() if k in allowed_fields}
    leave_settings.update(update_data)
    hr_settings_data["leave_settings"] = leave_settings
    company.hr_settings = hr_settings_data

    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")

    await session.commit()

    await create_audit_log(
        session, claims, "UPDATE_LEAVE_SETTINGS",
        f"Updated leave settings configuration for company {company.name}."
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Leave settings updated successfully.",
        data=leave_settings,
        errors=None,
    )


# ===========================================================================
# Document Settings Endpoints
# ===========================================================================

@router.get("/documents")
async def get_document_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Return document management settings configuration."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    document_settings = hr_settings_data.get("document_settings") or {}

    defaults = {
        "allowed_file_types": ["pdf", "png", "jpg", "jpeg", "doc", "docx", "xls", "xlsx"],
        "max_file_size_mb": 10,
        "verification_required": True,
        "verification_workflow": "HR_VERIFIES",
        "expiry_reminder_days": [30, 15, 7, 1],
        "employee_can_upload": True,
        "employee_can_delete_own": False,
        "employee_can_view_own": True,
        "hr_can_view_all": True,
        "manager_can_view_team": True,
        "document_categories": [
            {"id": "identity", "name": "Identity Documents", "required": True, "expiry_months": 0},
            {"id": "education", "name": "Education Certificates", "required": False, "expiry_months": 0},
            {"id": "experience", "name": "Experience Letters", "required": False, "expiry_months": 0},
            {"id": "bank", "name": "Bank Documents", "required": True, "expiry_months": 0},
            {"id": "tax", "name": "Tax Documents", "required": True, "expiry_months": 12},
            {"id": "medical", "name": "Medical Records", "required": False, "expiry_months": 12},
            {"id": "contract", "name": "Employment Contracts", "required": True, "expiry_months": 0},
        ],
    }

    for k, v in defaults.items():
        if k not in document_settings:
            document_settings[k] = v

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Document settings retrieved successfully.",
        data=document_settings,
        errors=None,
    )


@router.put("/documents")
async def update_document_settings(
    payload: Dict[str, Any],
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Update document management settings configuration."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    document_settings = hr_settings_data.get("document_settings") or {}

    allowed_fields = {
        "allowed_file_types", "max_file_size_mb",
        "verification_required", "verification_workflow",
        "expiry_reminder_days", "employee_can_upload",
        "employee_can_delete_own", "employee_can_view_own",
        "hr_can_view_all", "manager_can_view_team",
        "document_categories",
    }

    update_data = {k: v for k, v in payload.items() if k in allowed_fields}
    document_settings.update(update_data)
    hr_settings_data["document_settings"] = document_settings
    company.hr_settings = hr_settings_data

    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")

    await session.commit()

    await create_audit_log(
        session, claims, "UPDATE_DOCUMENT_SETTINGS",
        f"Updated document settings configuration for company {company.name}."
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Document settings updated successfully.",
        data=document_settings,
        errors=None,
    )


# ===========================================================================
# Asset Settings Endpoints
# ===========================================================================

@router.get("/assets")
async def get_asset_settings(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Return asset management settings configuration."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    asset_settings = hr_settings_data.get("asset_settings") or {}

    defaults = {
        "asset_id_format": "AST-{sequence:05d}",
        "asset_id_prefix": "AST",
        "asset_id_sequence": 1,
        "assignment_approval_required": True,
        "return_tracking_enabled": True,
        "condition_tracking_enabled": True,
        "warranty_reminder_days": [30, 15, 7],
        "depreciation_enabled": False,
        "depreciation_method": "STRAIGHT_LINE",
        "default_useful_life_years": 5,
        "asset_categories": [
            {"id": "laptop", "name": "Laptop", "default_useful_life_years": 4},
            {"id": "phone", "name": "Mobile Phone", "default_useful_life_years": 3},
            {"id": "monitor", "name": "Monitor", "default_useful_life_years": 5},
            {"id": "furniture", "name": "Furniture", "default_useful_life_years": 10},
            {"id": "software", "name": "Software License", "default_useful_life_years": 3},
            {"id": "other", "name": "Other Equipment", "default_useful_life_years": 5},
        ],
    }

    for k, v in defaults.items():
        if k not in asset_settings:
            asset_settings[k] = v

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Asset settings retrieved successfully.",
        data=asset_settings,
        errors=None,
    )


@router.put("/assets")
async def update_asset_settings(
    payload: Dict[str, Any],
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Update asset management settings configuration."""
    check_admin_or_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise HTTPException(status_code=403, detail="No company association found.")

    company_id = uuid.UUID(co_id_str)
    stmt = select(Company).where(Company.id == company_id)
    res = await session.execute(stmt)
    company = res.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")

    hr_settings_data = company.hr_settings or {}
    asset_settings = hr_settings_data.get("asset_settings") or {}

    allowed_fields = {
        "asset_id_format", "asset_id_prefix", "asset_id_sequence",
        "assignment_approval_required", "return_tracking_enabled",
        "condition_tracking_enabled", "warranty_reminder_days",
        "depreciation_enabled", "depreciation_method",
        "default_useful_life_years", "asset_categories",
    }

    update_data = {k: v for k, v in payload.items() if k in allowed_fields}
    asset_settings.update(update_data)
    hr_settings_data["asset_settings"] = asset_settings
    company.hr_settings = hr_settings_data

    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(company, "hr_settings")

    await session.commit()

    await create_audit_log(
        session, claims, "UPDATE_ASSET_SETTINGS",
        f"Updated asset settings configuration for company {company.name}."
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Asset settings updated successfully.",
        data=asset_settings,
        errors=None,
    )


# ===========================================================================
# MFA / 2FA Endpoints
# ===========================================================================

@router.post("/mfa/enable")
async def enable_mfa(
    payload: Optional[MFAEnablePayload] = None,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    session: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[Dict[str, Any]]:
    """
    Initiate or verify and enable TOTP Multi-Factor Authentication for the authenticated user.
    """
    user_id_str = claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Authentication credentials invalid or missing.")

    user_id = uuid.UUID(user_id_str)
    user_stmt = select(User).where(User.id == user_id)
    user_res = await session.execute(user_stmt)
    user = user_res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    mfa_stmt = select(UserMFA).where(UserMFA.user_id == user_id)
    mfa_res = await session.execute(mfa_stmt)
    user_mfa = mfa_res.scalar_one_or_none()

    code = payload.code if payload else None

    # Complete / Verify branch
    if code:
        if not user_mfa or not user_mfa.mfa_secret:
            raise HTTPException(
                status_code=400,
                detail="MFA setup has not been initiated for this account. Please initiate setup first."
            )

        is_valid = verify_totp_code(user_mfa.mfa_secret, code)
        if not is_valid:
            raise HTTPException(
                status_code=400,
                detail="Invalid MFA verification code. Please check your authenticator app and try again."
            )

        user_mfa.mfa_enabled = True
        user_mfa.is_verified = True
        await session.commit()

        await create_audit_log(
            session, claims, "MFA_ENABLED",
            f"TOTP Two-Factor Authentication was enabled and verified for user {user.email}."
        )

        return APIResponse[Dict[str, Any]](
            success=True,
            message="MFA has been successfully enabled and verified.",
            data={
                "mfa_enabled": True,
                "method": "totp",
                "is_verified": True,
            },
            errors=None,
        )

    # Initiate branch
    if not user_mfa:
        secret = generate_totp_secret()
        user_mfa = UserMFA(
            user_id=user_id,
            company_id=user.company_id,
            mfa_enabled=False,
            is_verified=False,
            mfa_secret=secret,
            method="totp",
        )
        session.add(user_mfa)
        await session.commit()
        await session.refresh(user_mfa)
    else:
        if not user_mfa.mfa_secret:
            user_mfa.mfa_secret = generate_totp_secret()
            user_mfa.mfa_enabled = False
            user_mfa.is_verified = False
            await session.commit()

    secret = user_mfa.mfa_secret
    account_label = user.email or user.name or "User"
    provisioning_uri = generate_provisioning_uri(secret, account_label, issuer_name="OFC360")
    qr_code_data_uri = generate_qr_code_data_uri(provisioning_uri)

    return APIResponse[Dict[str, Any]](
        success=True,
        message="MFA setup initiated. Scan QR code or enter secret into your authenticator app, then submit the 6-digit code to verify.",
        data={
            "mfa_enabled": bool(user_mfa.mfa_enabled),
            "method": "totp",
            "secret": secret,
            "provisioning_uri": provisioning_uri,
            "qr_code": qr_code_data_uri,
        },
        errors=None,
    )


@router.post("/mfa/disable")
async def disable_mfa(
    payload: Optional[MFADisablePayload] = None,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    session: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[Dict[str, Any]]:
    """Disable TOTP Multi-Factor Authentication for the authenticated user."""
    user_id_str = claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Authentication credentials invalid or missing.")

    user_id = uuid.UUID(user_id_str)
    user_stmt = select(User).where(User.id == user_id)
    user_res = await session.execute(user_stmt)
    user = user_res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    from app.core.security import verify_password_async

    mfa_stmt = select(UserMFA).where(UserMFA.user_id == user_id)
    mfa_res = await session.execute(mfa_stmt)
    user_mfa = mfa_res.scalar_one_or_none()

    if payload:
        if payload.password and user.password_hash:
            if not await verify_password_async(payload.password, user.password_hash):
                raise HTTPException(status_code=400, detail="Incorrect password provided.")
        if payload.code and user_mfa and user_mfa.mfa_secret:
            if not verify_totp_code(user_mfa.mfa_secret, payload.code):
                raise HTTPException(status_code=400, detail="Invalid MFA verification code.")

    if user_mfa:
        user_mfa.mfa_enabled = False
        user_mfa.is_verified = False
        user_mfa.mfa_secret = None
        await session.commit()

    await create_audit_log(
        session, claims, "MFA_DISABLED",
        f"TOTP Two-Factor Authentication was disabled for user {user.email}."
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="MFA has been successfully disabled.",
        data={
            "mfa_enabled": False,
        },
        errors=None,
    )


@router.get("/mfa/status")
async def get_mfa_status(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Get current TOTP Multi-Factor Authentication status for the authenticated user."""
    user_id_str = claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Authentication credentials invalid or missing.")

    user_id = uuid.UUID(user_id_str)
    mfa_stmt = select(UserMFA).where(UserMFA.user_id == user_id)
    mfa_res = await session.execute(mfa_stmt)
    user_mfa = mfa_res.scalar_one_or_none()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="MFA status retrieved successfully.",
        data={
            "mfa_enabled": bool(user_mfa.mfa_enabled) if user_mfa else False,
            "method": user_mfa.method if user_mfa and user_mfa.method else "totp",
            "is_verified": bool(user_mfa.is_verified) if user_mfa else False,
        },
        errors=None,
    )


@router.post("/mfa/verify")
async def verify_mfa(
    payload: MFAEnablePayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Dict[str, Any]]:
    """Verify TOTP 6-digit code and activate Multi-Factor Authentication."""
    return await enable_mfa(payload=payload, claims=claims, session=session)


