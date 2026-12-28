"""Application configuration loaded from environment variables."""

from functools import lru_cache
import json
from typing import Any
from urllib.parse import quote_plus

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the FastAPI application."""

    APP_NAME: str = "OFC HR – Office Function Consolidator (Human Resources)"
    APP_VERSION: str = "2.0.0"
    API_V1_PREFIX: str = "/api/v1"
    API_V2_PREFIX: str = "/api/v2"
    ENVIRONMENT: str = "local"
    DEBUG: bool = False
    ENABLE_ONBOARDING_FLOW: bool = False
    LOG_LEVEL: str = "INFO"
    DEBUG_OTP: bool = Field(
        default=False,
        description="Enable OTP printing in terminal for local development debugging. Only works in local/development environment.",
    )
    ENABLE_DOCS: bool | None = Field(
        default=None,
        description="Explicitly enable or disable public API docs (/docs, /redoc, /openapi.json). Defaults to True in dev/local and False in production.",
    )

    @property
    def is_production(self) -> bool:
        """Check if environment is production (ENVIRONMENT in ('production', 'prod', 'staging'))."""
        return self.ENVIRONMENT.lower() in {"production", "prod", "staging"}

    @property
    def should_print_debug_otp(self) -> bool:
        """Enable terminal OTP output only when DEBUG_OTP=true in local/development environments."""
        env = (self.ENVIRONMENT or "").strip().lower()
        if env in {"production", "prod", "staging", "stage"}:
            return False
        return bool(self.DEBUG_OTP) and env in {"local", "development", "dev"}

    @property
    def should_enable_docs(self) -> bool:
        """
        Determine whether API docs (/docs, /redoc, /openapi.json) should be enabled.
        - If ENABLE_DOCS is explicitly set (True/False), use that value.
        - Otherwise, enable in local/dev (True) and disable in production (False).
        """
        if self.ENABLE_DOCS is not None:
            return self.ENABLE_DOCS
        return not self.is_production

    POSTGRES_USER: str = ""
    POSTGRES_PASSWORD: str = ""
    POSTGRES_DB: str = ""
    POSTGRES_HOST: str = ""
    POSTGRES_PORT: int = 5432
    DATABASE_URL: str = Field(
        default="",
        description="Async SQLAlchemy PostgreSQL URL. Must be set via env var in production.",
    )
    FORCE_IPV4_DB: bool = Field(
        default=False,
        description="Force IPv4 resolution for database host (legacy workaround for IPv6 direct connection issues - e.g., Supabase direct). Default False for Render/standard PostgreSQL.",
    )
    DB_ECHO: bool = False
    # DB pool defaults sized for concurrent dashboard/detail requests without connection starvation.
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 300

    SECRET_KEY: SecretStr = Field(
        default="",
        description="Secret key used for OTP hashing and other symmetric operations. Must be 32+ chars. Set via env var.",
    )
    FIELD_ENCRYPTION_KEY: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Primary AES-256 field-encryption key. For rotation, provide a JSON list or comma-separated "
            "keys with the new write key first and previous read keys after it."
        ),
    )
    JWT_ALGORITHM: str = "HS256"
    JWT_PRIVATE_KEY: SecretStr = Field(
        default="",
        description="RSA private key (PEM format) for signing JWT tokens. Set via env var in production.",
    )
    JWT_PUBLIC_KEY: SecretStr = Field(
        default="",
        description="RSA public key (PEM format) for verifying JWT tokens. Set via env var in production.",
    )
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 365
    REFRESH_TOKEN_GRACE_SECONDS: int = 30
    REFRESH_REUSE_GRACE_SECONDS: int = 30

    # Auth cookie settings
    DIGILOCKER_CLIENT_ID: str = ""
    DIGILOCKER_CLIENT_SECRET: str = ""
    DIGILOCKER_REDIRECT_URI: str = "http://localhost:8000/api/v1/employee/document-verification/digilocker/callback"
    DIGILOCKER_API_BASE_URL: str = "https://digilocker.meripehchaan.gov.in/public/oauth2"

    COOKIE_NAME: str = "ofc360_refresh_token"
    COOKIE_DOMAIN: str | None = None
    COOKIE_SECURE: bool | None = None
    COOKIE_SAMESITE: str = "lax"
    REFRESH_COOKIE_MAX_AGE: int = 365 * 24 * 3600

    SUPER_ADMIN_EMAIL: str = "superadmin@ofc360.com"
    SUPER_ADMIN_PASSWORD: SecretStr = Field(
        default=SecretStr(""),
        description="Platform Super Admin initial password. MUST be set via env var in production.",
    )
    RESET_SUPER_ADMIN_PASSWORD: bool = Field(
        default=False,
        description="Set to true to force-reset the super admin password on next startup.",
    )

    BCRYPT_ROUNDS: int = 12
    # Consolidated CORS origins - supported in all environments (production & development)
    CORS_ORIGINS: list[str] = [
        "https://ofc360.com",
        "https://www.ofc360.com",
        "https://api.ofc360.com",
        "https://app.ofc360.com",
        "https://ofc360.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    # Production CORS origins - only explicitly configured origins
    BACKEND_CORS_ORIGINS: list[str] = [
        "https://api.ofc360.com",
        "https://ofc360.com",
        "https://www.ofc360.com",
        "https://app.ofc360.com",
        "https://ofc360.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    # Development origins - only used when ENVIRONMENT is local/development/dev
    DEV_CORS_ORIGINS: list[str] = [
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://192.168.31.230:8080",
        "http://192.168.31.235:8080",
        "http://localhost:3000",
        "http://localhost:8000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
    ]
    ALLOWED_ORIGINS: list[str] = [
        "https://api.ofc360.com",
        "https://ofc360.com",
        "https://www.ofc360.com",
        "https://app.ofc360.com",
        "https://ofc360.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    TRUSTED_PROXY_CIDRS: str = ""
    REGISTER_RATE_LIMIT: str = "5/minute"
    LOGIN_RATE_LIMIT_LIMIT: int = 5
    LOGIN_RATE_LIMIT_WINDOW: int = 60

    API_RATE_LIMIT_ENABLED: bool = True
    API_RATE_LIMIT_PER_MINUTE: int = 300
    API_RATE_LIMIT_PER_HOUR: int = 10000
    API_RATE_LIMIT_BURST: int = 60

    OTP_EXPIRE_MINUTES: int = 10
    OTP_RESEND_COOLDOWN_SECONDS: int = 30
    OTP_MAX_ATTEMPTS: int = 5

    # Password Reset specific settings
    PASSWORD_RESET_OTP_LENGTH: int = 6
    PASSWORD_RESET_OTP_EXPIRY_SECONDS: int = 300
    PASSWORD_RESET_TOKEN_EXPIRY_SECONDS: int = 600
    PASSWORD_RESET_MAX_OTP_ATTEMPTS: int = 5
    PASSWORD_RESET_RESEND_COOLDOWN_SECONDS: int = 60
    PASSWORD_RESET_MAX_RESENDS_PER_HOUR: int = 5

    SMTP_HOST: str = "localhost"
    SMTP_PORT: int = 587
    SMTP_USERNAME: str | None = None
    SMTP_PASSWORD: SecretStr | None = None
    SMTP_FROM_EMAIL: str = "no-reply@example.com"
    SMTP_FROM_NAME: str = "HRMS Portal"
    SMTP_USE_TLS: bool = True   # STARTTLS on port 587
    SMTP_USE_SSL: bool = False  # SSL on port 465
    CONTACT_NOTIFY_EMAIL: str = Field(
        default="",
        description="Optional email address(es) notified in the background when a public contact inquiry is submitted.",
    )
    COMPANY_LOGO_URL: str = "/static/logo.png"

    # Employee module settings
    COMPANY_EMAIL_DOMAIN: str = "company.com"
    ACTIVATION_TOKEN_EXPIRE_HOURS: int = 72
    FRONTEND_BASE_URL: str = "https://ofc360.com"
    INTERVIEW_FRONTEND_URL: str = ""
    INTERVIEW_SEND_LOCAL_EMAIL: bool = False
    INTERVIEW_LANGUAGE: str = "en"
    INTERVIEW_SPEECH_PROVIDER: str = "local"
    INTERVIEW_WHISPER_DIR: str = ""
    INTERVIEW_MEDIA_DIR: str = "~/.ofc360/interview-media"
    INTERVIEW_RETENTION_DAYS: int = Field(30, ge=1, le=365)
    DEEPGRAM_API_KEY: str = Field("", repr=False)
    ELEVENLABS_API_KEY: str = Field("", repr=False)
    INTERVIEW_VOICE_ID: str = "21m00Tcm4TlvDq8ikWAM"

    # ── GitHub OAuth settings ────────────────────────────────────────────────
    GITHUB_CLIENT_ID: str = Field(default="", description="GitHub OAuth App Client ID")
    GITHUB_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), description="GitHub OAuth App Client Secret")
    GITHUB_REDIRECT_URI: str = Field(default="", description="GitHub OAuth redirect URI")

    # ── Google OAuth settings ────────────────────────────────────────────────
    GOOGLE_CLIENT_ID: str = Field(default="", description="Google OAuth App Client ID")
    GOOGLE_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), description="Google OAuth App Client Secret")
    GOOGLE_REDIRECT_URI: str = Field(default="", description="Google OAuth redirect URI")

    # ── Razorpay Payment Gateway settings ────────────────────────────────────
    RAZORPAY_KEY_ID: str = Field(default="", description="Razorpay Key ID")
    RAZORPAY_KEY_SECRET: SecretStr = Field(default=SecretStr(""), description="Razorpay Key Secret")
    RAZORPAY_WEBHOOK_SECRET: SecretStr = Field(default=SecretStr(""), description="Razorpay Webhook Secret")
    RAZORPAY_MODE: str = Field(
        default="auto",
        description="Razorpay operating mode: 'auto' (infer from key prefix), 'test', or 'live'",
    )
    RAZORPAY_CURRENCY: str = Field(default="INR", description="Default Razorpay Currency")
    RAZORPAY_API_BASE_URL: str = Field(
        default="https://api.razorpay.com/v1",
        description="Razorpay REST API base URL",
    )
    RAZORPAY_CONNECT_TIMEOUT_SECONDS: float = Field(
        default=3.0,
        ge=0.5,
        le=15.0,
        description="TCP/TLS connect timeout in seconds for Razorpay API calls",
    )
    RAZORPAY_TIMEOUT_SECONDS: float = Field(
        default=8.0,
        ge=1.0,
        le=30.0,
        description="Total/read timeout in seconds for Razorpay API calls",
    )

    # ── SaaS Billing, Entitlements & Indian Tax Invoice settings ────────────
    BILLING_ENABLED: bool = Field(default=True, description="Master toggle for SaaS billing & Razorpay endpoints")
    BILLING_DEFAULT_TRIAL_DAYS: int = Field(default=14, ge=0, le=365, description="Default organization trial duration in days")
    BILLING_GRACE_PERIOD_DAYS: int = Field(default=7, ge=0, le=90, description="Configurable grace period in days after renewal/expiry failure")
    BILLING_CHECKOUT_SESSION_TTL_MINUTES: int = Field(default=30, ge=5, le=1440, description="Checkout session expiry duration in minutes")
    BILLING_RAZORPAY_SUBSCRIPTIONS_ENABLED: bool = Field(default=False, description="Whether Razorpay Subscriptions recurring billing is enabled on merchant account")
    BILLING_ENFORCE_ENTITLEMENTS: bool = Field(default=True, description="Enforce backend employee seat limits and module entitlements")
    BILLING_SUPPLIER_LEGAL_NAME: str = Field(default="EquinoxSphere Technologies Pvt. Ltd.", description="Supplier legal name on tax invoices")
    BILLING_SUPPLIER_GSTIN: str = Field(default="", description="Supplier GSTIN (leave empty if unregistered)")
    BILLING_SUPPLIER_STATE_CODE: str = Field(default="27", description="Supplier 2-digit Indian GST state code (e.g., 27 for Maharashtra)")
    BILLING_SUPPLIER_STATE_NAME: str = Field(default="Maharashtra", description="Supplier state name for place of supply")
    BILLING_SUPPLIER_ADDRESS: str = Field(default="India", description="Supplier registered billing address")
    BILLING_SUPPLIER_EMAIL: str = Field(default="billing@ofc360.com", description="Supplier billing support email")
    BILLING_SAC_CODE: str = Field(default="998314", description="SAC code for SaaS/IT infrastructure services")
    BILLING_INVOICE_PREFIX: str = Field(default="OFC360/INV", description="Sequential tax invoice number prefix")
    BILLING_CREDIT_NOTE_PREFIX: str = Field(default="OFC360/CN", description="Sequential credit note number prefix")



    # ── Ollama / LLM settings ────────────────────────────────────────────────
    OLLAMA_ENABLED: bool = True
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_HOST: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "llama3.2:3b"
    OLLAMA_DEFAULT_MODEL: str = "llama3.2:3b"
    OLLAMA_EMBEDDING_MODEL: str = "nomic-embed-text:latest"
    OLLAMA_FALLBACK_MODEL: str = "gemma:2b"
    OLLAMA_PRIORITY: int = 1
    OLLAMA_TIMEOUT: int = 120
    OLLAMA_TIMEOUT_SECONDS: int = 120
    OLLAMA_CONNECT_TIMEOUT: int = 10
    OLLAMA_READ_TIMEOUT: int = 300
    OLLAMA_CHAT_TIMEOUT_SECONDS: int = 110
    OLLAMA_KEEP_ALIVE: str = "30m"
    OLLAMA_MAX_CONNECTIONS: int = 50
    OLLAMA_TEMPERATURE: float = 0.3
    OLLAMA_TOP_P: float = 0.9
    OLLAMA_NUM_PREDICT: int = 1024
    OLLAMA_NUM_CTX: int = 4096
    OLLAMA_NUM_PARALLEL: int = 1
    OLLAMA_MAX_LOADED_MODELS: int = 1

    # ── AI Assistant specific settings ───────────────────────────────────────
    AI_SQL_MODEL: str = "llama3.2:3b"
    AI_ANSWER_MODEL: str = "llama3.2:3b"
    AI_CHAT_TIMEOUT_SECONDS: int = 110
    AI_CHAT_NUM_PREDICT: int = 512
    AI_SQL_TIMEOUT_SECONDS: int = 30
    AI_AUTO_PULL_MODELS: bool = False
    AI_DB_READONLY_URL: str = ""
    AI_HR_TOOLS_ENABLED: bool | None = Field(
        default=None,
        description=(
            "Feature flag for modular read-only HR intelligence tool engine. "
            "Defaults to True in local/dev/test and False in production/staging unless explicitly set."
        ),
    )
    AI_MAX_PROMPT_CHARS: int = 4000
    AI_MAX_RESPONSE_CHARS: int = 16000
    AI_MAX_TOOL_CALLS_PER_TURN: int = 4
    AI_MAX_TOOL_DEPTH: int = 3
    AI_TOOL_QUERY_TIMEOUT_SECONDS: float = 8.0
    AI_MAX_RESULTS_PER_TOOL: int = 50
    AI_TENANT_RATE_LIMIT_PER_MINUTE: int = 120
    AI_TENANT_RATE_LIMIT_PER_HOUR: int = 2000
    AI_PROVIDER_CIRCUIT_BREAKER_THRESHOLD: int = 5
    AI_PROVIDER_CIRCUIT_BREAKER_COOLDOWN_SECONDS: int = 60
    AI_EXTERNAL_PROVIDER_TRANSFER_ENABLED: bool = False

    @property
    def is_ai_hr_tools_enabled(self) -> bool:
        """Enable deterministic HR tool engine in non-production unless explicitly configured."""
        if self.AI_HR_TOOLS_ENABLED is not None:
            return bool(self.AI_HR_TOOLS_ENABLED)
        return not self.is_production

    # ── OCR settings ────────────────────────────────────────────────────────
    OCR_ENGINE_PREFERENCE: str = "auto"      # auto | paddle | easyocr | tesseract
    OCR_FALLBACK_CHAIN: list[str] = ["paddle", "easyocr", "tesseract"]
    OCR_IMAGE_MAX_SIZE_MB: int = 20
    OCR_PREPROCESSING_ENABLED: bool = True

    # ── Google Document AI OCR settings ──────────────────────────────────────
    GOOGLE_PROJECT_ID: str = ""
    GOOGLE_LOCATION: str = "us"
    GOOGLE_PROCESSOR_ID: str = ""
    GOOGLE_APPLICATION_CREDENTIALS: str = ""
    DOCUMENT_OCR_MAX_FILE_SIZE_MB: int = 20
    ALLOWED_DOCUMENT_MIME_TYPES: list[str] = [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/msword",
        "text/plain",
        "text/x-plain",
        "text/markdown",
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/tiff",
    ]

    # ── Vector store settings ────────────────────────────────────────────────
    VECTOR_STORE_TYPE: str = "faiss"         # faiss | qdrant | chroma
    VECTOR_STORE_PATH: str = "data/vector_store"
    QDRANT_HOST: str = "localhost"
    QDRANT_PORT: int = 6333
    CHROMA_PERSIST_DIR: str = "data/chroma"
    VECTOR_EMBEDDING_DIM: int = 768

    # ── Redis / Celery settings ──────────────────────────────────────────────
    REDIS_PASSWORD: str | None = Field(
        default=None,
        description="Redis password for authentication. If set, Redis URLs should include it.",
    )
    REDIS_URL: str = Field(
        default="",
        description="Redis URL. Must be set via env var in production. Empty defaults to redis://localhost:6379/0 in local dev only.",
    )
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"
    CELERY_TASK_SOFT_TIME_LIMIT: int = 300
    CELERY_TASK_TIME_LIMIT: int = 600
    USE_CELERY: bool = False  # Graceful sync fallback when False

    # ── Connect WebRTC ICE / TURN settings ───────────────────────────────────
    WEBRTC_STUN_URLS: str = Field(
        default="stun:stun.l.google.com:19302,stun:stun1.l.google.com:19302,stun:stun2.l.google.com:19302",
        description="Comma-separated STUN server URLs for WebRTC ICE negotiation.",
    )
    WEBRTC_TURN_URLS: str = Field(
        default="",
        description="Comma-separated TURN/TURNS relay server URLs for NAT traversal.",
    )
    WEBRTC_TURN_USERNAME: str = Field(
        default="",
        description="TURN relay username (set via environment variables).",
    )
    WEBRTC_TURN_CREDENTIAL: SecretStr = Field(
        default=SecretStr(""),
        description="TURN relay credential/password (set via environment variables).",
    )
    WEBRTC_ICE_SERVERS_JSON: str = Field(
        default="",
        description="Optional JSON array overriding full iceServers entries.",
    )

    # ── File upload settings ─────────────────────────────────────────────────
    UPLOAD_DIR: str = "uploads"
    RESUME_UPLOAD_DIR: str = "uploads/resumes"
    OFFER_LETTER_DIR: str = "uploads/offer_letters"
    MAX_RESUME_SIZE_MB: int = 10
    ALLOWED_RESUME_EXTENSIONS: list[str] = [".pdf", ".doc", ".docx", ".txt", ".jpg", ".jpeg", ".png", ".tiff"]
    DOCUMENT_EXPIRY_WARNING_DAYS: int = 30
    MAX_DOCUMENT_FILE_SIZE_BYTES: int = 10 * 1024 * 1024

    # ── Attendance/Shift Engine settings ──────────────────────────────────────
    ATTENDANCE_DEFAULT_TIMEZONE: str = "Asia/Kolkata"
    ATTENDANCE_EARLY_CHECKIN_WINDOW_MINS: int = 120
    ATTENDANCE_POST_SHIFT_WINDOW_MINS: int = 240
    ATTENDANCE_AUTO_CLOSE_GRACE_HOURS: int = 4
    ATTENDANCE_AUTO_CLOSE_INTERVAL_MINS: int = 15
    ATTENDANCE_AUTO_BREAK_MIN_GROSS_HOURS: float = 6.0
    SHIFT_PLAN_MAX_DAYS: int = 92
    SHIFT_PLAN_MAX_EMPLOYEES: int = 200

    # ── Biometric Security, Liveness & Bounded Concurrency ───────────────────
    BIOMETRIC_ENCRYPTION_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Dedicated Fernet key (or comma-separated rotation ring, active key first) for biometric embeddings.",
    )
    BIOMETRIC_LEGACY_ENCRYPTION_KEYS: SecretStr = Field(
        default=SecretStr(""),
        description="Optional comma-separated legacy Fernet keys/passphrases used strictly for controlled read-migration.",
    )
    FACE_LIVENESS_MODEL_PATH: str = Field(
        default="",
        description="Path to an evaluated presentation-attack detection ONNX model.",
    )
    FACE_LIVENESS_REQUIRED: bool | None = Field(
        default=None,
        description="Require evaluated neural liveness model; defaults to True in production/staging.",
    )
    FACE_PROCESSING_MAX_WORKERS: int = Field(
        default=4,
        ge=1,
        le=32,
        description="Maximum concurrent face processing worker threads.",
    )
    FACE_PROCESSING_TIMEOUT_SECONDS: float = Field(
        default=15.0,
        ge=1.0,
        le=120.0,
        description="Timeout in seconds for bounded face processing worker execution.",
    )
    FACE_CHALLENGE_TTL_SECONDS: int = Field(
        default=120,
        ge=30,
        le=600,
        description="TTL in seconds for single-use biometric verification challenges.",
    )
    ATTENDANCE_IDEMPOTENCY_TTL_HOURS: int = Field(
        default=24,
        ge=1,
        le=168,
        description="Retention hours for attendance mutation idempotency records.",
    )
    ATTENDANCE_MAX_IMAGE_BASE64_BYTES: int = Field(
        default=14 * 1024 * 1024,
        ge=65536,
        le=32 * 1024 * 1024,
        description="Maximum accepted raw Base64 payload byte length for face attendance.",
    )

    @property
    def is_neural_liveness_required(self) -> bool:
        """Whether an evaluated neural PAD model must be available (fails closed in production)."""
        if self.FACE_LIVENESS_REQUIRED is not None:
            return bool(self.FACE_LIVENESS_REQUIRED)
        return self.is_production

    # ── Cloudinary settings ──────────────────────────────────────────────────
    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_API_SECRET: str = ""
    
    # ── Biometric Storage (S3/GCS-compatible) ────────────────────────────────
    BIOMETRIC_STORAGE_BUCKET: str = Field(
        default="",
        description="S3/GCS bucket name for biometric face attendance images. Must be set in production.",
    )
    BIOMETRIC_STORAGE_REGION: str = Field(
        default="us-east-1",
        description="Storage region (e.g., us-east-1, eu-west-1).",
    )
    BIOMETRIC_STORAGE_ENDPOINT_URL: str | None = Field(
        default=None,
        description="Custom S3-compatible endpoint URL (for MinIO, GCS, etc.). Leave empty for AWS S3.",
    )
    BIOMETRIC_STORAGE_ACCESS_KEY: str = Field(
        default="",
        description="Storage access key ID. Must be set in production.",
    )
    BIOMETRIC_STORAGE_SECRET_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Storage secret access key. Must be set in production.",
    )
    BIOMETRIC_STORAGE_USE_SSL: bool = Field(
        default=True,
        description="Use HTTPS for storage connections.",
    )
    BIOMETRIC_STORAGE_SSE_ALGORITHM: str = Field(
        default="AES256",
        description="Server-side encryption algorithm (AES256, aws:kms, or empty for none).",
    )
    BIOMETRIC_STORAGE_KMS_KEY_ID: str | None = Field(
        default=None,
        description="KMS key ID for SSE-KMS encryption (required if SSE_ALGORITHM=aws:kms).",
    )
    BIOMETRIC_STORAGE_RETENTION_DAYS: int = Field(
        default=2555,  # ~7 years
        description="Default retention period for biometric images in days.",
    )


    # LLM Routing & Limits
    LLM_PRIMARY_PROVIDER: str = "ollama"
    LLM_TIMEOUT_SECONDS: int = 60
    AI_JD_TIMEOUT_SECONDS: int = 105
    AI_JD_JOB_TIMEOUT_SECONDS: int = 600
    LLM_MAX_RETRIES: int = 3
    LLM_RATE_LIMIT_RPM: int = 60
    LLM_DAILY_BUDGET_USD: float = 100.0
    LLM_MAX_CONCURRENT_CHATS: int = 1


    # ── AI Agent settings ────────────────────────────────────────────────────
    AI_SCREENING_THRESHOLD: float = 0.65     # Auto-shortlist above this score
    AI_REJECTION_THRESHOLD: float = 0.35     # Auto-reject below this score
    AI_AUTO_REJECT_ENABLED: bool = False     # Compliance: never auto-reject unless explicitly enabled
    AI_SCREENING_RESUME_MAX_CHARS: int = 12000 # Max characters to retain from resume before truncation
    AI_SCREENING_JD_MAX_CHARS: int = 6000    # Max characters to retain from job description
    AI_SCREENING_MAX_CONCURRENCY: int = 5    # Max concurrent LLM screening calls
    AI_SCREENING_TIMEOUT_SECONDS: int = 45   # Timeout per screening LLM call
    AI_SCREENING_MAX_RETRIES: int = 2        # Max retries on transient LLM failures
    AI_RANKING_TOP_N: int = 50               # Default top-N for ranking
    AI_CONFIDENCE_MIN: float = 0.0
    AI_CONFIDENCE_MAX: float = 1.0

    # ── Rate limiting ────────────────────────────────────────────────────────
    AI_RATE_LIMIT_PER_MINUTE: int = 120
    AI_RATE_LIMIT_PER_HOUR: int = 2000

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @field_validator("DEBUG", "DEBUG_OTP", "FORCE_IPV4_DB", "DB_ECHO", "SMTP_USE_TLS", "SMTP_USE_SSL", "OCR_PREPROCESSING_ENABLED", "USE_CELERY", "RESET_SUPER_ADMIN_PASSWORD", "AI_AUTO_REJECT_ENABLED", "AI_EXTERNAL_PROVIDER_TRANSFER_ENABLED", mode="before")
    @classmethod
    def parse_bool(cls, value: Any) -> bool:
        """Parse booleans defensively when global env vars are present."""

        if value is None:
            return value
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on", "debug"}:
                return True
            if normalized in {"0", "false", "no", "off", "release", "prod", "production", ""}:
                return False
        return value

    @field_validator("AI_HR_TOOLS_ENABLED", mode="before")
    @classmethod
    def parse_optional_ai_hr_tools_enabled(cls, value: Any) -> bool | None:
        """Parse optional AI_HR_TOOLS_ENABLED flag while preserving None/empty as unset."""
        if value is None:
            return None
        if isinstance(value, str) and value.strip().lower() in {"", "none", "null"}:
            return None
        return cls.parse_bool(value)

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def validate_database_url(cls, value: Any) -> str:
        """Ensure the database URL uses the async PostgreSQL driver and valid host."""

        if isinstance(value, str):
            val = value.strip().strip('"').strip("'")
            if val.startswith("DATABASE_URL="):
                val = val[len("DATABASE_URL="):].strip().strip('"').strip("'")
            if not val:
                return ""
            if "postgres.railway.internal" in val:
                raise ValueError(
                    "DATABASE_URL contains Railway internal host 'postgres.railway.internal' which is unreachable from Render/outside Railway. "
                    "Please replace it with Railway's Public/External Connection URL (e.g. monorail.proxy.rlwy.net or TCP proxy domain)."
                )
            if val.startswith("postgres://"):
                val = val.replace("postgres://", "postgresql+asyncpg://", 1)
            elif val.startswith("postgresql://"):
                val = val.replace("postgresql://", "postgresql+asyncpg://", 1)
            elif val.startswith("postgresql+psycopg2://"):
                val = val.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
            elif val.startswith("postgresql+psycopg://"):
                val = val.replace("postgresql+psycopg://", "postgresql+asyncpg://", 1)

            if not val.startswith("postgresql+asyncpg://"):
                raise ValueError("DATABASE_URL must start with postgresql+asyncpg://")
            return val
        return value

    @model_validator(mode="after")
    def assemble_database_url_fallback(self) -> "Settings":
        """Build DATABASE_URL from POSTGRES_* env vars when DATABASE_URL is omitted in local/dev."""
        if (not self.DATABASE_URL) and self.POSTGRES_HOST and self.POSTGRES_USER and self.POSTGRES_DB:
            user_enc = quote_plus(self.POSTGRES_USER)
            pwd_enc = quote_plus(self.POSTGRES_PASSWORD) if self.POSTGRES_PASSWORD else ""
            auth = f"{user_enc}:{pwd_enc}" if pwd_enc else user_enc
            self.DATABASE_URL = (
                f"postgresql+asyncpg://{auth}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
            )
        return self

    @field_validator("CORS_ORIGINS", "BACKEND_CORS_ORIGINS", "ALLOWED_ORIGINS", "DEV_CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: Any) -> list[str]:
        """Accept CORS origins as a JSON list, Python list, or comma-separated string, safely sanitizing origins."""
        if isinstance(value, str):
            stripped = value.strip().strip("'").strip('"').strip()
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, list):
                        return [
                            str(origin).strip().strip("'\"").rstrip("/")
                            for origin in parsed
                            if str(origin).strip().strip("'\"").rstrip("/")
                        ]
                except Exception:
                    pass
            # Fallback to splitting by comma and cleaning up brackets/quotes
            cleaned = stripped.replace("[", "").replace("]", "").replace('"', '').replace("'", "")
            return [
                origin.strip().rstrip("/")
                for origin in cleaned.split(",")
                if origin.strip().rstrip("/")
            ]
        elif isinstance(value, (list, tuple, set)):
            return [
                str(origin).strip().strip("'\"").rstrip("/")
                for origin in value
                if str(origin).strip().strip("'\"").rstrip("/")
            ]
        return value

    @field_validator("SUPER_ADMIN_EMAIL", mode="before")
    @classmethod
    def validate_super_admin_email(cls, value: Any) -> str:
        """Enforce immutable single super admin identity."""
        if isinstance(value, str):
            clean_email = value.strip().lower()
            if clean_email != "superadmin@ofc360.com":
                raise ValueError("SUPER_ADMIN_EMAIL cannot be changed from 'superadmin@ofc360.com'.")
            return clean_email
        return "superadmin@ofc360.com"

    @field_validator("SECRET_KEY", mode="before")
    @classmethod
    def validate_secret_key(cls, value: Any) -> str:
        """Validate secret strength - must be provided via env, no default."""
        if isinstance(value, str):
            val = value.strip().strip('"').strip("'")
            if not val:
                raise ValueError("SECRET_KEY must be set via environment variable (32+ characters)")
            if len(val) < 32:
                raise ValueError("SECRET_KEY must be at least 32 characters long")
            return val
        return value

    @field_validator("JWT_PRIVATE_KEY", mode="before")
    @classmethod
    def validate_jwt_private_key(cls, value: Any) -> str:
        """Validate JWT private key is provided in production."""
        if isinstance(value, str):
            val = value.strip().strip('"').strip("'")
            return val
        return value

    @field_validator("JWT_PUBLIC_KEY", mode="before")
    @classmethod
    def validate_jwt_public_key(cls, value: Any) -> str:
        """Validate JWT public key is provided in production."""
        if isinstance(value, str):
            val = value.strip().strip('"').strip("'")
            return val
        return value

    @field_validator("RAZORPAY_KEY_ID", "RAZORPAY_CURRENCY", "RAZORPAY_API_BASE_URL", "CONTACT_NOTIFY_EMAIL", mode="before")
    @classmethod
    def sanitize_razorpay_strings(cls, value: Any) -> str:
        """Strip whitespace and accidental surrounding quotes from string settings."""
        if isinstance(value, str):
            return value.strip().strip('"').strip("'")
        return value

    @field_validator("RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", mode="before")
    @classmethod
    def sanitize_razorpay_secrets(cls, value: Any) -> Any:
        """Strip whitespace and accidental quotes from Razorpay secrets."""
        if isinstance(value, str):
            return value.strip().strip('"').strip("'")
        return value

    @field_validator("RAZORPAY_MODE", mode="before")
    @classmethod
    def validate_razorpay_mode(cls, value: Any) -> str:
        """Validate RAZORPAY_MODE is one of auto, test, or live."""
        if isinstance(value, str):
            mode = value.strip().strip('"').strip("'").lower() or "auto"
            if mode not in {"auto", "test", "live"}:
                raise ValueError("RAZORPAY_MODE must be one of: 'auto', 'test', 'live'.")
            return mode
        return "auto"

    @model_validator(mode="after")
    def validate_razorpay_safety(self) -> "Settings":
        """Warn on incomplete or mismatched Razorpay credentials without leaking secrets."""
        import logging
        cfg_logger = logging.getLogger(__name__)
        key_id = (self.RAZORPAY_KEY_ID or "").strip()
        key_secret = self.RAZORPAY_KEY_SECRET.get_secret_value().strip() if hasattr(self.RAZORPAY_KEY_SECRET, "get_secret_value") else str(self.RAZORPAY_KEY_SECRET or "").strip()
        webhook_secret = self.RAZORPAY_WEBHOOK_SECRET.get_secret_value().strip() if hasattr(self.RAZORPAY_WEBHOOK_SECRET, "get_secret_value") else str(self.RAZORPAY_WEBHOOK_SECRET or "").strip()
        mode = (self.RAZORPAY_MODE or "auto").lower()

        if key_id and key_id.startswith("rzp_test_") and mode == "live":
            cfg_logger.critical("Razorpay configuration mismatch: RAZORPAY_MODE=live but RAZORPAY_KEY_ID uses rzp_test_ prefix.")
            if self.is_production and self.BILLING_ENABLED:
                raise ValueError("RAZORPAY_MODE=live conflicts with rzp_test_ key prefix in production.")
        elif key_id and key_id.startswith("rzp_live_") and mode == "test":
            cfg_logger.critical("Razorpay configuration mismatch: RAZORPAY_MODE=test but RAZORPAY_KEY_ID uses rzp_live_ prefix.")
            if self.is_production and self.BILLING_ENABLED:
                raise ValueError("RAZORPAY_MODE=test conflicts with rzp_live_ key prefix in production.")

        if self.is_production and self.BILLING_ENABLED:
            if self.ENVIRONMENT.lower() in {"production", "prod"}:
                if (not key_id.startswith("rzp_live_") or mode != "live" or not key_secret or not webhook_secret
                        or self.RAZORPAY_API_BASE_URL.rstrip("/") != "https://api.razorpay.com/v1"
                        or self.RAZORPAY_CURRENCY.upper() != "INR"):
                    raise ValueError("Production billing requires explicit live mode, valid gateway configuration and INR")
            if not key_id or not key_secret:
                cfg_logger.warning("Razorpay credentials (RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET) are not configured in production.")
            if not webhook_secret:
                cfg_logger.warning("RAZORPAY_WEBHOOK_SECRET is not configured in production; webhook verification will fail.")
            if key_id.startswith("rzp_test_"):
                cfg_logger.warning("Razorpay is configured with a TEST key prefix (rzp_test_) while ENVIRONMENT=%s.", self.ENVIRONMENT)
            if self.RAZORPAY_CURRENCY.upper() != "INR":
                cfg_logger.warning("RAZORPAY_CURRENCY is '%s' instead of primary currency INR.", self.RAZORPAY_CURRENCY)
        return self

    @model_validator(mode="after")
    def validate_production_safety(self) -> "Settings":
        """Prevent default/empty secrets in deployed environments."""

        if self.ENVIRONMENT.lower() in {"production", "prod", "staging"}:
            secret_val = self.SECRET_KEY.get_secret_value()
            if not secret_val or len(secret_val) < 32:
                raise ValueError("SECRET_KEY must be set via environment variable (32+ characters) in production")
            field_key = self.FIELD_ENCRYPTION_KEY.get_secret_value().strip()
            if not field_key:
                raise ValueError("FIELD_ENCRYPTION_KEY must be set via environment variable in production")
            if len(field_key) < 32:
                raise ValueError("FIELD_ENCRYPTION_KEY must be at least 32 characters in production")
            if "change_me" in field_key.lower():
                raise ValueError("FIELD_ENCRYPTION_KEY must not contain a placeholder value in production")
            if not self.DATABASE_URL or not self.DATABASE_URL.startswith("postgresql+asyncpg://"):
                raise ValueError("DATABASE_URL must be set via environment variable in production")
            if not self.REDIS_URL or not self.REDIS_URL.strip():
                raise ValueError("REDIS_URL must be set via environment variable in production")
            # JWT algorithm MUST be RS256 in production
            if self.JWT_ALGORITHM.upper() != "RS256":
                raise ValueError("JWT_ALGORITHM must be RS256 in production (got: " + self.JWT_ALGORITHM + ")")
            # JWT keys required for RS256 in production
            private_key = self.JWT_PRIVATE_KEY.get_secret_value()
            public_key = self.JWT_PUBLIC_KEY.get_secret_value()
            if not private_key or not private_key.strip():
                raise ValueError("JWT_PRIVATE_KEY must be set via environment variable in production when using RS256")
            if not public_key or not public_key.strip():
                raise ValueError("JWT_PUBLIC_KEY must be set via environment variable in production when using RS256")
            # Validate key format
            if not private_key.strip().startswith("-----BEGIN"):
                raise ValueError("JWT_PRIVATE_KEY must be in PEM format")
            if not public_key.strip().startswith("-----BEGIN"):
                raise ValueError("JWT_PUBLIC_KEY must be in PEM format")
            # DigiLocker redirect URI must not be localhost in production when DigiLocker is configured
            if self.DIGILOCKER_CLIENT_ID and self.DIGILOCKER_CLIENT_ID.strip():
                redirect_uri = self.DIGILOCKER_REDIRECT_URI.lower()
                if any(local_addr in redirect_uri for local_addr in ("localhost", "127.0.0.1")):
                    raise ValueError("DIGILOCKER_REDIRECT_URI must not use localhost/127.0.0.1 in production when DIGILOCKER_CLIENT_ID is set")
            # Cloudinary required in production
            if not self.CLOUDINARY_CLOUD_NAME or not self.CLOUDINARY_API_KEY or not self.CLOUDINARY_API_SECRET:
                raise ValueError("CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET must be set via env vars in production")
            # Biometric storage required in production
            if not self.BIOMETRIC_STORAGE_BUCKET:
                raise ValueError("BIOMETRIC_STORAGE_BUCKET must be set via environment variable in production")
            if not self.BIOMETRIC_STORAGE_ACCESS_KEY:
                raise ValueError("BIOMETRIC_STORAGE_ACCESS_KEY must be set via environment variable in production")
            secret_key_val = self.BIOMETRIC_STORAGE_SECRET_KEY.get_secret_value()
            if not secret_key_val or not secret_key_val.strip():
                raise ValueError("BIOMETRIC_STORAGE_SECRET_KEY must be set via environment variable in production")
            bio_enc_key = self.BIOMETRIC_ENCRYPTION_KEY.get_secret_value().strip()
            if not bio_enc_key:
                raise ValueError("BIOMETRIC_ENCRYPTION_KEY must be set via environment variable in production")
            # Super Admin password: if provided in production, ensure it is strong and not default
            sa_pwd = self.SUPER_ADMIN_PASSWORD.get_secret_value()
            if sa_pwd and (sa_pwd == "SuperAdmin@2026" or len(sa_pwd) < 12):
                raise ValueError("SUPER_ADMIN_PASSWORD must be set to a strong password (12+ chars) via env var in production")
        return self

    @model_validator(mode="after")
    def sync_ollama_host(self) -> "Settings":
        """Set OLLAMA_HOST equal to OLLAMA_BASE_URL if not explicitly provided by env."""
        if "OLLAMA_HOST" not in self.model_fields_set:
            self.OLLAMA_HOST = self.OLLAMA_BASE_URL
        if "OLLAMA_MODEL" in self.model_fields_set and "OLLAMA_DEFAULT_MODEL" not in self.model_fields_set:
            self.OLLAMA_DEFAULT_MODEL = self.OLLAMA_MODEL
        elif "OLLAMA_DEFAULT_MODEL" in self.model_fields_set and "OLLAMA_MODEL" not in self.model_fields_set:
            self.OLLAMA_MODEL = self.OLLAMA_DEFAULT_MODEL
        if "AI_SQL_MODEL" not in self.model_fields_set:
            self.AI_SQL_MODEL = self.OLLAMA_MODEL
        if "AI_ANSWER_MODEL" not in self.model_fields_set:
            self.AI_ANSWER_MODEL = self.OLLAMA_MODEL
        return self

    @model_validator(mode="after")
    def validate_ollama_production_url(self) -> "Settings":
        """Warn if OLLAMA_BASE_URL uses host.docker.internal/localhost in production."""
        import logging
        logger = logging.getLogger(__name__)
        if self.is_production and self.OLLAMA_ENABLED:
            base_url = self.OLLAMA_BASE_URL.lower()
            if any(local_addr in base_url for local_addr in ("localhost", "127.0.0.1", "host.docker.internal", "::1")):
                logger.warning(
                    "OLLAMA_BASE_URL='%s' uses local address in production. "
                    "Set OLLAMA_BASE_URL to your Ollama server's network address (e.g., http://ollama:11434 in Docker Compose, or http://<ollama-host>:11434 on a separate server).",
                    self.OLLAMA_BASE_URL,
                )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""

    return Settings()


settings = get_settings()
