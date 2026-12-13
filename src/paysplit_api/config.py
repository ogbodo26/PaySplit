from functools import lru_cache
from typing import Literal

from pydantic import PostgresDsn, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: PostgresDsn = "postgresql+psycopg://paysplit:paysplit@localhost:5432/paysplit"
    app_env: str = "development"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_starttls: bool = False
    smtp_use_ssl: bool = False
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    email_from_address: str = "noreply@paysplit.local"
    render_external_url: str | None = None
    frontend_base_url: str = "http://localhost:3000"
    rate_limit_secret: SecretStr = SecretStr("local-development-only-rate-limit-secret")
    dojah_base_url: Literal["https://sandbox.dojah.io", "https://api.dojah.io"] = (
        "https://sandbox.dojah.io"
    )
    dojah_app_id: str | None = None
    dojah_secret_key: SecretStr | None = None
    dojah_webhook_secret: SecretStr | None = None
    dojah_widget_id: str | None = None
    paystack_secret_key: SecretStr | None = None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
    )

    @property
    def public_api_base_url(self) -> str:
        return (self.render_external_url or "http://localhost:8000").rstrip("/")

    @model_validator(mode="after")
    def validate_smtp_security(self) -> "Settings":
        if self.smtp_starttls and self.smtp_use_ssl:
            raise ValueError("Configure either SMTP STARTTLS or SMTP SSL, not both")
        if bool(self.smtp_username) != bool(self.smtp_password):
            raise ValueError("Configure both SMTP username and password, or neither")
        if self.app_env != "development" and not (self.smtp_starttls or self.smtp_use_ssl):
            raise ValueError("SMTP TLS is required outside development")
        rate_limit_secret = self.rate_limit_secret.get_secret_value()
        if self.app_env != "development" and (
            rate_limit_secret == "local-development-only-rate-limit-secret"
            or len(rate_limit_secret) < 32
        ):
            raise ValueError("Production requires a unique rate-limit secret of at least 32 chars")
        if self.app_env != "development" and not self.frontend_base_url.startswith("https://"):
            raise ValueError("Production frontend base URL must use HTTPS")
        if self.app_env != "development" and not self.public_api_base_url.startswith("https://"):
            raise ValueError("Production API URL must be provided by the host and use HTTPS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
