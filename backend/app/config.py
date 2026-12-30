from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Read from the environment, then .env. A missing required value stops startup."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    database_url: str
    llm_base_url: str
    llm_api_key: SecretStr
    llm_model: str
    llm_fallback_model: str | None = None
    # Set both to use another provider for the fallback. Otherwise it shares the main one.
    llm_fallback_base_url: str | None = None
    llm_fallback_api_key: SecretStr | None = None
    llm_max_rpm: int = Field(10, gt=0)
    llm_max_concurrency: int = Field(2, gt=0)
    llm_reserved_interactive_rpm: int = Field(4, ge=0)

    embedding_model: str = "BAAI/bge-small-en-v1.5"
    storage_dir: Path = ROOT / "data" / "storage"
    model_cache_dir: Path = ROOT / "data" / "models"
    max_upload_mb: int = Field(100, gt=0)
    max_pages: int = Field(500, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
