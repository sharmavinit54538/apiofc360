"""Pydantic v2 schemas for the Recruitment Management module."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
import math
import re
from typing import Any, Dict, List, Optional
import uuid

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Enums & Status Constants
# ---------------------------------------------------------------------------

EMPLOYMENT_TYPE_VALUES = {
    "FULL_TIME",
    "PART_TIME",
    "CONTRACT",
    "INTERN",
    "INTERNSHIP",
    "TEMPORARY",
    "FREELANCE",
    "FIXED_TERM",
}
WORK_MODE_VALUES = {"On-site", "Remote", "Hybrid", "Field-based"}
JOB_STATUS_VALUES = {"DRAFT", "APPROVED", "PUBLISHED", "ON_HOLD", "CLOSED", "ARCHIVED"}
INTERVIEW_MODE_VALUES = {"ONLINE", "OFFLINE"}
ROUND_STATUS_VALUES = {"PENDING", "PASSED", "REJECTED", "HOLD"}
APPLICATION_STATUS_VALUES = {
    "APPLIED", "UNDER_REVIEW", "SCREENED", "SHORTLISTED", "INTERVIEW_SCHEDULED",
    "INTERVIEW_COMPLETED", "SELECTED", "REJECTED", "OFFER_SENT",
    "OFFER_ACCEPTED", "OFFER_REJECTED", "WITHDRAWN", "EMPLOYEE_CREATED",
}
REQUISITION_STATUS_VALUES = {
    "DRAFT", "PENDING", "IN_REVIEW", "APPROVED",
    "PARTIALLY_FILLED", "CONVERTED", "REJECTED", "CANCELLED", "CLOSED",
}
REQUISITION_PRIORITY_VALUES = {"LOW", "MEDIUM", "HIGH", "URGENT", "CRITICAL"}
OFFER_STATUS_VALUES = {"SENT", "ACCEPTED", "REJECTED", "EXPIRED"}


# ---------------------------------------------------------------------------
# Job Schemas
# ---------------------------------------------------------------------------

class JobSkillCreate(BaseModel):
    skill_name: str = Field(..., min_length=1, max_length=100)


class JobSkillResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    skill_name: str


class JobCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=150)
    category: str | None = Field(None, max_length=100)
    department: str | None = Field(None, min_length=1, max_length=100)
    department_id: uuid.UUID | None = None
    designation: str | None = Field(None, min_length=1, max_length=100)
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    requisition_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(None, max_length=120)
    employment_type: str = "FULL_TIME"
    work_mode: str = "On-site"
    currency: str = Field("INR", min_length=1, max_length=10)
    experience_level: str | None = Field(None, max_length=60)
    experience_required: str | None = Field(None, max_length=100)
    min_experience: int = Field(0, ge=0)
    max_experience: int | None = Field(None, ge=0)
    min_salary: Decimal | None = Field(None, ge=0)
    max_salary: Decimal | None = Field(None, ge=0)
    salary_visible: bool = False
    location: str | None = Field(None, min_length=1, max_length=100)
    vacancies: int = Field(1, ge=1)
    job_description: str = Field(..., min_length=1)
    responsibilities: str | None = None
    requirements: str | None = None
    benefits: str | None = None
    application_deadline: date | None = None
    interview_process_description: str | None = None
    referral_enabled: bool = False
    referral_bonus_amount: Decimal | None = Field(None, ge=0)
    referral_deadline: date | None = None
    referral_eligibility: str | None = None
    referral_instructions: str | None = None
    application_form_config: dict[str, Any] | None = None
    status: str = "DRAFT"

    # Configured Rounds List (names of rounds in order)
    rounds: list[str] = Field(default_factory=lambda: ["Screening", "Role Evaluation", "HR Round"], description="List of round names in order")
    skills: list[str] = Field([], description="List of optional required skill names")

    @model_validator(mode="before")
    @classmethod
    def coerce_list_fields_to_strings(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        # Normalize frontend camelCase aliases
        if "description" in d and "job_description" not in d:
            d["job_description"] = d["description"]
        if "jobType" in d and "employment_type" not in d:
            d["employment_type"] = d["jobType"]
        if "employmentType" in d and "employment_type" not in d:
            d["employment_type"] = d["employmentType"]
        if "workMode" in d and "work_mode" not in d:
            d["work_mode"] = d["workMode"]
        if "experienceLevel" in d and "experience_level" not in d:
            d["experience_level"] = d["experienceLevel"]
        if "salaryVisible" in d and "salary_visible" not in d:
            d["salary_visible"] = d["salaryVisible"]
        if "applicationDeadline" in d and "application_deadline" not in d:
            d["application_deadline"] = d["applicationDeadline"]
        if "referralEnabled" in d and "referral_enabled" not in d:
            d["referral_enabled"] = d["referralEnabled"]
        if "referralBonusAmount" in d and "referral_bonus_amount" not in d:
            d["referral_bonus_amount"] = d["referralBonusAmount"]
        if "referralDeadline" in d and "referral_deadline" not in d:
            d["referral_deadline"] = d["referralDeadline"]
        if "referralEligibility" in d and "referral_eligibility" not in d:
            d["referral_eligibility"] = d["referralEligibility"]
        if "referralInstructions" in d and "referral_instructions" not in d:
            d["referral_instructions"] = d["referralInstructions"]
        if "applicationFormConfig" in d and "application_form_config" not in d:
            d["application_form_config"] = d["applicationFormConfig"]
        if "departmentId" in d and "department_id" not in d:
            d["department_id"] = d["departmentId"]
        if "designationId" in d and "designation_id" not in d:
            d["designation_id"] = d["designationId"]
        if "officeLocationId" in d and "office_location_id" not in d:
            d["office_location_id"] = d["officeLocationId"]
        if "branchId" in d and "branch_id" not in d:
            d["branch_id"] = d["branchId"]
        if "hiringManagerId" in d and "hiring_manager_id" not in d:
            d["hiring_manager_id"] = d["hiringManagerId"]
        if "departmentId" in d and "department_id" not in d:
            d["department_id"] = d["departmentId"]
        if "designationId" in d and "designation_id" not in d:
            d["designation_id"] = d["designationId"]
        if "officeLocationId" in d and "office_location_id" not in d:
            d["office_location_id"] = d["officeLocationId"]
        if "branchId" in d and "branch_id" not in d:
            d["branch_id"] = d["branchId"]
        if "hiringManagerId" in d and "hiring_manager_id" not in d:
            d["hiring_manager_id"] = d["hiringManagerId"]
        if "requisitionId" in d and "requisition_id" not in d:
            d["requisition_id"] = d["requisitionId"]
        if "idempotencyKey" in d and "idempotency_key" not in d:
            d["idempotency_key"] = d["idempotencyKey"]
        if "designation" not in d and not d.get("designation_id") and "title" in d:
            d["designation"] = d["title"]
        if "openingsCount" in d and "vacancies" not in d:
            d["vacancies"] = d["openingsCount"]
        if "experienceMinYears" in d and "min_experience" not in d:
            d["min_experience"] = d["experienceMinYears"]
        if "experienceMaxYears" in d and "max_experience" not in d:
            d["max_experience"] = d["experienceMaxYears"]
        if "minSalary" in d and "min_salary" not in d:
            d["min_salary"] = d["minSalary"]
        if "maxSalary" in d and "max_salary" not in d:
            d["max_salary"] = d["maxSalary"]
        if isinstance(d.get("location"), str) and not d["location"].strip():
            d["location"] = None
        if not d.get("location") and str(d.get("work_mode") or "").strip().lower() == "remote":
            d["location"] = "Remote"

        for date_field in ("application_deadline", "referral_deadline"):
            if d.get(date_field) == "":
                d[date_field] = None

        for field_name in ("responsibilities", "requirements", "benefits"):
            val = d.get(field_name)
            if isinstance(val, list):
                d[field_name] = "\n".join(f"- {item}" if not str(item).startswith("-") else str(item) for item in val)
        return d

    @field_validator("employment_type")
    @classmethod
    def validate_employment_type(cls, v: str) -> str:
        norm = v.strip().upper().replace("-", "_").replace(" ", "_")
        alias_map = {
            "FULLTIME": "FULL_TIME",
            "PARTTIME": "PART_TIME",
            "FIXEDTERM": "FIXED_TERM",
        }
        norm = alias_map.get(norm, norm)
        if norm not in EMPLOYMENT_TYPE_VALUES:
            raise ValueError("employment_type must be: " + ", ".join(sorted(EMPLOYMENT_TYPE_VALUES)))
        return norm

    @field_validator("work_mode")
    @classmethod
    def validate_work_mode(cls, v: str) -> str:
        raw = (v or "On-site").strip().lower()
        mapping = {
            "on-site": "On-site",
            "onsite": "On-site",
            "on site": "On-site",
            "remote": "Remote",
            "hybrid": "Hybrid",
            "field-based": "Field-based",
            "field based": "Field-based",
            "field": "Field-based",
        }
        if raw not in mapping:
            raise ValueError("work_mode must be one of: On-site, Remote, Hybrid, Field-based")
        return mapping[raw]

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        norm = v.strip().upper()
        if norm == "ACTIVE":
            norm = "PUBLISHED"
        if norm not in JOB_STATUS_VALUES:
            raise ValueError("status must be: " + ", ".join(sorted(JOB_STATUS_VALUES)))
        return norm

    @model_validator(mode="after")
    def validate_ranges(self) -> JobCreate:
        if not self.department and not self.department_id:
            raise ValueError("Department or department_id is required.")
        if not self.designation and not self.designation_id:
            self.designation = self.title
        if not self.location and not self.office_location_id and not self.branch_id and self.work_mode != "Remote":
            raise ValueError("Location or an active office_location_id/branch_id is required for non-remote jobs.")
        if self.max_experience is not None and self.max_experience < self.min_experience:
            raise ValueError("Maximum experience cannot be less than minimum experience.")
        if self.min_salary is not None and self.max_salary is not None and self.max_salary < self.min_salary:
            raise ValueError("Maximum salary cannot be less than minimum salary.")
        return self


# ---------------------------------------------------------------------------
# AI Job Description Generator Schemas
# ---------------------------------------------------------------------------

_CANONICAL_JD_EMPLOYMENT_TYPES: dict[str, str] = {
    "full-time": "Full-time",
    "full time": "Full-time",
    "full_time": "Full-time",
    "fulltime": "Full-time",
    "part-time": "Part-time",
    "part time": "Part-time",
    "part_time": "Part-time",
    "parttime": "Part-time",
    "contract": "Contract",
    "contractor": "Contract",
    "internship": "Internship",
    "intern": "Internship",
    "fixed-term": "Fixed-term",
    "fixed term": "Fixed-term",
    "fixed_term": "Fixed-term",
    "fixedterm": "Fixed-term",
    "temporary": "Temporary",
    "temp": "Temporary",
    "freelance": "Freelance",
}

_CANONICAL_JD_WORK_MODES: dict[str, str] = {
    "on-site": "On-site",
    "onsite": "On-site",
    "on site": "On-site",
    "on_site": "On-site",
    "in-office": "On-site",
    "in office": "On-site",
    "office": "On-site",
    "remote": "Remote",
    "wfh": "Remote",
    "work from home": "Remote",
    "hybrid": "Hybrid",
    "field-based": "Field-based",
    "field based": "Field-based",
    "field_based": "Field-based",
    "field": "Field-based",
}

_CANONICAL_JD_TONES: dict[str, str] = {
    "professional": "Professional",
    "concise": "Concise",
    "detailed": "Detailed",
    "technical": "Technical",
    "fresher-friendly": "Fresher-friendly",
    "fresher friendly": "Fresher-friendly",
    "senior-level": "Senior-level",
    "senior level": "Senior-level",
    "startup": "Startup",
    "corporate": "Corporate",
    "formal": "Formal",
    "friendly": "Friendly",
    "casual": "Casual",
    "executive": "Executive",
    "engaging": "Engaging",
}

_CANONICAL_JD_SALARY_PERIODS: dict[str, str] = {
    "hourly": "Hourly",
    "per hour": "Hourly",
    "hour": "Hourly",
    "hr": "Hourly",
    "daily": "Daily",
    "per day": "Daily",
    "day": "Daily",
    "weekly": "Weekly",
    "per week": "Weekly",
    "week": "Weekly",
    "monthly": "Monthly",
    "per month": "Monthly",
    "month": "Monthly",
    "annual": "Annual CTC",
    "annually": "Annual CTC",
    "yearly": "Annual CTC",
    "per year": "Annual CTC",
    "per annum": "Annual CTC",
    "p.a.": "Annual CTC",
    "pa": "Annual CTC",
    "ctc": "Annual CTC",
    "annual ctc": "Annual CTC",
    "annual_ctc": "Annual CTC",
}

_CANONICAL_JD_LENGTHS: dict[str, str] = {
    "short": "Short",
    "concise": "Concise",
    "standard": "Standard",
    "medium": "Standard",
    "detailed": "Detailed",
    "long": "Detailed",
}


class JobDescriptionStructuredRequest(BaseModel):
    """Request payload for AI Job Description generation."""
    job_title: str = Field(..., min_length=1, max_length=200, description="Job title / role name")
    category: str | None = Field(None, max_length=100, description="Universal job category")
    skills: list[str] = Field(default_factory=list, description="Optional required skills list")
    location: str = Field("On-site", min_length=1, max_length=150, description="Job location")
    experience_min: float = Field(0.0, ge=0.0, description="Minimum years of experience")
    experience_max: float | None = Field(None, ge=0.0, description="Maximum years of experience")
    experience: str | None = Field(None, description="Experience level string, e.g. '3-6 years'")
    experience_level: str | None = Field(None, description="Fresher, Experienced, Junior, Mid-Level, Senior, etc.")
    employment_type: str = Field("Full-time", description="Employment type (Full-time, Part-time, Contract, etc.)")
    department: str = Field("", description="Department name")
    seniority_level: str | None = Field(None, description="Junior, Mid-Level, Senior, Lead, Executive, etc.")
    work_mode: str | None = Field("On-site", description="On-site, Remote, Hybrid, or Field-based")
    salary_min: float | None = Field(None, ge=0.0, description="Minimum salary")
    salary_max: float | None = Field(None, ge=0.0, description="Maximum salary")
    currency: str | None = Field("INR", description="Salary currency")
    salary_period: str | None = Field(None, description="Hourly, Daily, Weekly, Monthly, or Annual CTC")
    include_salary: bool = Field(True, description="Whether salary information is authorized for inclusion in formatted JD")
    industry: str | None = Field(None, description="Industry domain")
    company_name: str | None = Field(None, description="Company name")
    education: list[str] | str | None = Field(None, description="Education requirements")
    company_benefits: list[str] | str | None = Field(None, description="Benefits provided by company (never invented)")
    additional_requirements: str | None = Field(None, description="Additional instructions")
    application_instructions: str | None = Field(None, max_length=1000, description="Optional application instructions when provided")
    tone: str = Field("Professional", description="Professional, Corporate, Formal, Friendly, Startup, Technical, Executive, Engaging, Concise, Detailed, Fresher-friendly, or Senior-level")
    length: str = Field("Standard", description="Short, Concise, Standard, or Detailed")
    section: str | None = Field(None, description="Optional target section: overview, responsibilities, qualifications")
    auto_apply_normalizations: bool = Field(True, description="Automatically apply confident spelling/casing corrections and record in normalization_changes")
    fallback_to_manual: bool = Field(False, description="Opt in to returning the deterministic manual JD template if AI generation fails after retries")

    @model_validator(mode="before")
    @classmethod
    def normalize_aliases_and_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        d = dict(data)
        # Aliases for job_title
        if "title" in d and "job_title" not in d:
            d["job_title"] = d["title"]
        if "job_title" in d and isinstance(d["job_title"], str):
            d["job_title"] = d["job_title"].strip()

        if "experienceLevel" in d and "experience_level" not in d:
            d["experience_level"] = d["experienceLevel"]
        if "workMode" in d and "work_mode" not in d:
            d["work_mode"] = d["workMode"]
        if "employmentType" in d and "employment_type" not in d:
            d["employment_type"] = d["employmentType"]
        if "benefits" in d and "company_benefits" not in d:
            d["company_benefits"] = d["benefits"]
        if "applicationInstructions" in d and "application_instructions" not in d:
            d["application_instructions"] = d["applicationInstructions"]
        if "salaryVisible" in d and "include_salary" not in d:
            d["include_salary"] = d["salaryVisible"]
        elif "salary_visible" in d and "include_salary" not in d:
            d["include_salary"] = d["salary_visible"]
        for sp_alias in ("salary_frequency", "salaryPeriod", "salaryFrequency", "pay_period", "pay_frequency"):
            if sp_alias in d and "salary_period" not in d:
                d["salary_period"] = d[sp_alias]
                break

        # Aliases for skills (strictly optional)
        if "required_skills" in d and "skills" not in d:
            d["skills"] = d["required_skills"]
        if "skills" not in d or d["skills"] is None:
            d["skills"] = []
        if "skills" in d:
            raw_skills = d["skills"]
            if isinstance(raw_skills, str):
                d["skills"] = [s.strip() for s in raw_skills.split(",") if s.strip()]
            elif isinstance(raw_skills, list):
                cleaned = []
                for item in raw_skills:
                    if isinstance(item, str):
                        for sub in item.split(","):
                            s = sub.strip()
                            if s and s not in cleaned:
                                cleaned.append(s)
                    elif item:
                        s = str(item).strip()
                        if s and s not in cleaned:
                            cleaned.append(s)
                d["skills"] = cleaned

        if "location" not in d or not str(d.get("location") or "").strip():
            raw_wm = str(d.get("work_mode") or "On-site").strip()
            d["location"] = _CANONICAL_JD_WORK_MODES.get(raw_wm.lower(), raw_wm or "On-site")

        if "employment_type" in d and (d["employment_type"] is None or not str(d["employment_type"]).strip()):
            d["employment_type"] = "Full-time"
        if "tone" in d and (d["tone"] is None or not str(d["tone"]).strip()):
            d["tone"] = "Professional"
        if "length" in d and (d["length"] is None or not str(d["length"]).strip()):
            d["length"] = "Standard"
        if "currency" in d and (d["currency"] is None or not str(d["currency"]).strip()):
            d["currency"] = "INR"
        if "department" in d and d["department"] is None:
            d["department"] = ""

        # Aliases for experience
        if "min_experience" in d and "experience_min" not in d:
            d["experience_min"] = d["min_experience"]
        if "max_experience" in d and "experience_max" not in d:
            d["experience_max"] = d["max_experience"]
        if "seniority" in d and "seniority_level" not in d:
            d["seniority_level"] = d["seniority"]

        # Parse string experience if experience_min/max not explicitly provided
        if ("experience_min" not in d or d.get("experience_min") in (0, 0.0, None)) and d.get("experience"):
            exp_str = str(d["experience"]).lower()
            nums = re.findall(r"\d+(?:\.\d+)?", exp_str)
            if len(nums) >= 2:
                try:
                    d["experience_min"] = float(nums[0])
                    d["experience_max"] = float(nums[1])
                except Exception:
                    pass
            elif len(nums) == 1:
                try:
                    d["experience_min"] = float(nums[0])
                except Exception:
                    pass

        return d

    @field_validator("job_title")
    @classmethod
    def validate_title_non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Job title is required and cannot be blank.")
        return v.strip()

    @field_validator("skills")
    @classmethod
    def normalize_skills_optional(cls, v: list[str]) -> list[str]:
        return [s.strip() for s in v if s and s.strip()]

    @field_validator("employment_type")
    @classmethod
    def validate_employment_type(cls, v: str) -> str:
        clean = (v or "").strip()
        canonical = _CANONICAL_JD_EMPLOYMENT_TYPES.get(clean.lower())
        if not canonical:
            raise ValueError(
                "employment_type must be one of: Full-time, Part-time, Contract, Internship, Fixed-term, Temporary, Freelance."
            )
        return canonical

    @field_validator("work_mode")
    @classmethod
    def validate_work_mode(cls, v: str | None) -> str:
        if v is None or not str(v).strip():
            return "On-site"
        clean = str(v).strip()
        canonical = _CANONICAL_JD_WORK_MODES.get(clean.lower())
        if not canonical:
            raise ValueError("work_mode must be one of: On-site, Remote, Hybrid, Field-based.")
        return canonical

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str | None) -> str:
        if v is None or not str(v).strip():
            return "INR"
        clean = str(v).strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", clean):
            raise ValueError("currency must be a valid 3-letter ISO currency code (e.g., INR, USD, EUR).")
        return clean

    @field_validator("salary_period")
    @classmethod
    def validate_salary_period(cls, v: str | None) -> str | None:
        if v is None or not str(v).strip():
            return None
        clean = re.sub(r"\s+", " ", str(v).strip().lower())
        canonical = _CANONICAL_JD_SALARY_PERIODS.get(clean)
        if not canonical:
            raise ValueError(
                "salary_period must be one of: Hourly, Daily, Weekly, Monthly, Annual CTC."
            )
        return canonical

    @field_validator("tone")
    @classmethod
    def validate_tone(cls, v: str) -> str:
        clean = (v or "").strip()
        canonical = _CANONICAL_JD_TONES.get(clean.lower())
        if not canonical:
            raise ValueError(
                "tone must be one of: Professional, Corporate, Formal, Friendly, Startup, Technical, Executive, Engaging, Concise, Detailed, Fresher-friendly, Senior-level, Casual."
            )
        return canonical

    @field_validator("length")
    @classmethod
    def validate_length(cls, v: str) -> str:
        clean = (v or "").strip()
        canonical = _CANONICAL_JD_LENGTHS.get(clean.lower())
        if not canonical:
            raise ValueError("length must be one of: Short, Concise, Standard, Detailed.")
        return canonical

    @field_validator("experience_min", "experience_max")
    @classmethod
    def validate_experience_finite(cls, v: float | None) -> float | None:
        if v is not None and (math.isnan(v) or math.isinf(v)):
            raise ValueError("Experience years must be a finite number.")
        if v is not None and v > 60.0:
            raise ValueError("Experience years cannot exceed 60.")
        return v

    @field_validator("experience_max")
    @classmethod
    def validate_experience_range(cls, v: float | None, info) -> float | None:
        if v is not None:
            min_val = info.data.get("experience_min", 0.0)
            if v < min_val:
                raise ValueError(f"experience_max ({v}) cannot be less than experience_min ({min_val}).")
        return v

    @field_validator("salary_min", "salary_max")
    @classmethod
    def validate_salary_finite(cls, v: float | None) -> float | None:
        if v is not None and (math.isnan(v) or math.isinf(v)):
            raise ValueError("Salary value must be a finite number.")
        return v

    @model_validator(mode="after")
    def validate_salary_range(self) -> "JobDescriptionStructuredRequest":
        if self.salary_min is not None and self.salary_max is not None and self.salary_max < self.salary_min:
            raise ValueError("salary_max cannot be less than salary_min.")
        return self


class JobDescriptionExperienceSchema(BaseModel):
    min_years: float = 0.0
    max_years: float | None = None
    text: str = ""


class JobDescriptionStructuredResponse(BaseModel):
    """Structured, recruiter-editable Job Description response."""
    model_config = ConfigDict(extra="ignore")

    job_title: str = ""
    title: str
    category: str | None = None
    job_overview: str = ""
    job_summary: str = ""
    summary: str
    about_role: str = ""
    key_responsibilities: list[str] = Field(default_factory=list)
    responsibilities: list[str] = Field(default_factory=list)
    required_skills: list[str] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    recommended_skills: list[str] = Field(default_factory=list)
    tools_and_technologies: list[str] = Field(default_factory=list)
    experience: JobDescriptionExperienceSchema = Field(default_factory=JobDescriptionExperienceSchema)
    experience_requirements: dict[str, Any] = Field(default_factory=dict)
    education: list[str] = Field(default_factory=list)
    qualifications: list[str] = Field(default_factory=list)
    required_qualifications: list[str] = Field(default_factory=list)
    nice_to_have: list[str] = Field(default_factory=list)
    performance_expectations: list[str] = Field(default_factory=list)
    employment_details: dict[str, Any] = Field(default_factory=dict)
    compensation: dict[str, Any] | None = None
    benefits: list[str] = Field(default_factory=list)
    career_growth: list[str] = Field(default_factory=list)
    company_overview: str | None = None
    additional_information: list[str] = Field(default_factory=list)
    application_instructions: str | None = None
    formatted_jd: str = ""
    location: str
    work_mode: str
    employment_type: str
    department: str
    seniority_level: str | None = None
    ats_keywords: list[str] = Field(default_factory=list)
    suggested_salary_range: dict[str, Any] | None = None
    hiring_process_steps: list[str] = Field(default_factory=list)
    normalization_changes: list[dict[str, Any]] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)
    suggested_corrections: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class JobDescriptionModifyStructuredRequest(BaseModel):
    """Request to modify/rewrite an existing generated JD."""
    current_jd: dict[str, Any] | str = Field(..., description="Current structured JD dictionary or markdown text")
    action: str = Field("improve", description="improve, expand, shorten, professional, concise, detailed, fresher-friendly, senior-level, startup, technical, custom")
    custom_instruction: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_modify_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "current_description" in d and "current_jd" not in d:
            d["current_jd"] = d["current_description"]
        if "instruction" in d and "custom_instruction" not in d:
            d["custom_instruction"] = d["instruction"]
            if not d.get("action"):
                d["action"] = "custom"
        return d


class JobUpdate(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=150)
    category: str | None = Field(None, max_length=100)
    department: str | None = Field(None, max_length=100)
    department_id: uuid.UUID | None = None
    designation: str | None = Field(None, max_length=100)
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    requisition_id: uuid.UUID | None = None
    employment_type: str | None = None
    work_mode: str | None = None
    currency: str | None = Field(None, max_length=10)
    experience_level: str | None = Field(None, max_length=60)
    experience_required: str | None = None
    min_experience: int | None = Field(None, ge=0)
    max_experience: int | None = Field(None, ge=0)
    min_salary: Decimal | None = Field(None, ge=0)
    max_salary: Decimal | None = Field(None, ge=0)
    salary_visible: bool | None = None
    location: str | None = Field(None, min_length=1, max_length=100)
    vacancies: int | None = Field(None, ge=1)
    job_description: str | None = None
    responsibilities: str | None = None
    requirements: str | None = None
    benefits: str | None = None
    application_deadline: date | None = None
    interview_process_description: str | None = None
    referral_enabled: bool | None = None
    referral_bonus_amount: Decimal | None = Field(None, ge=0)
    referral_deadline: date | None = None
    referral_eligibility: str | None = None
    referral_instructions: str | None = None
    application_form_config: dict[str, Any] | None = None
    status: str | None = None
    skills: list[str] | None = None

    @model_validator(mode="before")
    @classmethod
    def coerce_update_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "description" in d and "job_description" not in d:
            d["job_description"] = d["description"]
        if "employmentType" in d and "employment_type" not in d:
            d["employment_type"] = d["employmentType"]
        if "workMode" in d and "work_mode" not in d:
            d["work_mode"] = d["workMode"]
        if "experienceLevel" in d and "experience_level" not in d:
            d["experience_level"] = d["experienceLevel"]
        if "salaryVisible" in d and "salary_visible" not in d:
            d["salary_visible"] = d["salaryVisible"]
        if "applicationDeadline" in d and "application_deadline" not in d:
            d["application_deadline"] = d["applicationDeadline"]
        if "referralEnabled" in d and "referral_enabled" not in d:
            d["referral_enabled"] = d["referralEnabled"]
        if "referralBonusAmount" in d and "referral_bonus_amount" not in d:
            d["referral_bonus_amount"] = d["referralBonusAmount"]
        if "referralDeadline" in d and "referral_deadline" not in d:
            d["referral_deadline"] = d["referralDeadline"]
        if "referralEligibility" in d and "referral_eligibility" not in d:
            d["referral_eligibility"] = d["referralEligibility"]
        if "referralInstructions" in d and "referral_instructions" not in d:
            d["referral_instructions"] = d["referralInstructions"]
        if "applicationFormConfig" in d and "application_form_config" not in d:
            d["application_form_config"] = d["applicationFormConfig"]
        if "departmentId" in d and "department_id" not in d:
            d["department_id"] = d["departmentId"]
        if "designationId" in d and "designation_id" not in d:
            d["designation_id"] = d["designationId"]
        if "officeLocationId" in d and "office_location_id" not in d:
            d["office_location_id"] = d["officeLocationId"]
        if "branchId" in d and "branch_id" not in d:
            d["branch_id"] = d["branchId"]
        if "hiringManagerId" in d and "hiring_manager_id" not in d:
            d["hiring_manager_id"] = d["hiringManagerId"]
        for field_name in ("responsibilities", "requirements", "benefits"):
            val = d.get(field_name)
            if isinstance(val, list):
                d[field_name] = "\n".join(f"- {item}" if not str(item).startswith("-") else str(item) for item in val)
        return d

    @field_validator("employment_type")
    @classmethod
    def validate_employment_type_opt(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().upper().replace("-", "_").replace(" ", "_")
        norm = {"FULLTIME": "FULL_TIME", "PARTTIME": "PART_TIME", "FIXEDTERM": "FIXED_TERM"}.get(norm, norm)
        if norm not in EMPLOYMENT_TYPE_VALUES:
            raise ValueError("employment_type must be: " + ", ".join(sorted(EMPLOYMENT_TYPE_VALUES)))
        return norm

    @field_validator("work_mode")
    @classmethod
    def validate_work_mode_opt(cls, v: str | None) -> str | None:
        if v is None:
            return None
        raw = v.strip().lower()
        mapping = {
            "on-site": "On-site",
            "onsite": "On-site",
            "on site": "On-site",
            "remote": "Remote",
            "hybrid": "Hybrid",
            "field-based": "Field-based",
            "field based": "Field-based",
            "field": "Field-based",
        }
        if raw not in mapping:
            raise ValueError("work_mode must be one of: On-site, Remote, Hybrid, Field-based")
        return mapping[raw]

    @field_validator("status")
    @classmethod
    def validate_status_opt(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().upper()
        if norm == "ACTIVE":
            norm = "PUBLISHED"
        if norm not in JOB_STATUS_VALUES:
            raise ValueError("status must be: " + ", ".join(sorted(JOB_STATUS_VALUES)))
        return norm


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID | None = None
    requisition_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    hiring_manager_name: str | None = None
    company_name: str | None = None
    title: str
    slug: str
    category: str | None = None
    department: str
    designation: str
    employment_type: str
    work_mode: str = "On-site"
    currency: str = "INR"
    experience_level: str | None = None
    experience_required: str | None
    min_experience: int
    max_experience: int | None
    min_salary: Decimal | None
    max_salary: Decimal | None
    salary_visible: bool = False
    location: str
    vacancies: int
    job_description: str
    responsibilities: str | None
    requirements: str | None
    benefits: str | None
    application_deadline: date | None = None
    interview_process_description: str | None = None
    referral_enabled: bool = False
    referral_bonus_amount: Decimal | None = None
    referral_deadline: date | None = None
    referral_eligibility: str | None = None
    referral_instructions: str | None = None
    application_form_config: dict[str, Any] | None = None
    unique_key: str | None = None
    public_url: str | None = None
    status: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    skills: list[JobSkillResponse] = []


class JobListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    requisition_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    title: str
    slug: str
    category: str | None = None
    department: str
    location: str
    work_mode: str = "On-site"
    employment_type: str
    currency: str = "INR"
    min_salary: Decimal | None = None
    max_salary: Decimal | None = None
    salary_visible: bool = False
    referral_enabled: bool = False
    referral_bonus_amount: Decimal | None = None
    vacancies: int
    application_deadline: date | None = None
    status: str
    created_at: datetime


class JobListResponse(BaseModel):
    items: list[JobListItem]
    total: int
    page: int
    limit: int
    pages: int


# ---------------------------------------------------------------------------
# Career Portal & Applications
# ---------------------------------------------------------------------------

class CareerPortalJobDetail(BaseModel):
    """Sanitized public job schema — exposes zero internal tenant/user IDs."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    slug: str
    category: str | None = None
    department: str
    designation: str
    employment_type: str
    work_mode: str = "On-site"
    currency: str = "INR"
    experience_level: str | None = None
    experience_required: str | None
    min_experience: int
    max_experience: int | None
    salary_visible: bool = False
    min_salary: Decimal | None = None
    max_salary: Decimal | None = None
    location: str
    vacancies: int = 1
    job_description: str
    responsibilities: str | None
    requirements: str | None
    benefits: str | None
    application_deadline: date | None
    referral_enabled: bool = False
    application_form_config: dict[str, Any] | None = None
    company_name: str = "OFC360"
    company_logo_url: str | None = None
    unique_key: str | None = None
    skills: list[JobSkillResponse] = []


