from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. All values come from JOBAGENT_* environment variables or .env."""

    model_config = SettingsConfigDict(env_prefix="JOBAGENT_", env_file=".env", extra="ignore")

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:pass@host/db?sslmode=require
    database_url: str

    gmail_credentials_file: str = "secrets/gmail_credentials.json"
    gmail_token_file: str = "secrets/gmail_token.json"
    # Gmail label that a Gmail filter applies to every job-alert email.
    gmail_label: str = "job-alerts"
    # How far back to look on the very first run (days).
    first_run_lookback_days: int = 3
    # Minimum seconds between LinkedIn guest requests.
    linkedin_min_interval_seconds: float = 6.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
