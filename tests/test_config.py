import pytest
from pydantic import ValidationError

from vigisift.config import Settings


def test_an_empty_value_from_compose_counts_as_unset() -> None:
    """compose passes `${PUBLIC_ORIGIN:-}` as "" when unset. Taken literally, "" as the public
    origin would refuse every write and WebSocket."""
    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://x",
        public_origin="",
        mqtt_ca_file="",
        frigate_ca_file="",
    )

    assert settings.public_origin is None
    assert settings.mqtt_ca_file is None
    assert settings.frigate_ca_file is None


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
        # The README's dev TLS recipe.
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
