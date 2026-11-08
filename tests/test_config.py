import pytest

from bartimaeus.config import ConfigError, load_settings, websocket_url


@pytest.mark.parametrize(
    ("ha_url", "expected"),
    [
        ("http://homeassistant.local:8123", "ws://homeassistant.local:8123/api/websocket"),
        ("https://casa.example.org/", "wss://casa.example.org/api/websocket"),
        ("http://192.168.1.10:8123/api/websocket", "ws://192.168.1.10:8123/api/websocket"),
        ("ws://ha:8123", "ws://ha:8123/api/websocket"),
    ],
)
def test_websocket_url(ha_url: str, expected: str) -> None:
    assert websocket_url(ha_url) == expected


@pytest.mark.parametrize("ha_url", ["homeassistant.local:8123", "ftp://ha", "http://"])
def test_websocket_url_invalid(ha_url: str) -> None:
    with pytest.raises(ConfigError):
        websocket_url(ha_url)


def test_load_settings_defaults_to_assist_exposure() -> None:
    settings = load_settings({"HA_URL": "http://ha:8123", "HA_TOKEN": "abc"})
    assert settings.exposure == "assist"
    assert settings.ha_websocket_url == "ws://ha:8123/api/websocket"


def test_load_settings_reports_missing_variables() -> None:
    with pytest.raises(ConfigError, match="HA_TOKEN"):
        load_settings({"HA_URL": "http://ha:8123"})


def test_load_settings_rejects_unknown_exposure() -> None:
    with pytest.raises(ConfigError, match="BARTIMAEUS_EXPOSURE"):
        load_settings({"HA_URL": "http://ha:8123", "HA_TOKEN": "abc", "BARTIMAEUS_EXPOSURE": "x"})
