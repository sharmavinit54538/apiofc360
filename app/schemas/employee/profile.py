"""EmployeeResponse and profile detail schemas."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from typing import Any
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.schemas.employee.address import EmployeeAddressResponse
from app.schemas.employee.document import EmployeeDocumentResponse
from app.schemas.employee.education import EmployeeEducationResponse
from app.schemas.employee.experience import EmployeeExperienceResponse
from app.schemas.employee.skill import EmployeeSkillResponse
from app.schemas.employee.asset import EmployeeAssetResponse
from app.schemas.employee.emergency import EmployeeEmergencyContactResponse
from app.schemas.employee.bank import EmployeeBankAccountResponse
from app.schemas.employee.onboarding import EmployeeLeavePolicyResponse, EmployeeOnboardingStepResponse
from app.schemas.employee.update import EmployeeListItem


class EmployeeResponse(BaseModel):
    """Full employee profile returned by GET /employees/{id}."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID | None
    employee_id: str
    first_name: str
    last_name: str
    profile_photo_url: str | None
    gender: str | None

    @field_validator("profile_photo_url", mode="before")
    @classmethod
    def _redact_biometric_profile_photo(cls, v: Any) -> str | None:
        if isinstance(v, str) and (
            v.startswith(("biometric/", "face_attendance/"))
            or "/biometric/" in v
        ):
            return None
        return v
    date_of_birth: date | None
    personal_email: str
    company_email: str | None
    phone: str
    alternate_phone: str | None
    blood_group: str | None
    marital_status: str | None
    # Sensitive identifiers are always transformed by the validators below.
    aadhaar_number: str | None = None
    pan_number: str | None = None
    uan_number: str | None = None
    passport_number: str | None = None
    voter_id: str | None = None
    department: str
    designation: str
    team: str | None
    reporting_manager_id: uuid.UUID | None
    branch: str | None
    work_location: str | None
    employment_type: str
    employment_status: str
    joining_date: date
    probation_end_date: date | None
    shift: str | None
    employee_capacity: int | None = 100
    cost_center_id: str | None = None
    cost_center: str | None = None
    cost_id: str | None = None
    costID: str | None = None
    costCenterId: str | None = None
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
    role: str
    leave_group: str | None = None
    status: str
    is_deleted: bool
    created_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    reporting_manager_id: uuid.UUID | None = None
    reporting_manager_name: str | None = None
    activation_token: str | None = None
    activation_url: str | None = None
    activation_token_expires_at: datetime | None = None
    email_sent: bool | None = True
    email: str | None = None
    full_name: str | None = None

    @model_validator(mode="before")
    @classmethod
    def populate_cost_id(cls, data: Any) -> Any:
        from app.schemas.employee.update import _serialize_employee_orm_to_dict
        return _serialize_employee_orm_to_dict(data, include_relations=True)

    @field_validator("pan_number", mode="after")
    @classmethod
    def mask_pan_response(cls, value: str | None) -> str | None:
        from app.utils.security import mask_pan
        return mask_pan(value)

    @field_validator("uan_number", mode="after")
    @classmethod
    def mask_uan_response(cls, value: str | None) -> str | None:
        from app.utils.security import mask_uan
        return mask_uan(value)

    @field_validator("aadhaar_number", "passport_number", "voter_id", mode="after")
    @classmethod
    def redact_government_identity_response(cls, value: str | None) -> str | None:
        from app.utils.security import redact_government_id
        return redact_government_id(value)

    # Relations
    addresses: list[EmployeeAddressResponse] = []
    documents: list[EmployeeDocumentResponse] = []
    education: list[EmployeeEducationResponse] = []
    experience: list[EmployeeExperienceResponse] = []
    skills: list[EmployeeSkillResponse] = []
    assets: list[EmployeeAssetResponse] = []
    emergency_contacts: list[EmployeeEmergencyContactResponse] = []
    bank_accounts: list[EmployeeBankAccountResponse] = []
    leave_policies: list[EmployeeLeavePolicyResponse] = []
    onboarding_steps: list[EmployeeOnboardingStepResponse] = []


class EmployeeListResponse(BaseModel):
    """Paginated list of employees."""
    items: list[EmployeeListItem]
    total: int
    page: int
    limit: int
    pages: int
    total_pages: int
    has_next: bool
    has_previous: bool
