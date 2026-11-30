"""Authentication request and response schemas."""

from datetime import datetime
from typing import Any, Generic, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.models.user.role import RoleEnum, UserRole
from app.utils.validators import normalize_email, validate_name, validate_password_strength, validate_phone

DataT = TypeVar("DataT")


class ErrorDetail(BaseModel):
    """Machine-readable error detail."""

    field: str | None = None
    message: str


class APIResponse(BaseModel, Generic[DataT]):
    """Common response envelope for success and error responses."""

    success: bool
    message: str
    data: DataT | None = None
    errors: list[ErrorDetail] | None = None
    meta: dict[str, Any] | None = None


class RegisterRequest(BaseModel):
    """Register API request payload for new organization and HR Admin."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(default="", examples=["John Doe"])
    email: EmailStr = Field(..., examples=["john@example.com"])
    phone: str = Field(..., examples=["9876543210"])
    password: str = Field(..., min_length=8, max_length=64, examples=["Password@123"], repr=False)
    company_name: str = Field(..., examples=["Acme Corp"])

    @model_validator(mode="before")
    @classmethod
    def preprocess_register_payload(cls, data: Any) -> Any:
        """Support field aliases and strictly reject any attempts to inject SUPER_ADMIN role."""
        if isinstance(data, dict):
            # SECURITY: Explicitly reject any attempts to register as SUPER_ADMIN or escalate roles
            for role_key in ("role", "user_role", "userRole"):
                val = str(data.get(role_key) or "").strip().lower()
                if "super" in val or "super_admin" in val or "superadmin" in val:
                    raise ValueError("Registration with the SUPER_ADMIN role is strictly prohibited.")
            if data.get("is_super_admin") or data.get("isSuperAdmin"):
                raise ValueError("Registration with Super Admin privileges is strictly prohibited.")

            # Strip any client-provided role fields so registration is exclusively HR Admin
            data.pop("role", None)
            data.pop("user_role", None)
            data.pop("userRole", None)
            data.pop("is_super_admin", None)
            data.pop("isSuperAdmin", None)

            # Normalize email field alias: accept 'identifier' from frontend
            if not data.get("email"):
                if data.get("identifier"):
                    data["email"] = data["identifier"]

            # Normalize phone field alias if phone not provided
            if not data.get("phone"):
                if data.get("phone_number"):
                    data["phone"] = data["phone_number"]
                elif data.get("contact_number"):
                    data["phone"] = data["contact_number"]
                elif data.get("mobile"):
                    data["phone"] = data["mobile"]

            # Normalize company_name alias
            if not data.get("company_name"):
                if data.get("company"):
                    data["company_name"] = data["company"]
                elif data.get("organization_name"):
                    data["company_name"] = data["organization_name"]
                elif data.get("organization"):
                    data["company_name"] = data["organization"]

            # Normalize name if name is empty or not provided
            current_name = str(data.get("name") or "").strip()
            if not current_name:
                if data.get("full_name") and str(data.get("full_name")).strip():
                    data["name"] = str(data.get("full_name")).strip()
                else:
                    first = str(data.get("first_name") or "").strip()
                    last = str(data.get("last_name") or "").strip()
                    full_name = f"{first} {last}".strip()
                    if full_name:
                        data["name"] = full_name
            else:
                data["name"] = current_name
        return data

    @field_validator("name")
    @classmethod
    def validate_name_field(cls, value: str) -> str:
        """Validate and sanitize the user's name."""

        return validate_name(value)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str) -> str:
        """Lowercase and trim email before RFC validation; reject Super Admin email registration."""

        normalized = normalize_email(value)
        if normalized == "superadmin@ofc360.com":
            raise ValueError("The platform Super Admin email cannot be registered via public registration.")
        return normalized

    @field_validator("phone", mode="before")
    @classmethod
    def validate_phone_field(cls, value: Any) -> str:
        """Validate and normalize the phone number."""

        return validate_phone(value)

    @model_validator(mode="after")
    def validate_password_field(self) -> "RegisterRequest":
        """Validate password strength after contextual fields are available."""

        self.password = validate_password_strength(
            self.password,
            email=str(self.email),
            name=self.name,
            phone=self.phone,
        )
        return self


