import os
from typing import Annotated, Any, ClassVar, List, Union
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
    )

    APP_NAME: str = "VE-JIT Platform"
    APP_VERSION: str = "4.1.0"
    DEBUG: bool = False

    HOST: str = "0.0.0.0"
    PORT: int = 8000
    WORKERS: int = 2

    # NoDecode keeps pydantic-settings from JSON-decoding the env value first,
    # so the documented comma-separated form ("https://a,https://b") works.
    ALLOWED_ORIGINS: Annotated[List[str], NoDecode] = ["*"]

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def split_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    # Secrets may be supplied as a mounted file instead of an environment
    # variable (Kubernetes secret volume, Docker secret, vault agent sidecar).
    # Convention: SECRET_KEY_FILE=/run/secrets/secret_key.
    SECRET_FILE_FIELDS: ClassVar[tuple[str, ...]] = (
        "SECRET_KEY",
        "CLOUD_SIGNER_TOKEN",
        "POLICY_SIGNING_KEY",
        "CLOUD_SYNC_TOKEN",
        "LOCAL_USERS_JSON",
        "OIDC_CLIENT_SECRET",
        "PAYMENT_PSP_TOKEN",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "SMTP_PASSWORD",
        "RESEND_API_KEY",
        "ANTHROPIC_API_KEY",
    )

    @model_validator(mode="before")
    @classmethod
    def load_secret_files(cls, values: Any) -> Any:
        data = dict(values) if isinstance(values, dict) else {}
        for name in cls.SECRET_FILE_FIELDS:
            path = data.get(f"{name}_FILE") or os.environ.get(f"{name}_FILE")
            if not path:
                continue
            try:
                with open(str(path), encoding="utf-8") as handle:
                    data[name] = handle.read().strip()
            except OSError as exc:
                raise ValueError(f"Cannot read secret file for {name}: {exc}") from exc
        return data

    STORE_ID: str = "store_001"
    STORE_NAME: str = "Demo Store"
    STORE_TIMEZONE: str = "America/New_York"
    TENANT_ID: str = "tenant_001"

    # Policy bundle freshness: newest active rule older than this => hard-safety gate closed. 0 disables.
    POLICY_BUNDLE_MAX_AGE_SECONDS: int = 86400

    # Edge -> cloud synchronization. Empty means dry-run (outbox drains report, send nothing).
    CLOUD_SYNC_URL: str = ""
    # Cloud signer: disabled until both are set (never ship a default signing key)
    CLOUD_SIGNER_TOKEN: str = ""
    POLICY_SIGNING_KEY: str = ""  # 32-byte Ed25519 seed, base64url
    POLICY_BUNDLE_TTL_SECONDS: int = 86400

    QUEUE_TARGET_WAIT_SECONDS: int = 180
    QUEUE_MAX_WAIT_SECONDS: int = 300
    QUEUE_ALERT_COOLDOWN_SECONDS: int = 300
    QUEUE_AVG_ORDER_VALUE: float = 45.0
    QUEUE_SAFETY_BUFFER: float = 1.15
    QUEUE_POLL_INTERVAL_SECONDS: int = 30

    DATABASE_URL: str = "sqlite:///./vejit.db"
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 20

    REDIS_URL: str = "redis://redis:6379/0"
    REDIS_MAX_CONNECTIONS: int = 50

    KAFKA_BOOTSTRAP_SERVERS: str = "kafka:9092"
    KAFKA_TOPIC_QUEUE_METRICS: str = "queue-metrics"
    KAFKA_TOPIC_QUEUE_ALERTS: str = "queue-alerts"

    SENSOR_API_URL: str = "http://localhost:8001"
    SENSOR_API_TIMEOUT: int = 5
    SENSOR_API_RETRY_COUNT: int = 3

    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    PROMETHEUS_ENABLED: bool = True
    PROMETHEUS_PORT: int = 9090

    # Atlassian integration (CENTRAL BACKEND ONLY — never on edge nodes).
    # Credentials are read from files, never from the repository or edge config.
    ATLASSIAN_ENABLED: bool = False
    ATLASSIAN_SITE_URL: str = ""          # https://example.atlassian.net
    ATLASSIAN_CLOUD_ID: str = ""
    ATLASSIAN_EMAIL: str = ""
    ATLASSIAN_API_TOKEN_FILE: str = ""    # path to a secret file with the API token
    ATLASSIAN_WEBHOOK_SECRET_FILE: str = ""  # path to Jira webhook HMAC secret
    JIRA_PROJECT_KEY: str = "KAN"          # change-request project
    JSM_SERVICE_DESK_ID: str = ""          # JSM service desk for store incidents
    CONFLUENCE_SPACE_KEY: str = "SD"
    CONFLUENCE_ROOT_PAGE_ID: str = ""      # parent for runbooks/release pages
    ATLASSIAN_RATE_LIMIT_PER_MIN: int = 60  # central backend cap (GitHub Actions + stores share it)
    ATLASSIAN_BURST: int = 10
    ATLASSIAN_MAX_RETRIES: int = 4
    ATLASSIAN_STORM_WINDOW_SECONDS: int = 300
    ATLASSIAN_STORM_KEY_PREFIX: str = "vejit-store-health"

    # Payment boundary: 'none' (demo) or 'tokenized' (real PSP, opaque token only).
    PAYMENT_ADAPTER: str = "none"
    PAYMENT_PSP_URL: str = ""
    PAYMENT_PSP_TOKEN: str = ""

    # ------------------------------------------------------- commercial backend
    # Public base URL used for invite and password-reset links. No secrets.
    PUBLIC_APP_URL: str = "http://localhost:8000"
    SALES_EMAIL: str = ""  # receives new audit-request notifications

    # Transactional email: none (persist only) | smtp | resend | memory (tests).
    EMAIL_PROVIDER: str = "none"
    EMAIL_FROM: str = "VE-JIT <no-reply@localhost>"
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    SMTP_USE_SSL: bool = False
    RESEND_API_KEY: str = ""

    # Billing: none (manual invoices) | stripe.
    BILLING_PROVIDER: str = "none"
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_API_BASE: str = "https://api.stripe.com/v1"
    STRIPE_WEBHOOK_TOLERANCE_SECONDS: int = 300
    STRIPE_AUTOMATIC_TAX: bool = False
    # Recurring per-store prices (monthly) and one-time audit/pilot prices.
    STRIPE_PRICE_AUDIT: str = ""
    STRIPE_PRICE_PILOT: str = ""
    STRIPE_PRICE_STARTER: str = ""
    STRIPE_PRICE_GROWTH: str = ""
    STRIPE_PRICE_SCALE: str = ""

    INVITE_TTL_DAYS: int = 7
    PASSWORD_RESET_TTL_MINUTES: int = 60
    MIN_PASSWORD_LENGTH: int = 12

    # ----------------------------------------------------------- Claude advisor
    # Anthropic Claude is an Intelligence-plane advisor only. It receives a
    # tenant-scoped analytics snapshot (no customer PII), has no tools, and any
    # recommendations it proposes are stored as PROPOSED for human approval.
    CLAUDE_ENABLED: bool = True
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_API_BASE: str = "https://api.anthropic.com"
    ANTHROPIC_VERSION: str = "2026-10-21"
    CLAUDE_MODEL: str = "claude-sonnet-5-5"
    CLAUDE_MAX_TOKENS: int = 2048
    CLAUDE_TIMEOUT_SECONDS: float = 30.0
    CLAUDE_CONTEXT_MAX_SKUS: int = 40
    CLAUDE_MAX_RECOMMENDATIONS: int = 5

    # ---------------------------------------------------------------- identity & access (Phase 1)
    # local = signed HS256 tokens issued by /api/v1/auth/login from env-configured users.
    # oidc  = RS256 tokens issued by the corporate IdP and verified against its JWKS.
    AUTH_MODE: str = "local"
    JWT_ISSUER: str = "ve-jit"
    JWT_AUDIENCE: str = "ve-jit-api"
    # JSON array of local users. Never hardcode credentials in source.
    # Each entry: {"username","password_hash","role","tenants":[...],"stores":[...]}
    LOCAL_USERS_JSON: str = ""
    OIDC_ISSUER: str = ""
    OIDC_AUDIENCE: str = ""
    OIDC_JWKS_URL: str = ""
    OIDC_CLIENT_SECRET: str = ""
    OIDC_JWKS_CACHE_SECONDS: int = 300
    OIDC_ROLE_CLAIM: str = "role"
    OIDC_TENANT_CLAIM: str = "vejit_tenants"
    OIDC_STORE_CLAIM: str = "vejit_stores"

    # Request-scoped defences. Rate limiting is per-process; use a shared store
    # (Redis) when running more than one replica.
    RATE_LIMIT_PER_MINUTE: int = 120
    RATE_LIMIT_BURST: int = 20
    # memory = per-process; redis = shared across replicas (production).
    RATE_LIMIT_BACKEND: str = "memory"
    CSRF_ENFORCE: bool = True

    SECRET_KEY: str = "change-me-in-production-use-long-random-string"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30


settings = Settings()
