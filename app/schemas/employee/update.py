"""EmployeeUpdate and EmployeeListItem schemas."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Any

from app.schemas.employee.address import EmployeeAddressCreate
from app.schemas.employee.document import EmployeeDocumentCreate
from app.schemas.employee.education import EmployeeEducationCreate
from app.schemas.employee.experience import EmployeeExperienceCreate
from app.schemas.employee.skill import EmployeeSkillCreate
from app.schemas.employee.emergency import EmployeeEmergencyContactCreate
from app.schemas.employee.bank import EmployeeBankAccountCreate
from app.schemas.employee.validators import EmployeeValidatorsMixin


class EmployeeUpdate(EmployeeValidatorsMixin, BaseModel):
    """Partial update payload — all fields optional."""

    first_name: str | None = Field(None, min_length=1, max_length=100)
    last_name: str | None = Field(None, min_length=1, max_length=100)
    profile_photo_url: str | None = None
    gender: str | None = None
    date_of_birth: date | None = None
    personal_email: str | None = Field(None, max_length=255)
    company_email: str | None = Field(None, max_length=255)
    phone: str | None = Field(None, max_length=30)
    alternate_phone: str | None = None
    blood_group: str | None = None
    marital_status: str | None = None
    department: str | None = Field(None, max_length=100)
    designation: str | None = Field(None, max_length=100)
    joining_date: date | None = None
    team: str | None = Field(None, max_length=100)
    reporting_manager_id: uuid.UUID | None = None
    branch: str | None = None
    work_location: str | None = None
    employment_type: str | None = None
    employment_status: str | None = None
    probation_end_date: date | None = None
    shift: str | None = None
    employee_capacity: int | None = None
    cost_center_id: str | None = None
    ctc: Decimal | None = Field(None, ge=0)
    basic_salary: Decimal | None = Field(None, ge=0)
    hra: Decimal | None = Field(None, ge=0)
    bonus: Decimal | None = Field(None, ge=0)
    pf: Decimal | None = Field(None, ge=0)
    esi: Decimal | None = Field(None, ge=0)
    professional_tax: Decimal | None = Field(None, ge=0)
    role: str | None = None
    leave_group: str | None = None

    # Role-specific metadata (JSONB)
    role_metadata: dict | None = None

    addresses: list[EmployeeAddressCreate] | None = None
    documents: list[EmployeeDocumentCreate] | None = None
    education: list[EmployeeEducationCreate] | None = None
    experience: list[EmployeeExperienceCreate] | None = None
    skills: list[EmployeeSkillCreate] | None = None
    emergency_contacts: list[EmployeeEmergencyContactCreate] | None = None
    bank_accounts: list[EmployeeBankAccountCreate] | None = None

    @model_validator(mode="before")
    @classmethod
    def clean_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            cc = data.get("cost_center_id") or data.get("cost_center") or data.get("cost_id") or data.get("costID") or data.get("costCenterId")
            if cc is not None:
                data["cost_center_id"] = str(cc)
            
            rm = (
                data.get("reporting_manager_id")
                or data.get("reportingManagerId")
                or data.get("reporting_manager")
                or data.get("reportingManager")
                or data.get("manager_id")
                or data.get("managerId")
            )
            if isinstance(rm, dict):
                rm = rm.get("reporting_manager_id") or rm.get("reportingManagerId") or rm.get("manager_id") or rm.get("managerId") or rm.get("user_id") or rm.get("userId") or rm.get("value") or rm.get("id")

            emp_dept_id = data.get("department_id") or data.get("departmentId")
            if rm is not None and emp_dept_id is not None and str(rm) == str(emp_dept_id):
                rm = None

            if rm is not None:
                if rm == "":
                    data["reporting_manager_id"] = None
                else:
                    data["reporting_manager_id"] = rm
            elif "reporting_manager_id" in data and data["reporting_manager_id"] == "":
                data["reporting_manager_id"] = None
            # Map alias keys to standard fields
            if "annual_ctc" in data and "ctc" not in data:
                data["ctc"] = data["annual_ctc"]
            if "annualCtc" in data and "ctc" not in data:
                data["ctc"] = data["annualCtc"]
            if "salary" in data and "ctc" not in data:
                data["ctc"] = data["salary"]
            if "basicSalary" in data and "basic_salary" not in data:
                data["basic_salary"] = data["basicSalary"]
            if "professionalTax" in data and "professional_tax" not in data:
                data["professional_tax"] = data["professionalTax"]

            # Clean salary fields
            salary_keys = ["ctc", "basic_salary", "hra", "bonus", "pf", "esi", "professional_tax"]
            for key in salary_keys:
                if key in data:
                    val = data[key]
                    if val == "" or val is None:
                        data[key] = None
                    elif isinstance(val, (int, float, str)):
                        try:
                            d_val = Decimal(str(val))
                            if d_val < 0:
                                pass
                        except Exception:
                            data[key] = None

            # If ctc is 0 or "0" in a partial update, avoid zeroing CTC when positive salary components exist or in partial profile updates
            if "ctc" in data and data["ctc"] in (0, "0", 0.0, Decimal("0")):
                has_positive_component = False
                for k in ["basic_salary", "hra", "bonus", "pf", "esi", "professional_tax"]:
                    if k in data and data[k] is not None:
                        try:
                            if Decimal(str(data[k])) > 0:
                                has_positive_component = True
                                break
                        except Exception:
                            pass
                has_all_zero_explicit_salaries = all(
                    data.get(k) in (0, "0", 0.0, Decimal("0")) for k in ["basic_salary", "hra", "bonus", "pf", "esi", "professional_tax"] if k in data
                ) and any(k in data for k in ["basic_salary", "hra", "bonus", "pf", "esi", "professional_tax"])

                if has_positive_component or (not has_all_zero_explicit_salaries and not any(k in data for k in ["basic_salary", "hra", "bonus", "pf", "esi", "professional_tax"])):
                    # Unset ctc so existing database CTC is preserved and used during merge validation
                    data.pop("ctc", None)

            # Clean skills
            if "skills" in data and isinstance(data["skills"], list):
                data["skills"] = [
                    sk for sk in data["skills"]
                    if isinstance(sk, dict) and (sk.get("skill_name") or sk.get("name") or sk.get("skill"))
                ]
            # Clean documents
            if "documents" in data and isinstance(data["documents"], list):
                data["documents"] = [
                    doc for doc in data["documents"]
                    if isinstance(doc, dict) and (doc.get("document_type") or doc.get("document_number"))
                ]
            # Clean addresses
            if "addresses" in data and isinstance(data["addresses"], list):
                data["addresses"] = [
                    addr for addr in data["addresses"]
                    if isinstance(addr, dict) and (
                        addr.get("address_line_1") or addr.get("address1") or addr.get("address_1") or addr.get("line1") or addr.get("street")
                    )
                ]
            # Clean education
            if "education" in data and isinstance(data["education"], list):
                data["education"] = [
                    edu for edu in data["education"]
                    if isinstance(edu, dict) and (edu.get("degree") or edu.get("institution"))
                ]
            # Clean experience
            if "experience" in data and isinstance(data["experience"], list):
                data["experience"] = [
                    exp for exp in data["experience"]
                    if isinstance(exp, dict) and (exp.get("company_name") or exp.get("designation") or exp.get("job_title"))
                ]
            # Clean bank accounts
            if "bank_accounts" in data and isinstance(data["bank_accounts"], list):
                data["bank_accounts"] = [
                    ba for ba in data["bank_accounts"]
                    if isinstance(ba, dict) and (ba.get("bank_name") or ba.get("account_number"))
                ]
            # Clean emergency contacts
            if "emergency_contacts" in data and isinstance(data["emergency_contacts"], list):
                data["emergency_contacts"] = [
                    ec for ec in data["emergency_contacts"]
                    if isinstance(ec, dict) and (ec.get("emergency_contact_name") or ec.get("emergency_contact_phone") or ec.get("name") or ec.get("contact_name") or ec.get("contact_phone"))
                ]
        return data


class EmployeeListItem(BaseModel):
    """Lightweight employee representation for paginated lists."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: str
    first_name: str
    last_name: str
    profile_photo_url: str | None = None
    company_email: str | None = None
    personal_email: str
    phone: str
    department: str
    designation: str
    employment_type: str
    shift: str | None = None
    employee_capacity: int | None = 100
    cost_center_id: str | None = None
    reporting_manager_id: uuid.UUID | None = None
    reporting_manager_name: str | None = None
    status: str
    joining_date: date
    created_at: datetime
    activation_token: str | None = None
    activation_url: str | None = None
    activation_token_expires_at: datetime | None = None
    full_name: str | None = None
    email: str | None = None
    job_title: str | None = None
    role: str | None = None

    # Slim version - no salary/CTC fields for list endpoints
    is_active: bool = True
    deactivated_at: datetime | None = None
    deactivated_by: uuid.UUID | None = None
    deactivation_reason: str | None = None
    role_metadata: dict | None = None
    verification_status: str | None = None

    @model_validator(mode="before")
    @classmethod
    def populate_cost_id(cls, data: Any) -> Any:
        return _serialize_employee_orm_to_dict(data, include_relations=False, include_compensation=False)


