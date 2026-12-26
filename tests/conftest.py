import pytest

from jobagent.settings import Settings


@pytest.fixture
def make_settings(monkeypatch, tmp_path):
    """Build offline Settings. Aliased fields (database url, API key) come from env vars."""
    monkeypatch.setenv("JOBAGENT_DATABASE_URL", "sqlite://")
    monkeypatch.setenv("JOBAGENT_GOOGLE_API_KEY", "test-key")

    def build(**overrides) -> Settings:
        values = {
            "output_dir": str(tmp_path / "out"),
            "gemini_min_interval_seconds": 0,
            **overrides,
        }
        return Settings(_env_file=None, **values)

    return build