class UserPublic(BaseModel):
    """Safe user fields returned to clients."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    email: EmailStr
    phone: str
    role: RoleEnum = RoleEnum.EMPLOYEE
    is_verified: bool
    email_verified: bool = False
    account_status: str = "PENDING_EMAIL_VERIFICATION"
    created_at: datetime

    @field_validator("role", mode="before")
    @classmethod
    def validate_role_field(cls, value: Any) -> RoleEnum:
        if isinstance(value, RoleEnum):
            return value
        if hasattr(value, "value"):
            return RoleEnum.from_str(str(value.value))
        return RoleEnum.from_str(str(value) if value is not None else None)


class RegisterResponse(APIResponse[None]):
    """Register API response envelope."""


class VerifyEmailRequest(BaseModel):
    """Verify Email API request payload supporting token or email/phone + OTP."""

    model_config = ConfigDict(extra="ignore")

    token: str | None = Field(default=None, description="Secure email verification token from email link")
    email: EmailStr | None = Field(default=None, description="User email for OTP verification")
    identifier: str | None = Field(default=None, description="User email or phone for OTP verification")
    otp: str | None = Field(default=None, description="6-digit OTP code")

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str | None) -> str | None:
        """Lowercase and trim email before RFC validation."""
        if value is None:
            return None
        return normalize_email(value)

    @model_validator(mode="before")
    @classmethod
    def populate_identifier(cls, data: Any) -> Any:
        """Allow 'identifier' to populate 'email' for backwards compatibility."""
        if isinstance(data, dict):
            if not data.get("email") and data.get("identifier"):
                data["email"] = data["identifier"]
        return data

    @field_validator("otp")
    @classmethod
    def validate_otp_field(cls, value: str | None) -> str | None:
        """Validate OTP characters."""
        if value is None:
            return None
        clean_otp = value.strip()
        if not clean_otp.isdigit():
            raise ValueError("OTP must contain only digits.")
        if len(clean_otp) != 6:
            raise ValueError("OTP must be exactly 6 digits.")
        return clean_otp

    @model_validator(mode="after")
    def validate_token_or_otp(self) -> "VerifyEmailRequest":
        """Ensure either token or (email and otp) is supplied."""
        if not self.token and not (self.email and self.otp):
            raise ValueError("Either verification token or email and 6-digit OTP is required.")
        return self


class ResendOTPRequest(BaseModel):
    """Resend verification email / OTP API request payload."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    identifier: str | None = Field(default=None, description="User email or phone for OTP verification")

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str) -> str:
        """Lowercase and trim email before RFC validation."""
        return normalize_email(value)

    @model_validator(mode="before")
    @classmethod
    def populate_identifier(cls, data: Any) -> Any:
        """Allow 'identifier' to populate 'email' for backwards compatibility."""
        if isinstance(data, dict):
            if not data.get("email") and data.get("identifier"):
                data["email"] = data["identifier"]
        return data


class ResendOTPResponse(APIResponse[None]):
    """Resend OTP API response envelope."""


class LoginRequest(BaseModel):
    """Login API request payload."""

    model_config = ConfigDict(extra="ignore")

    identifier: str = Field(..., examples=["john@example.com", "9876543210"])
    password: str = Field(..., examples=["Password@123"], repr=False)

    @model_validator(mode="before")
    @classmethod
    def populate_identifier(cls, data: Any) -> Any:
        """Allow 'email', 'phone', or 'phone_number' field to be used as 'identifier' for backwards compatibility."""
        if isinstance(data, dict):
            if not data.get("identifier"):
                if data.get("email"):
                    data["identifier"] = data["email"]
                elif data.get("phone"):
                    data["identifier"] = str(data["phone"])
                elif data.get("phone_number"):
                    data["identifier"] = str(data["phone_number"])
                elif data.get("contact_number"):
                    data["identifier"] = str(data["contact_number"])
                elif data.get("mobile"):
                    data["identifier"] = str(data["mobile"])
                elif data.get("username"):
                    data["identifier"] = str(data["username"])
        return data