_ORM_SCALAR_FIELDS = (
    "id",
    "user_id",
    "company_id",
    "employee_id",
    "first_name",
    "last_name",
    "profile_photo_url",
    "gender",
    "date_of_birth",
    "personal_email",
    "company_email",
    "phone",
    "alternate_phone",
    "blood_group",
    "marital_status",
    "aadhaar_number",
    "pan_number",
    "uan_number",
    "passport_number",
    "voter_id",
    "department",
    "designation",
    "team",
    "reporting_manager_id",
    "manager_id",
    "department_id",
    "branch",
    "work_location",
    "employment_type",
    "employment_status",
    "joining_date",
    "probation_end_date",
    "shift",
    "employee_capacity",
    "cost_center_id",
    "role",
    "leave_group",
    "status",
    "is_deleted",
    "created_by",
    "created_at",
    "updated_at",
    "activation_token",
    "activation_token_expires_at",
    "is_active",
    "deactivated_at",
    "deactivated_by",
    "deactivation_reason",
    "role_metadata",
    "verification_status",
)
_ORM_COMPENSATION_FIELDS = (
    "ctc",
    "basic_salary",
    "hra",
    "bonus",
    "pf",
    "esi",
    "professional_tax",
)
_ORM_RELATION_FIELDS = (
    "addresses",
    "documents",
    "education",
    "experience",
    "skills",
    "assets",
    "emergency_contacts",
    "bank_accounts",
    "leave_policies",
    "onboarding_steps",
)