class ApplicationCreate(BaseModel):
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field("", max_length=100)
    full_name: str | None = Field(None, max_length=200)
    email: EmailStr
    phone: str = Field(..., min_length=7, max_length=25)
    country: str = Field("", max_length=100)
    state: str = Field("", max_length=100)
    city: str = Field("", max_length=100)
    current_location: str | None = Field(None, max_length=200)
    skills: list[str] = Field(default_factory=list)
    referral_code: str | None = Field(None, max_length=64)
    current_company: str | None = Field(None, max_length=150)
    current_designation: str | None = Field(None, max_length=150)
    current_ctc: Decimal | None = Field(None, ge=0)
    expected_ctc: Decimal | None = Field(None, ge=0)
    notice_period: str | None = Field(None, max_length=50)
    highest_qualification: str | None = Field(None, max_length=150)
    experience_years: Decimal = Field(Decimal("0.0"), ge=Decimal("0.0"))
    is_fresher: bool | None = Field(None)
    linkedin_url: str | None = Field(None, max_length=255)
    portfolio_url: str | None = Field(None, max_length=255)
    cover_letter: str | None = None
    declaration_checked: bool = Field(..., description="Must check declaration/privacy consent checkbox")

    @model_validator(mode="before")
    @classmethod
    def normalize_applicant_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        full_name = str(d.get("full_name") or "").strip()
        if full_name and not str(d.get("first_name") or "").strip():
            parts = full_name.split(None, 1)
            d["first_name"] = parts[0]
            d["last_name"] = parts[1] if len(parts) > 1 else ""
        loc = str(d.get("current_location") or "").strip()
        if loc and not str(d.get("city") or "").strip():
            d["city"] = loc.split(",")[0].strip()
        if not str(d.get("current_location") or "").strip() and d.get("city"):
            d["current_location"] = ", ".join(
                p for p in [str(d.get("city") or "").strip(), str(d.get("state") or "").strip(), str(d.get("country") or "").strip()] if p
            )
        raw_skills = d.get("skills")
        if isinstance(raw_skills, str):
            d["skills"] = [s.strip() for s in raw_skills.split(",") if s.strip()]
        if "privacy_consent" in d and "declaration_checked" not in d:
            d["declaration_checked"] = d["privacy_consent"]
        return d

    @field_validator("declaration_checked")
    @classmethod
    def must_accept_declaration(cls, v: bool) -> bool:
        if not v:
            raise ValueError("Privacy consent and declaration checkbox must be checked to apply.")
        return v


class ApplicationDocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_type: str
    file_name: str
    file_size: int
    uploaded_at: datetime


class ApplicationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    first_name: str
    last_name: str
    email: str
    phone: str
    country: str | None = ""
    state: str | None = ""
    city: str | None = ""
    current_location: str | None = None
    skills: list[str] | None = None
    referral_code: str | None = None
    source: str | None = None
    current_company: str | None
    current_designation: str | None
    current_ctc: Decimal | None
    expected_ctc: Decimal | None
    notice_period: str | None
    highest_qualification: str | None
    experience_years: Decimal
    linkedin_url: str | None
    portfolio_url: str | None
    cover_letter: str | None
    status: str
    created_at: datetime

    documents: list[ApplicationDocumentResponse] = []
    job: JobListItem


class ApplicationListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    first_name: str
    last_name: str
    email: str
    phone: str
    status: str
    created_at: datetime
    job_title: str = Field(..., validation_alias="job_title")


class ApplicationListResponse(BaseModel):
    items: list[dict]
    total: int
    page: int
    limit: int
    pages: int


class ApplicationUpdate(BaseModel):
    status: str

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        v = v.upper()
        if v not in APPLICATION_STATUS_VALUES:
            raise ValueError("Invalid status: " + ", ".join(APPLICATION_STATUS_VALUES))
        return v


