from pathlib import Path
from ipaddress import ip_network

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GROWTHOS_", env_file=".env", extra="ignore")
    app_name: str = "Growth OS"
    environment: str = "development"
    public_base_url: str = "http://localhost:8000"
    database_url: str = "sqlite:///./var/growthos.db"
    redis_url: str = "redis://localhost:6379/0"
    auth_secret: str = "development-only-change-before-deployment"
    api_key_pepper: str = ""
    encryption_key: str = ""
    allow_signup: bool = True
    signup_initial_credits: int = 25
    allowed_hosts: list[str] = ["localhost", "127.0.0.1", "testserver"]
    allowed_origins: list[str] = ["http://localhost:8000", "http://127.0.0.1:8000"]
    trusted_proxy_ips: list[str] = Field(default_factory=list)
    jwt_issuer: str | None = None
    jwt_audience: str | None = None
    jwt_jwks_url: str | None = None
    jwt_algorithms: list[str] = ["RS256"]
    asset_dir: Path = Path("var/assets")
    media_max_bytes: int = 25_000_000
    request_max_bytes: int = 1_000_000
    external_actions_enabled: bool = False
    signup_requests_per_hour: int = 10
    api_requests_per_minute: int = 120
    post_upload_api_key: str = ""
    post_upload_base_url: str = "https://api.post-upload.com"
    post_upload_webhook_secret: str = ""
    post_for_me_api_key: str = ""
    post_for_me_base_url: str = "https://api.postforme.dev/v1"
    post_for_me_webhook_secret: str = ""
    publishing_provider: str = "post-upload"
    ai_base_url: str = "https://api.openai.com/v1"
    ai_api_key: str = ""
    ai_model: str = ""
    ai_image_model: str = ""
    ai_speech_model: str = ""
    ai_speech_voice: str = "alloy"
    ai_image_unit_cost_usd: float | None = Field(None, ge=0)
    ai_speech_cost_per_million_chars: float | None = Field(None, ge=0)
    ai_input_cost_per_million: float = 1.0
    ai_output_cost_per_million: float = 4.0
    ai_max_output_tokens: int = 2500
    allow_private_inference: bool = False
    ai_monthly_cost_ceiling_cents: int = 600
    monthly_credits: int = 600
    monthly_publications: int = 120
    monthly_x_publications: int = 5
    max_accounts: int = 5
    subscription_price_cents: int = 2900
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_id: str = ""
    stripe_credit_price_id: str = ""
    addon_credits: int = 100
    stripe_base_url: str = "https://api.stripe.com/v1"
    stripe_live_mode: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    smtp_allow_insecure: bool = False
    worker_lease_seconds: int = Field(300, ge=30)
    worker_poll_seconds: int = Field(5, ge=1, le=60)
    worker_maintenance_seconds: int = Field(30, ge=1, le=120)
    provider_read_timeout_seconds: float = Field(10, gt=0, le=30)
    worker_max_attempts: int = 3
    job_timeout_seconds: int = Field(240, ge=1)
    global_pause: bool = False
    webhook_max_age_seconds: int = 172800
    oauth_client_ids: list[str] = Field(default_factory=lambda: ["steward", "growthos-cli"])

    @model_validator(mode="after")
    def production_guards(self):
        if self.worker_lease_seconds < self.job_timeout_seconds + 30:
            raise ValueError("Worker lease must exceed the job timeout by at least 30 seconds")
        for address in self.trusted_proxy_ips:
            try:
                network = ip_network(address, strict=False)
            except ValueError:
                raise ValueError("Trusted proxies must be explicit IP addresses or CIDR ranges") from None
            if network.prefixlen == 0:
                raise ValueError("Trusted proxies must not trust every address")
        if self.environment == "production":
            if len(self.auth_secret) < 32 or self.auth_secret.startswith("development"):
                raise ValueError(
                    "Production requires a random GROWTHOS_AUTH_SECRET of at least 32 characters"
                )
            if not self.encryption_key:
                raise ValueError("Production requires GROWTHOS_ENCRYPTION_KEY")
            if not self.database_url.startswith("postgresql"):
                raise ValueError("Production requires PostgreSQL")
            if not self.public_base_url.startswith("https://"):
                raise ValueError("Production public_base_url must use HTTPS")
            if "*" in self.allowed_hosts or "*" in self.allowed_origins:
                raise ValueError("Production hosts/origins must be explicit")
        return self