class UserLoginPublic(BaseModel):
    """Safe user fields returned inside login response."""

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: UUID
    name: str | None = "User"
    email: EmailStr
    phone: str | None = None
    role: RoleEnum = RoleEnum.EMPLOYEE
    is_verified: bool
    email_verified: bool = True
    is_email_verified: bool | None = None
    email_verified_at: datetime | None = None
    account_status: str = "ACTIVE"
    must_change_password: bool = False
    onboarding_completed: bool = True
    company_id: UUID | None = None
    company_name: str | None = None

    @model_validator(mode="after")
    def sync_verification_flags(self) -> "UserLoginPublic":
        if self.is_email_verified is None:
            self.is_email_verified = bool(self.is_verified)
        return self

    @field_validator("role", mode="before")
    @classmethod
    def validate_role_field(cls, value: Any) -> RoleEnum:
        if isinstance(value, RoleEnum):
            return value
        if hasattr(value, "value"):
            return RoleEnum.from_str(str(value.value))
        return RoleEnum.from_str(str(value) if value is not None else None)

    @field_validator("company_name", mode="before")
    @classmethod
    def validate_company_name_field(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip() or None
        # Handle mocks or non-string objects gracefully
        if hasattr(value, "_mock_name") or hasattr(value, "_spec_class"):
            return None
        return str(value).strip() or None


class LoginResponseData(BaseModel):
    """Data payload for login response."""

    user: UserLoginPublic | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    token_type: str = "Bearer"
    expires_in: int = 900
    requires_email_verification: bool = False
    verification_id: str | None = None
    masked_email: str | None = None
    email: str | None = None


class LoginResponse(APIResponse[LoginResponseData]):
    """Login API response envelope."""

    requires_email_verification: bool | None = None
    verification_id: str | None = None


class VerifyEmailResponse(APIResponse[LoginResponseData | None]):
    """Verify Email API response envelope."""


class VerifyEmailOtpRequest(BaseModel):
    """Verify Email OTP request payload."""

    model_config = ConfigDict(extra="ignore")

    verification_id: str = Field(..., description="Verification ID from login response")
    otp: str = Field(..., min_length=6, max_length=6, description="6-digit verification code")
    identifier: str | None = Field(default=None, description="Optional email or phone fallback")
    email: str | None = Field(default=None, description="Optional email fallback")


class ResendEmailOtpRequest(BaseModel):
    """Resend Email OTP request payload."""

    model_config = ConfigDict(extra="ignore")

    verification_id: str = Field(..., description="Verification ID from login response")
    email: str | None = Field(default=None, description="Optional email fallback")


class ResendEmailOtpResponseData(BaseModel):
    """Data payload for resend email OTP response."""

    verification_id: str | None = None


class ResendEmailOtpResponse(APIResponse[ResendEmailOtpResponseData]):
    """Resend Email OTP response envelope."""

    verification_id: str | None = None


class RefreshTokenRequest(BaseModel):
    """Refresh token rotation request payload."""

    model_config = ConfigDict(extra="ignore")

    refresh_token: str | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def populate_refresh_token(cls, data: Any) -> Any:
        """Support camelCase 'refreshToken' or 'token' aliases."""
        if isinstance(data, dict):
            if not data.get("refresh_token"):
                if data.get("refreshToken"):
                    data["refresh_token"] = data["refreshToken"]
                elif data.get("token"):
                    data["refresh_token"] = data["token"]
        return data


class RefreshTokenResponseData(BaseModel):
    """Data payload for refresh token response."""

    access_token: str
    refresh_token: str | None = None
    token_type: str = "Bearer"
    expires_in: int = 900


class RefreshTokenResponse(APIResponse[RefreshTokenResponseData]):
    """Refresh token rotation response envelope."""


class ForgotPasswordRequest(BaseModel):
    """Forgot password request payload. Accepts email as 'identifier'."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr = Field(..., examples=["employee@example.com"])

    @model_validator(mode="before")
    @classmethod
    def populate_email(cls, data: Any) -> Any:
        """Allow 'identifier' field to populate 'email' for backwards compatibility."""
        if isinstance(data, dict):
            if not data.get("email") and data.get("identifier"):
                data["email"] = data["identifier"]
        return data

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str) -> str:
        """Trim and lowercase email before RFC validation."""
        return normalize_email(value)


class ResetPasswordRequest(BaseModel):
    """Reset password request payload - supports both OTP flow and token flow."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr | None = None
    identifier: str | None = Field(default=None, description="User email or phone")
    otp: str | None = Field(default=None, min_length=6, max_length=6, examples=["123456"])
    reset_token: str | None = Field(default=None, description="Reset token from verify-reset-otp step")
    new_password: str = Field(..., min_length=8, max_length=64, examples=["NewPassword@123"], repr=False)
    confirm_password: str = Field(..., min_length=8, max_length=64, examples=["NewPassword@123"], repr=False)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str | None) -> str | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return normalize_email(value)

    @model_validator(mode="before")
    @classmethod
    def populate_identifier(cls, data: Any) -> Any:
        """Allow aliases for email, reset_token, and passwords for client compatibility."""
        if isinstance(data, dict):
            if not data.get("email") and data.get("identifier"):
                data["email"] = data["identifier"]
            if not data.get("reset_token"):
                if data.get("resetToken"):
                    data["reset_token"] = data["resetToken"]
                elif data.get("token"):
                    data["reset_token"] = data["token"]
            if not data.get("new_password"):
                if data.get("newPassword"):
                    data["new_password"] = data["newPassword"]
                elif data.get("password"):
                    data["new_password"] = data["password"]
            if not data.get("confirm_password") and data.get("confirmPassword"):
                data["confirm_password"] = data["confirmPassword"]
        return data

    @field_validator("otp")
    @classmethod
    def validate_otp_field(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.isdigit():
            raise ValueError("OTP must contain only digits.")
        if len(value) != 6:
            raise ValueError("OTP must be exactly 6 digits.")
        return value

    @model_validator(mode="after")
    def validate_passwords(self) -> "ResetPasswordRequest":
        """Validate passwords match, meet strength requirements, and have token or OTP+email."""
        if not self.reset_token and not self.otp:
            raise ValueError("Either reset_token or OTP is required.")
        if self.otp and not self.reset_token and not self.email:
            raise ValueError("Email is required when resetting password with OTP.")
        if self.new_password != self.confirm_password:
            raise ValueError("Passwords do not match.")
        self.new_password = validate_password_strength(self.new_password)
        return self


class VerifyResetOTPRequest(BaseModel):
    """Verify reset OTP request payload."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr = Field(..., examples=["employee@example.com"])
    otp: str = Field(..., min_length=6, max_length=6, examples=["583921"])

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str) -> str:
        return normalize_email(value)

    @field_validator("otp")
    @classmethod
    def validate_otp_field(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("OTP must contain only digits.")
        if len(value) != 6:
            raise ValueError("OTP must be exactly 6 digits.")
        return value


class VerifyResetOTPResponseData(BaseModel):
    """Data payload for verify reset OTP response."""

    email: EmailStr
    resetToken: str
    expiresIn: int = Field(..., alias="expires_in", examples=[600])

    model_config = ConfigDict(populate_by_name=True)


class VerifyResetOTPResponse(APIResponse[VerifyResetOTPResponseData]):
    """Verify reset OTP response envelope."""


class ResendResetOTPRequest(BaseModel):
    """Resend reset OTP request payload."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr = Field(..., examples=["employee@example.com"])

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: str) -> str:
        return normalize_email(value)