# ---------------------------------------------------------------------------
# Interviews & Scheduling
# ---------------------------------------------------------------------------

class InterviewRoundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    round_name: str
    round_order: int
    feedback: str | None
    score: str | None
    status: str
    interviewer_name: str | None
    conducted_at: datetime | None


class InterviewScheduleCreate(BaseModel):
    interview_date: date
    interview_time: time
    mode: str = "ONLINE"
    meeting_url: str | None = Field(None, max_length=500)
    office_address: str | None = Field(None, max_length=500)
    invitation_token: str | None = Field(None, description="Secure invitation token for candidate scheduling")

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        v = v.upper()
        if v not in INTERVIEW_MODE_VALUES:
            raise ValueError("mode must be ONLINE or OFFLINE")
        return v

    @model_validator(mode="after")
    def validate_venue_details(self) -> InterviewScheduleCreate:
        if self.mode == "ONLINE" and not self.meeting_url:
            raise ValueError("meeting_url is required when mode is ONLINE")
        if self.mode == "OFFLINE" and not self.office_address:
            raise ValueError("office_address is required when mode is OFFLINE")
        return self


class InterviewScheduleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    interview_id: uuid.UUID
    round_id: uuid.UUID
    interview_date: date
    interview_time: str = Field(..., description="HH:MM:SS format")
    mode: str
    meeting_url: str | None
    office_address: str | None
    created_at: datetime


