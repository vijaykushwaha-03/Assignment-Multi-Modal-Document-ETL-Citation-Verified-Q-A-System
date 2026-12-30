from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .llm.providers import detect

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Read from the environment, then .env. A missing required value stops startup."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_ignore_empty=True, hide_input_in_errors=True)

    database_url: str

    # AI services. One key is enough. Each key that is set adds a service (see llm/providers.py).
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-6.2-sol"
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-opus-5-6"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    # Any other service with an OpenAI-compatible API, and an optional second one.
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_fallback_base_url: str | None = None  # without its own address and key, the fallback uses the main ones
    llm_fallback_api_key: SecretStr | None = None
    llm_fallback_model: str | None = None
    llm_order: str = ""  # for example "claude,openai": these are tried first, the others after them

    # Limits for each key, shared by all processes. 0 means no limit.
    llm_max_rpm: int = Field(10, gt=0)
    llm_max_tpm: int = Field(60_000, ge=0)
    llm_max_tokens_per_day: int = Field(0, ge=0)
    llm_max_concurrency: int = Field(2, gt=0)
    llm_reserved_interactive_rpm: int = Field(4, ge=0)

    embedding_model: str = "BAAI/bge-small-en-v1.5"
    storage_dir: Path = ROOT / "data" / "storage"
    model_cache_dir: Path = ROOT / "data" / "models"
    max_upload_mb: int = Field(100, gt=0)
    max_pages: int = Field(500, gt=0)

    @model_validator(mode="after")
    def _has_ai_service(self):
        if not detect(self):
            raise ValueError("No AI key found. Add OPENAI_API_KEY, ANTHROPIC_API_KEY or GEMINI_API_KEY to .env,"
                             " or LLM_API_KEY together with LLM_BASE_URL and LLM_MODEL")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()