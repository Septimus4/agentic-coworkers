"""Settings, read from the environment (and a local ``.env``)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://coworkers:coworkers@localhost:5433/coworkers"

    # Model: any OpenAI-compatible endpoint. No key -> the scripted model is used.
    openai_base_url: str | None = None
    openai_api_key: str | None = None
    model_default: str = "gpt-5.5"

    # Token service
    sts_issuer: str = "http://api:8000/sts"
    sts_key_file: Path = Path("deploy/.secrets/sts-key.json")

    # Foo Corp systems
    mattermost_url: str = "http://localhost:8065"
    gitea_url: str = "http://localhost:3000"
    redmine_url: str = "http://localhost:3080"
    bookstack_url: str = "http://localhost:6875"

    policy_dir: Path = Path("policies")

    # Run limits
    run_lease_seconds: int = 60
    run_max_steps: int = 12


@lru_cache
def get_settings() -> Settings:
    return Settings()
