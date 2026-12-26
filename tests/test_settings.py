import pytest
from pydantic import ValidationError

from jobagent.settings import Settings


def test_settings_reads_prefixed_env(monkeypatch):
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    settings = Settings(_env_file=None)
    assert settings.database_url == "sqlite://"
    assert settings.gmail_label == "job-alerts"
    assert settings.first_run_lookback_days == 3


def test_settings_accepts_neon_env_names(monkeypatch):
    monkeypatch.delenv("JOBAGENT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@host-pooler/db?sslmode=require")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "postgresql://u:p@host/db?sslmode=require")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://s3.example")
    settings = Settings(_env_file=None)
    assert settings.database_url == "postgresql+psycopg://u:p@host-pooler/db?sslmode=require"
    assert settings.migration_database_url == "postgresql+psycopg://u:p@host/db?sslmode=require"
    assert settings.s3_endpoint_url == "https://s3.example"
    assert settings.s3_bucket == "uploads"


def test_settings_accepts_google_or_gemini_key_names(monkeypatch):
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
    assert Settings(_env_file=None).google_api_key == "g-key"
    monkeypatch.delenv("GOOGLE_API_KEY")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    assert Settings(_env_file=None).google_api_key == "gem-key"


def test_settings_reads_app_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env = tmp_path / "app.env"
    env.write_text("DATABASE_URL=sqlite://\nGOOGLE_API_KEY=from-file\n")
    assert Settings(_env_file=str(env)).google_api_key == "from-file"


def test_model_chain_and_backoffs_are_parsed(make_settings):
    s = make_settings(gemini_models="a, b ,", llm_backoff_seconds="1, 2.5")
    assert s.model_chain == ["a", "b"]
    assert s.backoffs == [1.0, 2.5]


def test_latest_alias_is_rejected(make_settings):
    with pytest.raises(ValidationError):
        make_settings(gemini_models="gemini-flash-lite-latest")


def test_latest_alias_is_rejected_in_any_case(make_settings):
    with pytest.raises(ValidationError):
        make_settings(gemini_models="gemini-flash-LATEST")


@pytest.mark.parametrize("value", ["5,x", "-1", "5,-1", "nan", "inf"])
def test_bad_backoffs_are_rejected(make_settings, value):
    with pytest.raises(ValidationError):
        make_settings(llm_backoff_seconds=value)


def test_non_positive_budget_is_rejected(make_settings):
    with pytest.raises(ValidationError):
        make_settings(llm_budget_per_run=0)


def test_default_models_are_pinned_and_current(make_settings):
    s = make_settings()
    assert s.model_chain == ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]
    assert s.gemini_model == "gemini-3.5-flash-lite"


@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_daily_kit_cap_is_rejected(make_settings, value):
    with pytest.raises(ValidationError):
        make_settings(daily_kit_cap=value)
