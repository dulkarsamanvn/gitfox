"""Validated settings loaded from the environment and backend/.env."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AnyHttpUrl,
    Field,
    IPvAnyNetwork,
    PostgresDsn,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = Field(default="GitFox AI Code Reviewer", min_length=1)
    cors_origins: Annotated[list[AnyHttpUrl], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    database_url: PostgresDsn | None = Field(default=None, repr=False)
    github_token: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    openai_model: str | None = None
    llm_provider: Literal["openai", "anthropic", "gemini"] = "openai"
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str | None = None
    gemini_api_key: SecretStr | None = None
    gemini_model: str | None = None
    max_review_files: int = Field(default=10, ge=1, le=300)
    max_patch_chars: int = Field(default=20_000, ge=1, le=200_000)
    max_file_patch_chars: int = Field(default=10_000, ge=1, le=100_000)
    llm_max_output_tokens: int = Field(default=16_000, ge=1_024, le=64_000)
    llm_timeout_seconds: float = Field(default=180, ge=10, le=600)
    llm_max_retries: int = Field(default=1, ge=0, le=3)
    llm_retry_max_wait_seconds: float = Field(default=30, ge=1, le=300)
    max_concurrent_reviews: int = Field(default=2, ge=1, le=10)
    allow_remote_reviews: bool = False
    # Extra client networks treated like loopback by the local-only checks, e.g. the
    # Docker network whose gateway carries requests from the host's browser.
    trusted_local_networks: Annotated[list[IPvAnyNetwork], NoDecode] = Field(default_factory=list)
    # Where saved LLM settings (including API keys) are stored; default backend/.llm-settings.json.
    llm_settings_file: Path | None = None
    review_rate_limit_per_hour: int = Field(default=20, ge=1, le=1_000)
    llm_max_input_tokens: int = Field(default=16_000, ge=1_000, le=1_000_000)

    @field_validator("trusted_local_networks", mode="before")
    @classmethod
    def split_networks(cls, value: str | list[str]) -> str | list[str]:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("trusted_local_networks")
    @classmethod
    def validate_networks(cls, networks: list) -> list:
        for network in networks:
            minimum_prefix = 8 if network.version == 4 else 48
            if not network.is_private or network.prefixlen < minimum_prefix:
                raise ValueError(
                    "TRUSTED_LOCAL_NETWORKS must list private networks no larger than "
                    "/8 (IPv4) or /48 (IPv6)"
                )
        return networks

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_origins(cls, value: str | list[str]) -> str | list[str]:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("cors_origins")
    @classmethod
    def validate_origins(cls, origins: list[AnyHttpUrl]) -> list[AnyHttpUrl]:
        for origin in origins:
            if (
                "*" in str(origin)
                or origin.username is not None
                or origin.password is not None
                or origin.path not in (None, "/")
                or origin.query is not None
                or origin.fragment is not None
            ):
                raise ValueError(
                    "CORS_ORIGINS must contain HTTP(S) origins without wildcards, "
                    "credentials, paths, queries, or fragments"
                )
        return origins

    @model_validator(mode="after")
    def patch_limit_fits_token_budget(self) -> Self:
        # Selected patches alone, at 3 characters per token, must leave room for
        # the prompt and schema (about 2,000 tokens); otherwise large reviews would
        # be fetched from GitHub only to be refused before the model call.
        if self.max_patch_chars / 3 + 2_000 > self.llm_max_input_tokens:
            raise ValueError(
                "MAX_PATCH_CHARS does not fit LLM_MAX_INPUT_TOKENS; lower MAX_PATCH_CHARS "
                "or raise LLM_MAX_INPUT_TOKENS to at least MAX_PATCH_CHARS / 3 + 2000"
            )
        return self

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: PostgresDsn | None) -> PostgresDsn | None:
        if value is not None:
            if value.scheme not in {"postgres", "postgresql", "postgresql+psycopg"}:
                raise ValueError("DATABASE_URL must use PostgreSQL with the psycopg driver")
            if len(value.hosts()) != 1:
                raise ValueError("DATABASE_URL must specify a single database host")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