class ResendResetOTPResponseData(BaseModel):
    """Data payload for resend reset OTP response."""

    expiresIn: int = Field(..., alias="expires_in", examples=[300])
    resendAfter: int = Field(..., alias="resend_after", examples=[60])

    model_config = ConfigDict(populate_by_name=True)


class ResendResetOTPResponse(APIResponse[ResendResetOTPResponseData]):
    """Resend reset OTP response envelope."""


# ---------------------------------------------------------------------------
# Account Management Schemas
# ---------------------------------------------------------------------------


class UserProfileData(BaseModel):
    """Full user profile returned by GET /me."""

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: UUID
    name: str | None = "User"
    email: EmailStr
    phone: str | None = None
    role: RoleEnum = RoleEnum.EMPLOYEE
    is_active: bool = True
    is_verified: bool = True
    email_verified: bool = True
    is_email_verified: bool | None = None
    email_verified_at: datetime | None = None
    account_status: str = "ACTIVE"
    onboarding_completed: bool = True
    company_id: UUID | None = None
    company_name: str | None = None
    created_at: datetime | None = None

    @model_validator(mode="after")
    def sync_profile_verification_flags(self) -> "UserProfileData":
        if self.is_email_verified is None:
            self.is_email_verified = bool(self.is_verified)
        return self

    @field_validator("role", mode="before")
    @classmethod
    def validate_role_field(cls, value: Any) -> RoleEnum:
        if isinstance(value, RoleEnum):
            return value
        if hasattr(value, "value"):
            return RoleEnum.from_str(str(value.value))
        return RoleEnum.from_str(str(value) if value is not None else None)


