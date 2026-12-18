"""Runtime configuration with safe development defaults."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    environment: Literal["development", "test", "staging", "production"] = "development"
    api_prefix: str = "/v1"
    database_url: str = "sqlite+aiosqlite:///./fringepay.db"
    sandbox_webhook_secret: str | None = None
    webhook_secret_encryption_key: str | None = None
    webhook_tolerance_seconds: int = 300
    operator_api_token: str | None = Field(default=None, min_length=32)
    operator_api_tokens: dict[str, str] = Field(default_factory=dict)
    pii_encryption_key: str | None = None
    default_provider: str = "sandbox"
    daraja_environment: str = "sandbox"
    daraja_consumer_key: str | None = None
    daraja_consumer_secret: str | None = None
    daraja_shortcode: str | None = None
    daraja_passkey: str | None = None
    daraja_callback_url: str | None = None
    daraja_callback_secret: str | None = None
    daraja_transaction_type: str = "CustomerPayBillOnline"

    @field_validator("operator_api_tokens")
    @classmethod
    def validate_operator_api_tokens(cls, value: dict[str, str]) -> dict[str, str]:
        """Require named operator identities and high-entropy individual tokens."""
        for operator_id, token in value.items():
            if not operator_id or len(operator_id) > 64 or not all(
                char.isalnum() or char in "._@-" for char in operator_id
            ):
                raise ValueError(
                    "operator IDs may contain only letters, digits, . _ @ -"
                )
            if len(token) < 32:
                raise ValueError(
                    "each operator API token must be at least 32 characters"
                )
        if len(set(value.values())) != len(value):
            raise ValueError("operator API tokens must be unique per operator")
        return value

    model_config = SettingsConfigDict(
        env_prefix="FRINGEPAY_",
        env_file=".env",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