class InterviewJoinResponse(BaseModel):
    """Response for validated interview invitation."""
    interview_id: uuid.UUID
    round_id: uuid.UUID
    round_name: str
    round_order: int
    job_title: str
    company_name: str
    candidate_name: str
    scheduled_date: date
    scheduled_time: str
    mode: str
    meeting_url: str | None
    expires_at: datetime
    requires_device_check: bool
    requires_consent: bool
    grace_period_ends_at: datetime | None = None


class InterviewResponse(BaseModel):
    booking_url: str | None = None
    email_sent: bool = False
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    application_id: uuid.UUID
    candidate_id: uuid.UUID | None = None
    candidate_name: str | None = None
    job_id: uuid.UUID | None = None
    job_title: str | None = None
    interviewer_name: str | None = None
    scheduled_date: date | None = None
    scheduled_time: str | None = None
    scheduled_at: str | None = None
    status: str
    current_round_index: int
    created_at: datetime
    updated_at: datetime

    rounds: list[InterviewRoundResponse] = []


class CompleteRoundRequest(BaseModel):
    feedback: str = Field(..., min_length=1)
    score: str = Field(..., min_length=1, max_length=20)
    interviewer_name: str = Field(..., min_length=1, max_length=100)


# ---------------------------------------------------------------------------
# Offers & Conversions
# ---------------------------------------------------------------------------

