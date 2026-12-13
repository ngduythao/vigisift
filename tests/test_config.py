from pathlib import Path

import pytest
from pydantic import ValidationError

from vigisift.config import DEV_MONITOR_TOKEN, Settings


def test_an_empty_value_from_compose_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """compose passes `${VAR:-}` as "" when VAR isn't set. Taken literally, "" as the public
    origin would refuse every write and WebSocket, and "" isn't a number or JSON at all."""
    for name in (
        "PUBLIC_ORIGIN",
        "MQTT_CA_FILE",
        "FRIGATE_CA_FILE",
        "BOX_MODEL_PATH",
        "RETENTION_DAYS",
        "FRIGATE_CREDENTIALS",
        "MQTT_PASSWORD",
        "ANTHROPIC_API_KEY",
        "MONITOR_TOKEN",
    ):
        monkeypatch.setenv(name, "")

    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://x")

    assert settings.public_origin is None
    assert settings.mqtt_ca_file is None
    assert settings.frigate_ca_file is None
    assert settings.box_model_path is None
    assert settings.retention_days == 90
    assert settings.frigate_credentials == {}
    assert settings.mqtt_password == "vigisift"
    assert settings.anthropic_api_key is None
    assert settings.monitor_token is None


def test_the_anthropic_key_can_live_in_the_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to crash startup there ("extra inputs are not permitted")."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "DATABASE_URL=postgresql+asyncpg://x\nANTHROPIC_API_KEY=sk-test\n"
        # compose's own variables share the file: not settings, and not errors.
        "POSTGRES_PASSWORD=x\nVALKEY_PASSWORD=y\nFORWARDED_ALLOW_IPS=*\n"
        "TELEGRAM_BOT_TOKEN=1:t\nTELEGRAM_CHAT_ID=42\n"
    )

    settings = Settings(_env_file=env)

    assert settings.anthropic_api_key is not None
    assert settings.anthropic_api_key.get_secret_value() == "sk-test"


@pytest.mark.parametrize(
    ("mqtt_host", "public_origin"),
    [
        ("mqtt.example.com", None),
        ("8.8.8.8", None),
        ("mosquitto", "https://vigisift.example.com"),
    ],
)
def test_the_dev_mqtt_password_is_refused_in_a_real_deployment(
    mqtt_host: str, public_origin: str | None
) -> None:
    with pytest.raises(ValidationError, match="development password"):
        Settings(
            _env_file=None,
            database_url="postgresql+asyncpg://x",
            mqtt_host=mqtt_host,
            public_origin=public_origin,
        )


@pytest.mark.parametrize(
    ("mqtt_host", "public_origin"),
    [
        ("127.0.0.1", None),
        ("mosquitto", None),
        # The dev TLS recipe in docs/04-deploy.md.
        ("mosquitto", "https://localhost:8443"),
        ("host.docker.internal", None),
        ("0:0:0:0:0:0:0:1", None),
        ("192.168.1.5", "http://my-mac:8000"),
        ("mosquitto", "https://vigisift.localhost"),
        ("broker.tail1234.ts.net", None),
    ],
)
def test_the_dev_mqtt_password_is_fine_in_development(
    mqtt_host: str, public_origin: str | None
) -> None:
    Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://x",
        mqtt_host=mqtt_host,
        mqtt_tls=True,
        public_origin=public_origin,
    )


def test_a_real_deployment_with_its_own_password_starts() -> None:
    Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://x",
        mqtt_host="mqtt.example.com",
        mqtt_password="a long new password",
    )


def test_the_dev_monitor_token_is_refused_in_a_real_deployment() -> None:
    with pytest.raises(ValidationError, match="MONITOR_TOKEN"):
        Settings(
            _env_file=None,
            database_url="postgresql+asyncpg://x",
            mqtt_host="mqtt.example.com",
            mqtt_password="a long new password",
            monitor_token=DEV_MONITOR_TOKEN,
        )


def test_the_dev_monitor_token_is_fine_in_development() -> None:
    Settings(_env_file=None, database_url="postgresql+asyncpg://x", monitor_token=DEV_MONITOR_TOKEN)