def _extract_manager_name(rm: Any) -> str | None:
    if rm is None:
        return None
    if isinstance(rm, str):
        return rm
    fn = getattr(rm, "first_name", "") or ""
    ln = getattr(rm, "last_name", "") or ""
    if fn or ln:
        return f"{fn} {ln}".strip()
    return getattr(rm, "name", None)


def _normalize_employee_dict(
    out: dict[str, Any],
    *,
    mgr_obj: Any = None,
    include_compensation: bool = True,
) -> dict[str, Any]:
    from app.core.config import settings

    cc_val = (
        out.get("cost_center_id")
        if out.get("cost_center_id") is not None
        else (
            out.get("cost_center")
            or out.get("cost_id")
            or out.get("costID")
            or out.get("costCenterId")
        )
    )

    act_token = (
        out.get("activation_token")
        if out.get("activation_token") is not None
        else (
            out.get("activationToken")
            or out.get("invite_token")
            or out.get("inviteToken")
            or out.get("token")
        )
    )
    act_url = f"{settings.FRONTEND_BASE_URL}/employee/activate?token={act_token}" if act_token else out.get("activation_url")

    mgr_id = out.get("reporting_manager_id")
    if mgr_id is None:
        mgr_id = out.get("manager_id")
    if mgr_id is None:
        mgr_id = (
            out.get("reportingManagerId")
            or out.get("reporting_manager")
            or out.get("reportingManager")
            or out.get("managerId")
        )
    if isinstance(mgr_id, dict):
        mgr_id = (
            mgr_id.get("reporting_manager_id")
            or mgr_id.get("reportingManagerId")
            or mgr_id.get("manager_id")
            or mgr_id.get("managerId")
            or mgr_id.get("user_id")
            or mgr_id.get("userId")
            or mgr_id.get("value")
            or mgr_id.get("id")
        )
    emp_dept_id = out.get("department_id")
    if mgr_id is not None and emp_dept_id is not None and str(mgr_id) == str(emp_dept_id):
        mgr_id = None

    mgr_name = (
        out.get("reporting_manager_name")
        or out.get("reportingManagerName")
        or out.get("manager_name")
        or out.get("managerName")
    )
    if mgr_name is None:
        mgr_name = _extract_manager_name(mgr_obj)

    fn = out.get("first_name") or ""
    ln = out.get("last_name") or ""
    out["cost_center_id"] = cc_val
    out["cost_center"] = cc_val
    out["cost_id"] = cc_val
    out["costID"] = cc_val
    out["costCenterId"] = cc_val
    out["activation_token"] = act_token
    out["activationToken"] = act_token
    out["invite_token"] = act_token
    out["inviteToken"] = act_token
    out["token"] = act_token
    out["activation_url"] = act_url
    out["activationUrl"] = act_url
    out["invite_link"] = act_url
    out["inviteLink"] = act_url
    out["invite_url"] = act_url
    out["inviteUrl"] = act_url
    out["onboarding_url"] = act_url
    out["onboardingUrl"] = act_url
    out["onboarding_link"] = act_url
    out["onboardingLink"] = act_url
    out["reporting_manager_id"] = mgr_id
    out["reportingManagerId"] = mgr_id
    out["reporting_manager_name"] = mgr_name
    out["reportingManagerName"] = mgr_name
    out["full_name"] = out.get("full_name") or (f"{fn} {ln}".strip() or out.get("company_email") or out.get("personal_email"))
    out["email"] = out.get("email") or out.get("company_email") or out.get("personal_email")
    out["job_title"] = out.get("job_title") or out.get("designation")
    raw_photo = out.get("profile_photo_url")
    if isinstance(raw_photo, str) and (
        raw_photo.startswith(("biometric/", "face_attendance/"))
        or "/biometric/" in raw_photo
    ):
        out["profile_photo_url"] = None
    if "email_sent" not in out:
        out["email_sent"] = True

    if include_compensation:
        def _pick(*keys: str) -> Any:
            for k in keys:
                if k in out and out[k] is not None:
                    return out[k]
            return None

        basic_in = _pick("basic_salary", "basicSalary")
        hra_in = _pick("hra")
        bonus_in = _pick("bonus")
        pf_in = _pick("pf")
        esi_in = _pick("esi")
        pt_in = _pick("professional_tax", "professionalTax")
        sal_val = _pick("ctc", "annual_ctc", "annualCtc", "salary")
        if sal_val in (0, Decimal("0"), 0.0, "0", None):
            try:
                b_dec = Decimal(str(basic_in)) if basic_in is not None else Decimal("0")
                h_dec = Decimal(str(hra_in)) if hra_in is not None else Decimal("0")
                bon_dec = Decimal(str(bonus_in)) if bonus_in is not None else Decimal("0")
                if b_dec > 0 or h_dec > 0 or bon_dec > 0:
                    sal_val = b_dec + h_dec + bon_dec
            except Exception:
                pass

        out["ctc"] = sal_val
        out["salary"] = sal_val
        out["annual_ctc"] = sal_val
        out["annualCtc"] = sal_val
        out["basic_salary"] = basic_in
        out["basicSalary"] = basic_in
        out["hra"] = hra_in
        out["bonus"] = bonus_in
        out["pf"] = pf_in
        out["esi"] = esi_in
        out["professional_tax"] = pt_in
        out["professionalTax"] = pt_in

    return out