class OfferCreate(BaseModel):
    ctc: Decimal = Field(..., ge=0)
    joining_date: date
    offer_expiry_date: date

    @model_validator(mode="after")
    def validate_expiry(self) -> OfferCreate:
        if self.offer_expiry_date < date.today():
            raise ValueError("offer_expiry_date cannot be in the past.")
        if self.joining_date < self.offer_expiry_date:
            raise ValueError("joining_date must be after offer_expiry_date.")
        return self


class OfferDocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    file_name: str
    created_at: datetime


class OfferResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    application_id: uuid.UUID
    candidate_id: uuid.UUID | None = None
    candidate_name: str | None = None
    job_id: uuid.UUID | None = None
    job_title: str | None = None
    ctc: Decimal
    joining_date: date
    offer_expiry_date: date
    status: str
    created_by: uuid.UUID | None
    created_at: datetime

    documents: list[OfferDocumentResponse] = []


# ---------------------------------------------------------------------------
# Dashboard Stats & Analytics
# ---------------------------------------------------------------------------

class RecruitmentDashboardStats(BaseModel):
    total_jobs: int
    published_jobs: int
    draft_jobs: int
    closed_jobs: int
    total_applications: int
    applications_today: int
    shortlisted_count: int
    rejected_count: int
    interviews_scheduled_count: int
    offers_sent_count: int
    offers_accepted_count: int
    employees_hired_count: int


class JobAnalyticsMetrics(BaseModel):
    """Job requisition and posting volume analytics."""
    model_config = ConfigDict(from_attributes=True)

    total_jobs: int = 0
    active_jobs: int = 0          # PUBLISHED or ACTIVE
    draft_jobs: int = 0           # DRAFT
    closed_jobs: int = 0          # CLOSED
    total_requisitions: int = 0
    active_requisitions: int = 0  # APPROVED
    pending_requisitions: int = 0 # PENDING
    closed_requisitions: int = 0  # REJECTED or CLOSED
    total_vacancies: int = 0


class ApplicantAnalyticsMetrics(BaseModel):
    """Candidate and application volume metrics."""
    model_config = ConfigDict(from_attributes=True)

    total_candidates: int = 0
    total_applications: int = 0
    talent_pool_candidates: int = 0
    applications_today: int = 0
    applications_this_month: int = 0


class PipelineBreakdown(BaseModel):
    """Recruitment stage pipeline breakdown."""
    model_config = ConfigDict(from_attributes=True)

    applied: int = 0
    screened: int = 0
    shortlisted: int = 0
    interview_scheduled: int = 0
    interview_completed: int = 0
    selected: int = 0
    interviewed: int = 0
    offers_issued: int = 0
    offers_accepted: int = 0
    offered: int = 0
    hired: int = 0
    rejected: int = 0
    withdrawn: int = 0


class FunnelStage(BaseModel):
    """Stage in the hiring funnel with stage count and conversion percentage."""
    model_config = ConfigDict(from_attributes=True)

    stage: str
    count: int = 0
    conversion_rate: float = 0.0


class ConversionRates(BaseModel):
    """Hiring velocity and stage-by-stage conversion metrics."""
    model_config = ConfigDict(from_attributes=True)

    application_to_shortlist_rate: float = 0.0  # (shortlisted / applied) * 100
    shortlist_to_interview_rate: float = 0.0    # (interviewed / shortlisted) * 100
    interview_to_offer_rate: float = 0.0        # (offered / interviewed) * 100
    offer_acceptance_rate: float = 0.0          # (hired / offered) * 100
    overall_hire_rate: float = 0.0              # (hired / applied) * 100
    avg_time_to_hire_days: float | None = None  # Avg days from applied to hired
    avg_time_to_fill_days: float | None = None  # Avg days to fill requisition


class DepartmentRecruitmentMetric(BaseModel):
    """Department-level job and application distribution."""
    model_config = ConfigDict(from_attributes=True)

    department: str
    total_jobs: int = 0
    active_jobs: int = 0
    total_applications: int = 0
    hired_count: int = 0


class SourceRecruitmentMetric(BaseModel):
    """Source-level applicant acquisition breakdown."""
    model_config = ConfigDict(from_attributes=True)

    source: str
    candidate_count: int = 0
    percentage: float = 0.0


class RecruitmentAnalyticsResponse(BaseModel):
    """Complete structured recruitment analytics payload."""
    model_config = ConfigDict(from_attributes=True)

    jobs: JobAnalyticsMetrics
    applicants: ApplicantAnalyticsMetrics
    pipeline: PipelineBreakdown
    conversion_rates: ConversionRates
    funnel: list[FunnelStage] = []
    department_breakdown: list[DepartmentRecruitmentMetric] = []
    source_breakdown: list[SourceRecruitmentMetric] = []



# ---------------------------------------------------------------------------
# Extended Recruitment Module Schemas
# ---------------------------------------------------------------------------

class CandidateCreate(BaseModel):
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr
    phone: str | None = Field(None, max_length=20)
    location: str | None = Field(None, max_length=100)
    summary: str | None = None
    skills: list[str] | None = None
    tags: list[str] | None = None
    years_experience: Decimal = Field(0.0, ge=0.0)
    current_company: str | None = Field(None, max_length=150)
    current_role: str | None = Field(None, max_length=150)
    expected_salary: Decimal | None = Field(None, ge=0.0)
    notice_days: int = Field(0, ge=0)
    source: str = "DIRECT"
    is_talent_pool: bool = False
    vendor_id: uuid.UUID | None = None
    company_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None


