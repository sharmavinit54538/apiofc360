"""EmployeeExperience schemas."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class EmployeeExperienceCreate(BaseModel):
    company_name: str = Field(..., min_length=1, max_length=255)
    designation: str = Field("Employee", min_length=1, max_length=150)
    employment_type: str | None = Field(None, max_length=30)
    start_date: date = Field(default_factory=date.today)
    end_date: date | None = None
    is_current: bool = False
    description: str | None = None
    ctc: Decimal | None = Field(None, ge=0)
    manager_name: str | None = Field(None, max_length=150)
    reason_for_leaving: str | None = None
    experience_certificate_url: str | None = Field(None, max_length=500)
    relieving_letter_url: str | None = Field(None, max_length=500)
    salary_slip_url: str | None = Field(None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def map_frontend_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "job_title" in data and ("designation" not in data or not data["designation"]):
                data["designation"] = data["job_title"]
            if isinstance(data.get("company_name"), str):
                data["company_name"] = data["company_name"].strip()
            if isinstance(data.get("designation"), str):
                data["designation"] = data["designation"].strip()
            if "start_date" in data and (data["start_date"] is None or str(data["start_date"]).strip() == ""):
                data.pop("start_date", None)
            if "end_date" in data and (data["end_date"] is None or str(data["end_date"]).strip() == ""):
                data["end_date"] = None
            if "employment_type" in data and (data["employment_type"] is None or str(data["employment_type"]).strip() == ""):
                data["employment_type"] = None
            if "description" in data and (data["description"] is None or str(data["description"]).strip() == ""):
                data["description"] = None
            if "ctc" in data and (data["ctc"] is None or str(data["ctc"]).strip() == ""):
                data["ctc"] = None
            for opt_key in ("manager_name", "reason_for_leaving", "experience_certificate_url", "relieving_letter_url", "salary_slip_url"):
                if opt_key in data and (data[opt_key] is None or str(data[opt_key]).strip() == ""):
                    data[opt_key] = None
            if "tenure_months" in data and ("start_date" not in data or not data["start_date"]):
                from datetime import date, timedelta
                tenure = data.get("tenure_months", 12)
                data["start_date"] = date.today() - timedelta(days=int(tenure) * 30)
        return data

    @model_validator(mode="after")
    def validate_dates(self) -> EmployeeExperienceCreate:
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValueError("end_date must be after start_date")
        if self.is_current and self.end_date:
            raise ValueError("is_current cannot be True when end_date is set")
        return self


class EmployeeExperienceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    company_name: str
    designation: str
    employment_type: str | None
    start_date: date
    end_date: date | None
    is_current: bool
    description: str | None
    ctc: Decimal | None = None
    manager_name: str | None = None
    reason_for_leaving: str | None = None
    experience_certificate_url: str | None = None
    relieving_letter_url: str | None = None
    salary_slip_url: str | None = None
    created_at: datetime
    updated_at: datetime
