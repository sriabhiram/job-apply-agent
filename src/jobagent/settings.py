import math
from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _psycopg_url(url: str | None) -> str | None:
    """Neon hands out plain postgresql:// URLs. SQLAlchemy would pick psycopg2 for those."""
    if url is None:
        return None
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseSettings):
    """Runtime configuration.

    Values come from JOBAGENT_* environment variables, `app.env`, `.env`, or `.env.local`.
    The Neon CLI (`neon init` / `neon deploy`) writes its un-prefixed variables
    (DATABASE_URL, AWS_*, NEON_AUTH_*) to `.env.local`, so those names are accepted too.
    JOBAGENT_* wins.
    """

    model_config = SettingsConfigDict(
        env_prefix="JOBAGENT_",
        env_file=("app.env", ".env", ".env.local"),  # later files win
        extra="ignore",
    )

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:pass@host/db?sslmode=require
    # Neon's pooled (-pooler) URL; used for normal app queries.
    database_url: str = Field(
        validation_alias=AliasChoices("JOBAGENT_DATABASE_URL", "DATABASE_URL")
    )
    # Neon's direct (non-pooled) URL; used for Alembic migrations (session-level features).
    database_url_unpooled: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JOBAGENT_DATABASE_URL_UNPOOLED", "DATABASE_URL_UNPOOLED"),
    )

    # Neon Auth (Managed Better Auth), for the dashboard login.
    neon_auth_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JOBAGENT_NEON_AUTH_BASE_URL", "NEON_AUTH_BASE_URL"),
    )
    neon_auth_jwks_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JOBAGENT_NEON_AUTH_JWKS_URL", "NEON_AUTH_JWKS_URL"),
    )

    # Neon Object Storage (S3-compatible), for tailored resumes, cover letters, screenshots.
    s3_endpoint_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JOBAGENT_S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"),
    )
    s3_region: str | None = Field(
        default=None, validation_alias=AliasChoices("JOBAGENT_S3_REGION", "AWS_REGION")
    )
    s3_access_key_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JOBAGENT_S3_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID"),
    )
    s3_secret_access_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JOBAGENT_S3_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY"),
    )
    # Bucket declared in neon.ts.
    s3_bucket: str = Field(
        default="uploads", validation_alias=AliasChoices("JOBAGENT_S3_BUCKET", "S3_BUCKET")
    )

    # Gemini (browser-use and the evaluate/tailor steps both use it).
    google_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "JOBAGENT_GOOGLE_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"
        ),
    )
    # Flash-Lite has the roomiest free tier (about 500 requests/day, 15/min at the time of writing).
    gemini_model: str = "gemini-3.5-flash-lite"
    # Minimum seconds between Gemini calls from evaluate/tailor (5s = 12 requests per minute).
    gemini_min_interval_seconds: float = 5.0
    # Ordered chain of PINNED Gemini model versions. When one is overloaded (429, 500, 502, 503,
    # 504 or a transport error) the next is tried; each model has its own free-tier quota.
    # `-latest` aliases are rejected.
    gemini_models: str = "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite"
    # Seconds to wait between retries of the same model after a 429, 500, 502, 503,
    # 504 or a transport error.
    llm_backoff_seconds: str = "5,15,30"
    # Hard cap on Gemini attempts per process run (every attempt counts).
    llm_budget_per_run: int = Field(default=60, ge=1)
    # Max tailored resume/cover-letter kits built per daily run. 0 builds none: kits are then
    # built on demand with the dashboard's Tailor button.
    daily_kit_cap: int = Field(default=10, ge=0)
    # Kits not acted on for this many days are deleted and their jobs marked expired.
    kit_max_age_days: int = Field(default=14, ge=1)
    # Gemini calls per UTC day for the dashboard's Tailor button.
    web_tailor_daily_budget: int = Field(default=20, ge=1)
    # Where the dashboard writes the logs of the runs it starts.
    run_log_dir: str = "logs"

    # Candidate profile + preferences (YAML) and where tailored files are written.
    profile_file: str = "profile.yaml"
    output_dir: str = "output"

    gmail_credentials_file: str = "secrets/gmail_credentials.json"
    gmail_token_file: str = "secrets/gmail_token.json"
    # Gmail label that a Gmail filter applies to every job-alert email.
    gmail_label: str = "job-alerts"
    # How far back to look on the very first run (days).
    first_run_lookback_days: int = 3
    # Minimum seconds between LinkedIn guest requests.
    linkedin_min_interval_seconds: float = 6.0

    @field_validator("database_url", "database_url_unpooled")
    @classmethod
    def _use_psycopg(cls, value: str | None) -> str | None:
        return _psycopg_url(value)

    @field_validator("gemini_models")
    @classmethod
    def _pinned_models_only(cls, value: str) -> str:
        names = _split_csv(value)
        if not names:
            raise ValueError("JOBAGENT_GEMINI_MODELS must list at least one model")
        if any("latest" in name.lower() for name in names):
            raise ValueError("use pinned Gemini model versions, not -latest aliases")
        return value

    @field_validator("llm_backoff_seconds")
    @classmethod
    def _non_negative_backoffs(cls, value: str) -> str:
        for item in _split_csv(value):
            seconds = float(item)  # ValueError for a non-number
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError("JOBAGENT_LLM_BACKOFF_SECONDS entries must be 0 or more")
        return value

    @property
    def model_chain(self) -> list[str]:
        return _split_csv(self.gemini_models)

    @property
    def backoffs(self) -> list[float]:
        return [float(x) for x in _split_csv(self.llm_backoff_seconds)]

    @property
    def migration_database_url(self) -> str:
        return self.database_url_unpooled or self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
