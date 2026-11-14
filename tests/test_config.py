"""Settings: where secrets may come from, and what production refuses."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from coworkers.config import Settings


def settings(**values: Any) -> Settings:
    """Settings from these values only, whatever this machine has in its files."""
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


PRODUCTION = {
    "environment": "production",
    "cookie_secure": True,
    "console_url": "https://coworkers.foo.example",
    "oidc_issuer": "https://sso.foo.example/realms/foo",
    "database_url": "postgresql://coworkers:s3cret@db.internal/coworkers",
}


@pytest.mark.safety(
    "CFG-01",
    "A process starts without a secret it needs and falls back to a guessable value",
    "A missing secret is an error naming it; there are no default secrets",
)
def test_a_missing_secret_is_an_error_not_a_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        settings().secret("session_secret")
    assert settings(session_secret="x").secret("session_secret") == "x"


@pytest.mark.safety(
    "CFG-02",
    "A secret ends up in a log line, a traceback or an error page",
    "Secrets are masked wherever the settings are printed",
)
def test_secrets_do_not_show_when_settings_are_printed() -> None:
    printed = repr(settings(service_secret="hunter2", database_url="postgresql://u:pw123@h/d"))
    assert "hunter2" not in printed and "pw123" not in printed


def test_a_secret_can_be_mounted_as_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """How Docker and Kubernetes deliver secrets: one file per secret, named after it."""
    monkeypatch.delenv("ACTION_SECRET", raising=False)
    (tmp_path / "action_secret").write_text("from-a-file")
    mounted = Settings(_env_file=None, _secrets_dir=tmp_path)  # type: ignore[call-arg]
    assert mounted.secret("action_secret") == "from-a-file"


@pytest.mark.safety(
    "CFG-03",
    "A laptop configuration is deployed to production: plain HTTP, default password, "
    "stand-in model",
    "With ENVIRONMENT=production the settings are refused at start, naming each problem",
)
@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"cookie_secure": False}, "COOKIE_SECURE"),
        ({"console_url": "http://coworkers.foo.example"}, "CONSOLE_URL"),
        ({"oidc_issuer": "http://sso.foo.example/realms/foo"}, "OIDC_ISSUER"),
        (
            {"database_url": "postgresql://coworkers:coworkers@localhost:5433/coworkers"},
            "DATABASE_URL",
        ),
        ({"model_default": "scripted"}, "MODEL_DEFAULT"),
    ],
)
def test_production_refuses_a_development_configuration(
    change: dict[str, Any], problem: str
) -> None:
    assert settings(**PRODUCTION).environment == "production"
    with pytest.raises(ValidationError, match=problem):
        settings(**{**PRODUCTION, **change})
