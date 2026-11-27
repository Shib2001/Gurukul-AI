from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: Literal["development", "test", "staging", "production"] = Field(
        default="development", validation_alias="APP_ENV"
    )
    ai_service_auth_key: SecretStr = Field(
        min_length=32, validation_alias="AI_SERVICE_AUTH_KEY"
    )
    ai_provider: Literal["fake", "openrouter"] = Field(
        default="fake", validation_alias="AI_PROVIDER"
    )
    embedding_provider: Literal["fake", "openrouter"] = Field(
        default="openrouter", validation_alias="EMBEDDING_PROVIDER"
    )
    openrouter_api_key: SecretStr | None = Field(
        default=None, validation_alias="OPENROUTER_API_KEY"
    )
    openrouter_base_url: AnyHttpUrl = Field(
        default="https://openrouter.ai/api/v1",
        validation_alias="OPENROUTER_BASE_URL",
    )
    openrouter_model: str | None = Field(
        default=None, validation_alias="OPENROUTER_MODEL"
    )
    openrouter_embedding_model: str = Field(
        default="openai/text-embedding-3-small",
        validation_alias="OPENROUTER_EMBEDDING_MODEL",
    )
    ai_request_timeout_seconds: float = Field(
        default=25.0,
        gt=0,
        le=60,
        validation_alias="AI_REQUEST_TIMEOUT_SECONDS",
    )
    redis_url: str | None = Field(default=None, validation_alias="REDIS_URL")
    maths_pdf_path: Path = Field(
        default=Path("Maths.pdf"), validation_alias="MATHS_PDF_PATH"
    )
    qdrant_url: AnyHttpUrl = Field(
        default="http://localhost:6333", validation_alias="QDRANT_URL"
    )
    qdrant_api_key: SecretStr | None = Field(
        default=None, validation_alias="QDRANT_API_KEY"
    )
    qdrant_collection_name: str = Field(
        default="gurukul_maths_lessons",
        min_length=1,
        max_length=100,
        pattern=r"^[a-zA-Z0-9_-]+$",
        validation_alias="QDRANT_COLLECTION_NAME",
    )
    idempotency_ttl_seconds: int = Field(
        default=86400, ge=60, le=604800, validation_alias="AI_IDEMPOTENCY_TTL_SECONDS"
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
    )

    @model_validator(mode="after")
    def validate_deployment_settings(self) -> "Settings":
        if self.ai_provider == "openrouter" or self.embedding_provider == "openrouter":
            if self.openrouter_api_key is None:
                raise ValueError(
                    "OPENROUTER_API_KEY is required for the configured OpenRouter service"
                )
        if self.ai_provider == "openrouter":
            if not self.openrouter_model:
                raise ValueError("OPENROUTER_MODEL is required for OpenRouter")

        if self.embedding_provider == "fake" and self.app_env == "production":
            raise ValueError("Production must use real embedding vectors")
        if self.app_env == "production":
            if self.ai_provider != "openrouter":
                raise ValueError(
                    "Production must use an explicitly configured AI provider"
                )
            if self.redis_url is None:
                raise ValueError("REDIS_URL is required in production for idempotency")

        return self
