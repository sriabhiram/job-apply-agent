from jobagent.settings import Settings


def test_settings_reads_prefixed_env(monkeypatch):
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    settings = Settings(_env_file=None)
    assert settings.database_url == "sqlite://"
    assert settings.gmail_label == "job-alerts"
    assert settings.first_run_lookback_days == 3
