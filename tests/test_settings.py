import pytest

from config import settings


@pytest.mark.parametrize("raw, expected", [
    ("postgres://u:p@host/db?sslmode=require", "postgresql+psycopg2://u:p@host/db?sslmode=require"),
    ("postgresql://u:p@host/db", "postgresql+psycopg2://u:p@host/db"),
    ("postgresql+psycopg2://u:p@host/db", "postgresql+psycopg2://u:p@host/db"),
    ("  sqlite:///local.db ", "sqlite:///local.db"),
])
def test_normalize_database_url(raw, expected):
    assert settings.normalize_database_url(raw) == expected


def test_sqlite_fallback_only_under_tests(monkeypatch):
    monkeypatch.setattr(settings, "get_secret", lambda name, default="": "")
    assert settings.resolve_database_url() == settings.SQLITE_TEST_URL

    monkeypatch.setattr(settings, "_running_under_tests", lambda: False)
    assert settings.resolve_database_url() == ""


def test_database_url_from_environment_is_normalized(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@neon.tech/db")
    assert settings.resolve_database_url() == "postgresql+psycopg2://u:p@neon.tech/db"


def test_gemini_defaults_and_manuals_dir():
    assert settings.GEMINI_TEMPERATURE == pytest.approx(0.1)
    assert settings.MANUALS_DIR.is_dir()
    assert settings.MANUALS_DIR == settings.BASE_DIR / "manuals"
