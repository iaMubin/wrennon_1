"""
Centralized app settings, loaded once from environment variables / .env.

Nothing else in the codebase should call os.getenv directly — import
`settings` from here instead. Keeps config sourcing in one place when
this moves from local dev to a real deployment.
"""

import os
import json

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import AliasChoices, Field, field_validator, model_validator
from cryptography.fernet import Fernet, MultiFernet


_SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}


class Settings(BaseSettings):
    # LangSmith Tracing
    langchain_tracing_v2: bool = False
    langchain_api_key: str | None = None
    langchain_project: str | None = None

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM (Groq primary + OpenRouter fallback)
    openrouter_api_key: str | None = None
    openrouter_model: str = "nvidia/nemotron-3.5-super-vl:free"
    allow_free_openrouter_in_prod: bool = False
    llm_primary_model: str = "openai/gpt-oss-120b"
    llm_vision_model: str = "qwen/qwen3.8-27b"
    llm_safety_model: str = "openai/gpt-oss-safeguard-20b"
    llm_timeout_seconds: float = 18.0
    llm_stage_timeout_seconds: float = 22.0
    graph_turn_timeout_seconds: float = 40.0
    llm_reasoning_min_tokens: int = 600
    llm_reasoning_json_min_tokens: int = 1200
    llm_pricing_json: str = "{}"
    llm_usage_retention_days: int = 365
    channel_webhook_secret: str | None = None
    channel_outbound_url: str | None = None
    channel_outbound_secret: str | None = None
    store_return_window_days: int = 30
    groq_api_key: str
    cohere_api_key: str
    cohere_embed_timeout_seconds: float = 6.0
    cohere_rerank_timeout_seconds: float = 6.0

    pinecone_api_key: str
    pinecone_host: str
    pinecone_query_legacy_namespace: bool = False

    app_env: str = "development"
    run_role: str = "all"
    strict_dfu_preflight: bool = False
    cors_allowed_origins: str = "*"
    use_mock_integrations: bool | None = None
    single_merchant_mode: bool | None = None
    ecommerce_provider: str = "shopify"
    shopify_api_key: str | None = None
    shopify_store_url: str | None = None
    shopify_api_version: str | None = None
    store_public_url: str | None = None
    store_demo_mode: str = ""
    zendesk_api_token: str | None = None
    zendesk_subdomain: str | None = None
    zendesk_email: str | None = None

    database_url: str = "sqlite:///./data/wrennon.db"
    redis_url: str = "redis://localhost:6379"

    # Global circuit breaker: total customer WS messages/minute across
    # ALL sessions and IPs combined. This exists specifically because the
    # per-session (15/min) and per-IP (60/min) limits below it are both
    # bypassable by a distributed attacker (many IPs, many sessions) —
    # no single-key Redis counter can stop that. This one can't identify
    # or block the attacker either, but it puts a hard ceiling on total
    # paid-LLM-call volume (cost/quota exposure) the app will ever allow
    # in a given minute, regardless of how the load is distributed.
    # Tune this to your actual Groq/Cohere/Pinecone paid-tier throughput.
    global_ws_message_limit_per_minute: int = 300

    # --- Uploads -------------------------------------------------------
    # Absolute public origin used in upload links (set it behind a proxy so
    # links are https and point at the right host). Falls back to the request.
    public_base_url: str | None = None
    upload_url_ttl_seconds: int = 86400
    upload_retention_days: int = 30            # 0 disables the purge job
    upload_max_total_bytes: int = 2 * 1024**3   # global disk ceiling
    upload_max_files_per_session: int = 15      # per conversation, per 24h
    upload_max_bytes_per_session: int = 15 * 1024 * 1024
    upload_max_per_ip_per_hour: int = 30

    # --- Token handling ------------------------------------------------
    # WebSocket credentials are accepted via the Sec-WebSocket-Protocol header
    # ("wrennon.v1, <jwt>"), which is not written to access logs, history or
    # Referer. The legacy ?token= query string is only honoured when this is
    # true. None (default) = allowed outside production, refused in production.
    ws_allow_query_token: bool | None = None
    # One-shot recovery switch: when true, the boot-time admin sync overwrites
    # the stored admin password hash with AGENT_PASSWORD_HASH. Leave false:
    # otherwise every restart silently reverts passwords changed in the app.
    force_admin_password_reset: bool = False
    customer_session_ttl_hours: int = 72

    # --- Multi-tenancy ------------------------------------------------
    # Fernet key used to encrypt per-tenant credentials at rest.
    # General at-rest encryption key (Fernet). Encrypts per-tenant credentials AND agents' 2FA secrets.
    # Several keys may be comma-separated for rotation: the FIRST encrypts, all of them decrypt.
    # Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    tenant_secrets_key: str | None = Field(
        None, validation_alias=AliasChoices("SECRETS_ENCRYPTION_KEY", "TENANT_SECRETS_KEY", "tenant_secrets_key")
    )

    # --- Database transport + pool + retention --------------------------
    # TLS mode for Postgres connections: disable|allow|prefer|require|verify-ca|verify-full. Unset =
    # "require" in production, driver default elsewhere. A sslmode already present in DATABASE_URL wins.
    database_sslmode: str | None = None
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 10
    db_pool_recycle_seconds: int = 1800
    db_statement_timeout_ms: int = 15000
    # Automatically delete RESOLVED conversations (+ messages, uploads) older than this many days.
    # 0 = off (default: deleting data is never something to switch on by surprise); otherwise 30..3650.
    conversation_retention_days: int = 0
    # Widgets that send no tenant key land in the built-in "default" tenant
    # (single-merchant deployments). Set false once every storefront sends its key.
    allow_default_tenant: bool = True
    # Plain agents only see the unclaimed queue + their own / @-mentioned
    # conversations. Set false for tiny teams that want everyone to see everything.
    restrict_agent_visibility: bool = True

    # JWT settings for agent login. jwt_secret_key MUST be overridden in
    # .env for any real deployment — this default is fine for local dev
    # only, since anyone reading this source file could forge a token
    # otherwise.
    jwt_secret_key: str = "dev-only-change-this-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480  # 8-hour agent shift

    # Hardcoded single agent account, per Mubin's decision for this
    # build phase. Replace with a real Agent table + registration flow
    # before adding a second agent.
    agent_username: str = "mubin"
    agent_password_hash: str = ""  # set in .env — see generate_agent_password.py

    # --- External Storefront Connector & Observability --------------------
    external_store_url: str | None = None
    external_store_secret: str | None = None
    external_store_public_url: str | None = None
    allow_private_store_urls: bool | None = None
    metrics_token: str | None = None
    otel_service_name: str = "wrennon"
    otel_exporter_otlp_endpoint: str = ""

    # --- Automated Backups & Uptime Monitoring / External Alerting --------
    enable_automated_backups: bool = True
    backup_dir: str = "./data/backups"
    backup_retention_days: int = 14
    backup_verify_after_create: bool = True
    sla_sweep_interval_seconds: int = 60
    email_imap_sync_interval_seconds: int = 120
    dlq_alert_interval_seconds: int = 60
    uptime_probe_urls: str = ""
    uptime_probe_interval_seconds: int = 120
    uptime_alert_cooldown_seconds: int = 300
    alert_webhook_url: str | None = None
    alert_email_to: str | None = None
    alert_from_email: str | None = None
    alert_smtp_host: str | None = None
    alert_smtp_port: int = 587
    alert_smtp_username: str | None = None
    alert_smtp_password: str | None = None
    alert_resend_api_key: str | None = None

    # --- Stateless Object Storage (local | s3) ----------------------------
    storage_backend: str = "local"
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    s3_region: str = "us-east-1"
    s3_key_prefix: str = "wrennon"

    @field_validator("ecommerce_provider", mode="before")
    @classmethod
    def default_empty_ecommerce_provider(cls, value):
        # Empty environment values are used by the test harness to mask a
        # developer's local .env choice. Resolve them to the safe default.
        return "shopify" if value is None or not str(value).strip() else value

    @property
    def allow_ws_query_token(self) -> bool:
        if self.ws_allow_query_token is not None:
            return self.ws_allow_query_token
        return self.app_env != "production"

    @property
    def enforce_single_merchant(self) -> bool:
        return self.single_merchant_mode if self.single_merchant_mode is not None else self.app_env == "production"

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_allowed_origins.split(",")]

    @property
    def private_store_urls_allowed(self) -> bool:
        if self.allow_private_store_urls is not None:
            return self.allow_private_store_urls
        return self.app_env != "production"

    @model_validator(mode="after")
    def _validate_storage_backend(self):
        if self.storage_backend not in ("local", "s3"):
            raise ValueError("STORAGE_BACKEND must be 'local' or 's3'")
        if self.storage_backend == "s3":
            if not (self.s3_bucket and self.s3_access_key_id and self.s3_secret_access_key):
                raise ValueError(
                    "STORAGE_BACKEND=s3 requires S3_BUCKET, S3_ACCESS_KEY_ID, and S3_SECRET_ACCESS_KEY"
                )
        return self

    @model_validator(mode="after")
    def _validate_data_protection(self):
        if self.database_sslmode is not None and self.database_sslmode not in _SSL_MODES:
            raise ValueError(f"DATABASE_SSLMODE must be one of {sorted(_SSL_MODES)}")
        if self.conversation_retention_days and not 30 <= self.conversation_retention_days <= 3650:
            raise ValueError("CONVERSATION_RETENTION_DAYS must be 0 (off) or between 30 and 3650; "
                             "a smaller value would risk deleting conversations people still rely on.")
        if self.llm_usage_retention_days and not 30 <= self.llm_usage_retention_days <= 3650:
            raise ValueError("LLM_USAGE_RETENTION_DAYS must be 0 (off) or between 30 and 3650.")
        if not 1 <= self.store_return_window_days <= 365:
            raise ValueError("STORE_RETURN_WINDOW_DAYS must be between 1 and 365.")
        if bool(self.channel_outbound_url) != bool(self.channel_outbound_secret):
            raise ValueError("CHANNEL_OUTBOUND_URL and CHANNEL_OUTBOUND_SECRET must be configured together.")
        if self.channel_webhook_secret and len(self.channel_webhook_secret) < 32:
            raise ValueError("CHANNEL_WEBHOOK_SECRET must contain at least 32 characters.")
        if self.channel_outbound_secret and len(self.channel_outbound_secret) < 32:
            raise ValueError("CHANNEL_OUTBOUND_SECRET must contain at least 32 characters.")
        if self.channel_outbound_url:
            from urllib.parse import urlparse
            parsed_relay = urlparse(self.channel_outbound_url)
            if not parsed_relay.hostname or parsed_relay.scheme not in {"https", "http"} or parsed_relay.username or parsed_relay.password or parsed_relay.fragment:
                raise ValueError("CHANNEL_OUTBOUND_URL must be an absolute HTTP(S) URL without user-info or fragment.")
            if self.app_env == "production" and parsed_relay.scheme != "https":
                raise ValueError("CHANNEL_OUTBOUND_URL must use HTTPS in production.")
        try:
            pricing = json.loads(self.llm_pricing_json or "{}")
            if not isinstance(pricing, dict):
                raise ValueError
            for model, rates in pricing.items():
                if not isinstance(model, str) or not model.strip() or not isinstance(rates, dict):
                    raise ValueError
                for field_name in ("input_usd_per_1m", "output_usd_per_1m"):
                    rate = rates.get(field_name, 0)
                    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate < 0:
                        raise ValueError
        except (json.JSONDecodeError, TypeError, ValueError):
            raise ValueError("LLM_PRICING_JSON must map model names to non-negative per-million token rates.") from None
        if self.ecommerce_provider.strip().lower() not in {"shopify", "store_db"}:
            raise ValueError("ECOMMERCE_PROVIDER must be 'shopify' or 'store_db'.")
        if self.tenant_secrets_key:
            try:
                keys = [Fernet(key.strip().encode()) for key in self.tenant_secrets_key.split(",") if key.strip()]
                if not keys:
                    raise ValueError("empty key list")
                MultiFernet(keys)
            except (TypeError, ValueError):
                raise ValueError("SECRETS_ENCRYPTION_KEY must contain one or more valid Fernet keys.") from None
        if self.app_env == "production" and not self.database_url.startswith("sqlite"):
            from urllib.parse import parse_qs, urlparse
            in_url = (parse_qs(urlparse(self.database_url).query).get("sslmode") or [None])[0]
            if (in_url or self.database_sslmode) in ("disable", "allow"):
                raise ValueError("Production database connections must use TLS: remove sslmode=disable/allow "
                                 "(DATABASE_URL / DATABASE_SSLMODE).")
        return self

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        if self.app_env not in ("development", "staging", "production"):
            raise ValueError("app_env must be one of: development, staging, production")
        if self.run_role not in ("all", "web", "worker"):
            raise ValueError("RUN_ROLE must be one of: all, web, worker")

        if self.app_env == "production":
            if self.single_merchant_mode is False:
                raise ValueError("SINGLE_MERCHANT_MODE cannot be disabled in production for this deployment.")
            if self.use_mock_integrations is True:
                raise ValueError("USE_MOCK_INTEGRATIONS=true is forbidden in production.")
            if self.redis_url.startswith("memory://"):
                raise ValueError(
                    "REDIS_URL=memory://... is a dev-only stub that silently DISABLES "
                    "login lockout and all WebSocket/API rate limiting. Point REDIS_URL "
                    "at a real Redis instance in production."
                )
            if self.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY":
                raise ValueError("Production cannot use the local mocked knowledge base.")
            if not self.tenant_secrets_key:
                raise ValueError("SECRETS_ENCRYPTION_KEY is required in production to protect TOTP and store credentials.")
            if self.jwt_secret_key == "dev-only-change-this-in-production":  # nosec B105
                raise ValueError(
                    "JWT_SECRET_KEY is using the insecure development default in "
                    "production. Set a real, random JWT_SECRET_KEY before starting "
                    "the app in production — a warning here isn't enough, since "
                    "this key signs every agent session token."
                )
            if len(self.jwt_secret_key) < 32:
                raise ValueError("JWT_SECRET_KEY must be at least 32 characters in production.")
            if self.cors_allowed_origins.strip() == "*":
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS is still the wildcard default in "
                    "production. Set it to your actual frontend origin(s) — "
                    "wildcard CORS in production also silently disables "
                    "credentialed requests (see main.py), which would break "
                    "cookie-based agent auth rather than just being insecure."
                )
            if self.database_url.startswith("sqlite"):
                raise ValueError(
                    "DATABASE_URL is still SQLite in production. Render's (and "
                    "most PaaS) filesystem is ephemeral, so every deploy/restart "
                    "would silently wipe all conversations/agents/audit logs with "
                    "no error at all. Set DATABASE_URL to your Postgres instance "
                    "before starting the app in production."
                )
            if self.strict_dfu_preflight:
                critical, _ = self.get_dfu_readiness_issues()
                if critical:
                    raise ValueError(
                        "STRICT_DFU_PREFLIGHT failed: " + "; ".join(critical)
                    )
        return self

    @property
    def openrouter_fallback_allowed(self) -> bool:
        if not (self.openrouter_api_key and self.openrouter_api_key.strip()):
            return False
        if self.app_env == "production" and not self.allow_free_openrouter_in_prod and ":free" in self.openrouter_model.lower():
            return False
        return True

    def get_dfu_readiness_issues(self) -> tuple[list[str], list[str]]:
        """Return (critical_issues, warnings) for Done-For-You zero-maintenance reliability."""
        critical: list[str] = []
        warnings: list[str] = []
        if not self.openrouter_fallback_allowed:
            critical.append(
                "No backup LLM provider is active (set OPENROUTER_API_KEY with a non-':free' OPENROUTER_MODEL)"
            )
        if self.app_env == "production":
            if self.storage_backend != "s3":
                critical.append("STORAGE_BACKEND is 'local'; use 's3' (S3/R2) for off-site backups and stateless uploads")
            if not (self.alert_webhook_url or (self.alert_email_to and (self.alert_resend_api_key or self.alert_smtp_host))):
                critical.append("No external ops alerting configured (set ALERT_WEBHOOK_URL or ALERT_EMAIL_TO + SMTP/Resend)")
            if not self.metrics_token:
                warnings.append("METRICS_TOKEN is empty; external Prometheus scrapers need a bearer token in production")
            if not (self.uptime_probe_urls or "").strip():
                warnings.append("UPTIME_PROBE_URLS is empty; configure storefront/ready probe URLs for end-to-end checks")
        return critical, warnings


settings = Settings()


_ENV_SETTING_FIELDS = {
    "ECOMMERCE_PROVIDER": "ecommerce_provider",
    "SHOPIFY_API_KEY": "shopify_api_key",
    "SHOPIFY_STORE_URL": "shopify_store_url",
    "SHOPIFY_API_VERSION": "shopify_api_version",
    "STORE_PUBLIC_URL": "store_public_url",
    "STORE_DEMO_MODE": "store_demo_mode",
}


def env_value(name: str, default: str = "") -> str:
    """Read a supported integration value, preferring process env over loaded .env settings."""
    raw = os.environ.get(name)
    if raw is not None:
        return raw
    field_name = _ENV_SETTING_FIELDS.get(name)
    value = getattr(settings, field_name, None) if field_name else None
    return default if value is None else str(value)