class UserProfileResponse(APIResponse["UserProfileData"]):
    """GET /me response envelope."""


class ChangePasswordRequest(BaseModel):
    """PATCH /change-password request payload."""

    model_config = ConfigDict(extra="ignore")

    current_password: str = Field(..., examples=["OldPassword@123"], repr=False)
    new_password: str = Field(..., min_length=8, max_length=64, examples=["NewPassword@123"], repr=False)
    confirm_password: str = Field(..., min_length=8, max_length=64, examples=["NewPassword@123"], repr=False)

    @model_validator(mode="after")
    def validate_passwords(self) -> "ChangePasswordRequest":
        """Validate new password strength and confirm-password match."""

        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        self.new_password = validate_password_strength(self.new_password)
        return self


class ChangeEmailRequest(BaseModel):
    """PATCH /change-email request payload."""

    model_config = ConfigDict(extra="ignore")

    new_email: EmailStr = Field(..., examples=["newemail@example.com"])
    password: str = Field(..., examples=["CurrentPassword@123"], repr=False)

    @field_validator("new_email", mode="before")
    @classmethod
    def normalize_new_email(cls, value: str) -> str:
        """Lowercase and trim email before RFC validation."""

        return normalize_email(value)


class VerifyNewEmailRequest(BaseModel):
    """POST /verify-new-email request payload."""

    model_config = ConfigDict(extra="ignore")

    otp: str = Field(..., min_length=6, max_length=6, examples=["123456"])

    @field_validator("otp")
    @classmethod
    def validate_otp_field(cls, value: str) -> str:
        """Validate OTP contains only digits."""

        if not value.isdigit():
            raise ValueError("OTP must contain only digits.")
        return value


class ChangePhoneRequest(BaseModel):
    """PATCH /change-phone request payload."""

    model_config = ConfigDict(extra="ignore")

    phone: str = Field(..., examples=["9876543210"])
    password: str = Field(..., examples=["CurrentPassword@123"], repr=False)

    @model_validator(mode="before")
    @classmethod
    def preprocess_phone_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("phone"):
                if data.get("phone_number"):
                    data["phone"] = data["phone_number"]
                elif data.get("contact_number"):
                    data["phone"] = data["contact_number"]
        return data

    @field_validator("phone", mode="before")
    @classmethod
    def validate_phone_field(cls, value: Any) -> str:
        """Validate phone number format."""

        return validate_phone(value)


class GoogleAuthRequest(BaseModel):
    """Google SSO Auth API request payload."""

    model_config = ConfigDict(extra="ignore")

    code: str | None = Field(default=None, description="Google OAuth authorization code")
    credential: str | None = Field(default=None, description="Google ID token credential from Google Sign-In")
    access_token: str | None = Field(default=None, description="Direct Google access token")
    redirect_uri: str | None = Field(default=None, description="OAuth redirect URI used during authorization")
    email: EmailStr | None = Field(default=None, description="Direct email fallback")
    name: str | None = Field(default=None, description="Display name fallback")
    action: str = Field(default="login", description="login or register")

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: Any) -> str | None:
        if not value:
            return None
        return normalize_email(str(value))


class GoogleAuthUrlResponse(BaseModel):
    """Response containing Google OAuth authorize URL."""

    model_config = ConfigDict(extra="ignore")

    url: str = Field(..., description="Google OAuth authorization URL")



class GitHubAuthRequest(BaseModel):
    """GitHub OAuth SSO API request payload."""

    model_config = ConfigDict(extra="ignore")

    code: str | None = Field(default=None, description="GitHub OAuth authorization code")
    access_token: str | None = Field(default=None, description="Direct GitHub access token if already exchanged")
    redirect_uri: str | None = Field(default=None, description="OAuth redirect URI used during authorization")
    email: EmailStr | None = Field(default=None, description="Direct email fallback")
    name: str | None = Field(default=None, description="Display name fallback")
    action: str = Field(default="login", description="login or register")

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email_field(cls, value: Any) -> str | None:
        if not value:
            return None
        return normalize_email(str(value))


class GitHubAuthUrlResponse(BaseModel):
    """Response containing GitHub OAuth authorize URL."""

    model_config = ConfigDict(extra="ignore")

    url: str = Field(..., description="GitHub OAuth authorization URL")