class CandidateUpdate(BaseModel):
    first_name: str | None = Field(None, min_length=1, max_length=100)
    last_name: str | None = Field(None, min_length=1, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(None, min_length=10, max_length=20)
    location: str | None = Field(None, min_length=1, max_length=100)
    summary: str | None = None
    skills: list[str] | None = None
    tags: list[str] | None = None
    years_experience: Decimal | None = Field(None, ge=0.0)
    current_company: str | None = Field(None, max_length=150)
    current_role: str | None = Field(None, max_length=150)
    expected_salary: Decimal | None = Field(None, ge=0.0)
    notice_days: int | None = Field(None, ge=0)
    source: str | None = None
    is_talent_pool: bool | None = None
    vendor_id: uuid.UUID | None = None


class CandidateApplicationJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID | None = None
    title: str
    department: str | None = None
    location: str | None = None

class CandidateApplicationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    job_id: uuid.UUID
    status: str
    created_at: datetime
    updated_at: datetime
    job: CandidateApplicationJobResponse | None = None

class CandidateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID | None
    first_name: str
    last_name: str
    email: str
    phone: str | None = ""
    location: str | None = ""
    summary: str | None
    skills: list[str] | None
    tags: list[str] | None
    years_experience: Decimal
    current_company: str | None
    current_role: str | None
    expected_salary: Decimal | None
    notice_days: int
    resume_path: str | None
    resume_name: str | None
    source: str
    is_talent_pool: bool
    vendor_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    ats_score: int | None = None
    job_match: int | None = None
    application_id: uuid.UUID | None = None
    applications: list[CandidateApplicationResponse] = []


class JobRequisitionCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=150)
    department: str | None = Field(None, min_length=1, max_length=100)
    department_id: uuid.UUID | None = None
    designation: str | None = Field(None, max_length=100)
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(None, max_length=120)
    vacancies: int = Field(1, ge=1)
    planned_quarter: str | None = Field(None, max_length=20)
    priority: str = Field("MEDIUM", max_length=20)
    experience_level: str | None = Field(None, max_length=60)
    skills: list[str] = Field(default_factory=list)
    min_experience: int = Field(0, ge=0)
    max_experience: int | None = Field(None, ge=0)
    min_salary: Decimal | None = Field(None, ge=0.0)
    max_salary: Decimal | None = Field(None, ge=0.0)
    hiring_budget: Decimal | None = Field(None, ge=0.0)
    currency: str = Field("INR", min_length=1, max_length=10)
    location: str | None = Field(None, max_length=100)
    work_mode: str | None = Field(None, max_length=30)
    employment_type: str = Field("FULL_TIME", max_length=30)
    description: str = Field("", max_length=5000)
    justification: str | None = Field(None, max_length=2000)
    status: str = Field("PENDING", max_length=20)

    @model_validator(mode="before")
    @classmethod
    def coerce_req_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        alias_pairs = (
            ("headcount", "vacancies"),
            ("openingsCount", "vacancies"),
            ("reason", "justification"),
            ("budget_min", "min_salary"),
            ("budget_max", "max_salary"),
            ("budgetMin", "min_salary"),
            ("budgetMax", "max_salary"),
            ("hiringBudget", "hiring_budget"),
            ("plannedQuarter", "planned_quarter"),
            ("experienceLevel", "experience_level"),
            ("employmentType", "employment_type"),
            ("workMode", "work_mode"),
            ("departmentId", "department_id"),
            ("designationId", "designation_id"),
            ("officeLocationId", "office_location_id"),
            ("branchId", "branch_id"),
            ("hiringManagerId", "hiring_manager_id"),
            ("idempotencyKey", "idempotency_key"),
        )
        for src, dst in alias_pairs:
            if src in d and dst not in d:
                d[dst] = d[src]
        if isinstance(d.get("skills"), str):
            d["skills"] = [s.strip() for s in d["skills"].split(",") if s.strip()]
        if not d.get("description") and d.get("justification"):
            d["description"] = str(d["justification"]).strip()
        if not d.get("justification") and d.get("description"):
            d["justification"] = str(d["description"]).strip()
        if isinstance(d.get("location"), str) and not d["location"].strip():
            d["location"] = None
        return d

    @field_validator("employment_type")
    @classmethod
    def validate_employment_type(cls, v: str) -> str:
        norm = v.strip().upper().replace("-", "_").replace(" ", "_")
        alias_map = {"FULLTIME": "FULL_TIME", "PARTTIME": "PART_TIME", "FIXEDTERM": "FIXED_TERM", "INTERN": "INTERNSHIP"}
        norm = alias_map.get(norm, norm)
        if norm not in EMPLOYMENT_TYPE_VALUES:
            raise ValueError("employment_type must be: " + ", ".join(sorted(EMPLOYMENT_TYPE_VALUES)))
        return norm

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, v: str) -> str:
        norm = (v or "MEDIUM").strip().upper()
        if norm not in REQUISITION_PRIORITY_VALUES:
            raise ValueError("priority must be: " + ", ".join(sorted(REQUISITION_PRIORITY_VALUES)))
        return norm

    @field_validator("status")
    @classmethod
    def validate_req_initial_status(cls, v: str) -> str:
        norm = (v or "PENDING").strip().upper().replace(" ", "_")
        if norm in {"SUBMITTED", "PENDING_APPROVAL"}:
            norm = "PENDING"
        if norm not in {"DRAFT", "PENDING"}:
            raise ValueError("Initial requisition status must be DRAFT or PENDING.")
        return norm

    @model_validator(mode="after")
    def validate_req_ranges(self) -> JobRequisitionCreate:
        if not self.department and not self.department_id:
            raise ValueError("Department or department_id is required.")
        if not self.description.strip():
            raise ValueError("Description or business justification is required.")
        if self.max_experience is not None and self.max_experience < self.min_experience:
            raise ValueError("max_experience cannot be less than min_experience.")
        if self.min_salary is not None and self.max_salary is not None and self.max_salary < self.min_salary:
            raise ValueError("max_salary cannot be less than min_salary.")
        return self


class JobRequisitionUpdate(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=150)
    department: str | None = Field(None, max_length=100)
    department_id: uuid.UUID | None = None
    designation: str | None = Field(None, max_length=100)
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    vacancies: int | None = Field(None, ge=1)
    planned_quarter: str | None = Field(None, max_length=20)
    priority: str | None = Field(None, max_length=20)
    experience_level: str | None = Field(None, max_length=60)
    skills: list[str] | None = None
    min_experience: int | None = Field(None, ge=0)
    max_experience: int | None = Field(None, ge=0)
    min_salary: Decimal | None = Field(None, ge=0.0)
    max_salary: Decimal | None = Field(None, ge=0.0)
    hiring_budget: Decimal | None = Field(None, ge=0.0)
    currency: str | None = Field(None, max_length=10)
    location: str | None = Field(None, max_length=100)
    work_mode: str | None = Field(None, max_length=30)
    employment_type: str | None = None
    description: str | None = None
    justification: str | None = None
    status: str | None = None


class JobRequisitionApprovalHistoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: uuid.UUID
    requisition_id: uuid.UUID
    action: str
    actor_id: uuid.UUID
    actor_role: str | None
    comment: str | None
    previous_status: str | None
    new_status: str
    metadata: dict | None = Field(None, validation_alias=AliasChoices("meta_data", "metadata", "approval_metadata"), serialization_alias="metadata")
    created_at: datetime
    actor_name: str | None = None


class JobRequisitionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID | None
    department_id: uuid.UUID | None = None
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    hiring_manager_name: str | None = None
    converted_job_id: uuid.UUID | None = None
    idempotency_key: str | None = None
    title: str
    department: str
    designation: str | None
    vacancies: int
    filled_vacancies: int = 0
    remaining_vacancies: int = 0
    planned_quarter: str | None = None
    priority: str = "MEDIUM"
    experience_level: str | None = None
    skills: list[str] | None = None
    min_experience: int
    max_experience: int | None
    min_salary: Decimal | None
    max_salary: Decimal | None
    hiring_budget: Decimal | None
    currency: str
    location: str | None
    work_mode: str | None
    employment_type: str
    description: str
    justification: str | None
    status: str
    requested_by: uuid.UUID
    requester_name: str | None = None
    approved_by: uuid.UUID | None
    cancelled_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    approved_at: datetime | None
    cancelled_at: datetime | None
    jobs: list[JobListItem] = []
    approval_history: list[JobRequisitionApprovalHistoryResponse] = []


class RecruitmentVendorCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    contact_name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr
    phone: str = Field(..., min_length=1, max_length=20)
    commission_rate: Decimal = Field(Decimal("0.00"), ge=0.0, le=100.0)
    status: str = "ACTIVE"


class RecruitmentVendorUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    contact_name: str | None = Field(None, min_length=1, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(None, min_length=1, max_length=20)
    commission_rate: Decimal | None = Field(None, ge=0.0, le=100.0)
    status: str | None = None


class RecruitmentVendorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    contact_name: str
    email: str
    phone: str
    commission_rate: Decimal
    status: str
    created_at: datetime
    updated_at: datetime


class ScorecardTemplateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    department: str = Field(..., min_length=1, max_length=100)
    criteria: list[dict] = Field(..., min_length=1, description="List of criteria parameters")


class ScorecardTemplateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    department: str
    criteria: list[dict] | None
    created_at: datetime
    updated_at: datetime


class ScorecardSubmissionCreate(BaseModel):
    interview_round_id: uuid.UUID
    scores: dict[str, int] = Field(..., description="Mapping of criteria ID to score (1-5)")
    overall_recommendation: str = Field(..., description="STRONG_HIRE, HIRE, MAYBE, or REJECT")
    feedback_notes: str | None = None


class ScorecardSubmissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    interview_round_id: uuid.UUID
    submitted_by: uuid.UUID
    scores: dict
    overall_recommendation: str
    feedback_notes: str | None
    created_at: datetime


class CandidateCrmNoteCreate(BaseModel):
    candidate_id: uuid.UUID
    channel: str = "note"  # email | call | sms | linkedin | note
    subject: str | None = None
    note_text: str = Field(..., min_length=1)
    follow_up_date: date | None = None


class CandidateCrmNoteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    candidate_id: uuid.UUID
    author_id: uuid.UUID
    channel: str
    subject: str | None
    note_text: str
    follow_up_date: date | None
    created_at: datetime


class CandidateReferralCreate(BaseModel):
    candidate_id: uuid.UUID | None = None
    employee_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    reward_amount: Decimal | None = Field(None, ge=0.0)
    candidate_name: str | None = Field(None, max_length=200)
    candidate_email: EmailStr | None = None
    candidate_phone: str | None = Field(None, max_length=30)
    notes: str | None = None


class CandidateReferralResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID | None = None
    candidate_id: uuid.UUID
    employee_id: uuid.UUID
    job_id: uuid.UUID | None
    application_id: uuid.UUID | None = None
    referral_code: str | None = None
    candidate_name: str | None = None
    candidate_email: str | None = None
    candidate_phone: str | None = None
    job_title: str | None = None
    employee_name: str | None = None
    employee_department: str | None = None
    notes: str | None = None
    status: str
    reward_amount: Decimal
    reward_status: str
    bonus_eligible: bool = True
    created_at: datetime


class EmployeeReferralSubmitRequest(BaseModel):
    job_id: uuid.UUID
    candidate_name: str = Field(..., min_length=2, max_length=200)
    candidate_email: EmailStr
    candidate_phone: str = Field(..., min_length=7, max_length=30)
    notes: str | None = Field(None, max_length=2000)


class EmployeeReferralLinkResponse(BaseModel):
    job_id: uuid.UUID
    job_title: str
    referral_code: str
    referral_url: str
    referral_bonus_amount: Decimal | None = None
    referral_deadline: date | None = None
    referral_eligibility: str | None = None
    referral_instructions: str | None = None


class RecruitmentAutomationRuleCreate(BaseModel):
    trigger_event: str = Field(..., min_length=1, max_length=50)
    conditions: dict | None = None
    action_type: str = Field(..., min_length=1, max_length=50)
    action_config: dict | None = None
    is_active: bool = True


class RecruitmentAutomationRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    trigger_event: str
    conditions: dict | None
    action_type: str
    action_config: dict | None
    is_active: bool
    created_at: datetime


class RecruitmentNotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    title: str
    message: str
    is_read: bool
    created_at: datetime


class RecruitmentRecentActivity(BaseModel):
    id: uuid.UUID
    at: datetime
    kind: str  # stage, note, interview, offer, system
    title: str
    detail: str | None = None
    actor: str | None = None
    who: str
    job_title: str


class RequisitionApproval(BaseModel):
    requisition_id: uuid.UUID | None = None
    approve: bool = True
    create_job: bool | None = None
    location: str | None = Field(None, min_length=1, max_length=100)
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    employment_type: str = "FULL_TIME"
    comment: str | None = Field(None, max_length=2000)


class RequisitionStatusUpdateRequest(BaseModel):
    status: str = Field(..., min_length=1, max_length=30)
    comment: str | None = Field(None, max_length=2000)


class RequisitionConvertToJobRequest(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=150)
    category: str | None = Field(None, max_length=100)
    department: str | None = Field(None, min_length=1, max_length=100)
    department_id: uuid.UUID | None = None
    designation: str | None = Field(None, min_length=1, max_length=100)
    designation_id: uuid.UUID | None = None
    office_location_id: uuid.UUID | None = None
    branch_id: uuid.UUID | None = None
    hiring_manager_id: uuid.UUID | None = None
    location: str | None = Field(None, min_length=1, max_length=100)
    work_mode: str | None = Field(None, max_length=30)
    employment_type: str | None = None
    vacancies: int | None = Field(None, ge=1)
    min_experience: int | None = Field(None, ge=0)
    max_experience: int | None = Field(None, ge=0)
    min_salary: Decimal | None = Field(None, ge=0)
    max_salary: Decimal | None = Field(None, ge=0)
    currency: str | None = Field(None, min_length=1, max_length=10)
    job_description: str | None = None
    skills: list[str] | None = None
    status: str = "DRAFT"
    idempotency_key: str | None = Field(None, max_length=120)
    comment: str | None = Field(None, max_length=2000)

    @field_validator("status")
    @classmethod
    def validate_target_job_status(cls, v: str) -> str:
        norm = (v or "DRAFT").strip().upper()
        if norm == "ACTIVE":
            norm = "PUBLISHED"
        if norm not in {"DRAFT", "PUBLISHED"}:
            raise ValueError("Converted job status must be DRAFT or PUBLISHED.")
        return norm


class RequisitionConvertToJobResponse(BaseModel):
    requisition: JobRequisitionResponse
    job: JobResponse
    created: bool = True


class RecruitmentCompanyConfigResponse(BaseModel):
    company: dict[str, Any]
    config_complete: bool
    missing_fields: list[str] = []
    office_locations: list[dict[str, Any]] = []
    branches: list[dict[str, Any]] = []
    departments: list[dict[str, Any]] = []
    designations: list[dict[str, Any]] = []
    hiring_managers: list[dict[str, Any]] = []
    employment_types: list[dict[str, Any]] = []


class JobPublishResponse(BaseModel):
    channel_name: str
    is_active: bool
    published_at: datetime | None = None
    updated_at: datetime
    unique_key: str | None = None
    url: str | None = None

    class Config:
        from_attributes = True


class JobPublishRequest(BaseModel):
    channel_name: str
    is_active: bool


class JobDuplicateRequest(BaseModel):
    title: str | None = None
    location: str | None = None
    vacancies: int | None = None
    min_salary: Decimal | None = None
    max_salary: Decimal | None = None