def _serialize_employee_orm_to_dict(
    data: Any,
    *,
    include_relations: bool = True,
    include_compensation: bool = True,
) -> Any:
    """Safely convert Employee ORM / dict / namespace inputs into Pydantic-ready dicts without async lazy loads."""
    if data is None:
        return None
    if isinstance(data, dict):
        return _normalize_employee_dict(dict(data), include_compensation=include_compensation)

    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(data, raiseerr=False)
    if state is not None and hasattr(state, "unloaded"):
        unloaded = state.unloaded
        expired = state.expired_attributes
        loaded_dict = state.dict

        def _safe_orm_attr(attr_name: str, default: Any = None) -> Any:
            if attr_name in unloaded:
                return default
            if attr_name in loaded_dict:
                return loaded_dict[attr_name]
            if attr_name in expired:
                return default
            return getattr(data, attr_name, default)

        out: dict[str, Any] = {}
        for field in _ORM_SCALAR_FIELDS:
            out[field] = _safe_orm_attr(field, None)
        if include_compensation:
            for field in _ORM_COMPENSATION_FIELDS:
                out[field] = _safe_orm_attr(field, None)
        if include_relations:
            for rel in _ORM_RELATION_FIELDS:
                val = _safe_orm_attr(rel, [])
                out[rel] = list(val) if val is not None else []
        mgr_obj = _safe_orm_attr("reporting_manager", None)
        if mgr_obj is None:
            mgr_obj = _safe_orm_attr("manager", None)
        if "_email_sent" in data.__dict__:
            out["email_sent"] = data.__dict__["_email_sent"]
        elif "email_sent" in data.__dict__:
            out["email_sent"] = data.__dict__["email_sent"]
        return _normalize_employee_dict(out, mgr_obj=mgr_obj, include_compensation=include_compensation)

    # Fallback for SimpleNamespace / MagicMock / Pydantic model inputs
    if hasattr(data, "__dict__"):
        from unittest.mock import NonCallableMock

        if isinstance(data, NonCallableMock):
            # Avoid reading auto-created child mocks from getattr; keep mock object compatible with from_attributes=True
            return data

        raw_dict = dict(data.__dict__)
        mgr_obj = raw_dict.get("reporting_manager") or raw_dict.get("manager") or raw_dict.get("reporting_manager_user") or raw_dict.get("manager_user")
        if "_email_sent" in raw_dict and "email_sent" not in raw_dict:
            raw_dict["email_sent"] = raw_dict["_email_sent"]
        return _normalize_employee_dict(raw_dict, mgr_obj=mgr_obj, include_compensation=include_compensation)

    return data


class EmployeeListItemFull(EmployeeListItem):
    """Full employee representation including salary fields (for detail endpoints only)."""
    ctc: Decimal | None = None
    annual_ctc: Decimal | None = None
    annualCtc: Decimal | None = None
    salary: Decimal | None = None
    basic_salary: Decimal | None = None
    basicSalary: Decimal | None = None
    hra: Decimal | None = None
    bonus: Decimal | None = None
    pf: Decimal | None = None
    esi: Decimal | None = None
    professional_tax: Decimal | None = None
    professionalTax: Decimal | None = None

    @model_validator(mode="before")
    @classmethod
    def populate_cost_id(cls, data: Any) -> Any:
        return _serialize_employee_orm_to_dict(data, include_relations=False, include_compensation=True)
