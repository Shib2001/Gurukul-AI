from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_ENV: str = "development"
    AI_SERVICE_AUTH_KEY: SecretStr = SecretStr("")
    AI_PROVIDER: Literal["fake", "openrouter"] = "fake"
    OPENROUTER_API_KEY: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("OPENROUTER_API_KEY", "OPEN_ROUTER"),
    )
    OPENROUTER_TTS_API_KEY: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "OPEN_ROUTER_VOICE",
            "OPENROUTER_TTS_API_KEY",
        ),
    )
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_MODEL: str = "openai/gpt-4o-mini"
    OPENROUTER_TTS_MODEL: str = "fish-audio/s3-pro:free"
    EMBEDDING_PROVIDER: Literal["openrouter"] = "openrouter"
    OPENROUTER_EMBEDDING_MODEL: str = "openai/text-embedding-3-small"
    MATHS_PDF_PATH: Path = Path("Maths.pdf")
    SCIENCE_PDF_PATH: Path = Path("Science.pdf")
    ENGLISH_PDF_PATH: Path = Path("English.pdf")
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: SecretStr = SecretStr("")
    QDRANT_COLLECTION_NAME: str = Field(
        default="gurukul_maths_lessons",
        min_length=1,
        max_length=100,
        pattern=r"^[a-zA-Z0-9_-]+$",
    )
    SCIENCE_QDRANT_COLLECTION_NAME: str = Field(
        default="gurukul_science_lessons",
        min_length=1,
        max_length=100,
        pattern=r"^[a-zA-Z0-9_-]+$",
    )
    ENGLISH_QDRANT_COLLECTION_NAME: str = Field(
        default="gurukul_english_lessons",
        min_length=1,
        max_length=100,
        pattern=r"^[a-zA-Z0-9_-]+$",
    )
    REDIS_URL: str = "redis://localhost:6379/1"
    AI_IDEMPOTENCY_TTL_SECONDS: int = Field(default=86_400, ge=60, le=604_800)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
