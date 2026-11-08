from pathlib import Path

import pytest

from bartimaeus.config import ConfigError, Settings, load_settings, websocket_url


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


def test_load_settings_defaults() -> None:
    settings = load_settings({"HA_URL": "http://ha:8123", "HA_TOKEN": "abc"})
    assert settings.exposure == "assist"
    assert settings.ha_websocket_url == "ws://ha:8123/api/websocket"
    assert settings.model == "claude-opus-5-5"
    assert settings.effort == "low"
    assert settings.policy_path is None


def test_load_settings_reads_agent_options() -> None:
    settings = load_settings(
        {
            "BARTIMAEUS_MODEL": "claude-haiku-5-5",
            "BARTIMAEUS_EFFORT": "Medium",
            "BARTIMAEUS_POLICY": "config/policy.toml",
        }
    )
    assert settings.model == "claude-haiku-5-5"
    assert settings.effort == "medium"
    assert settings.policy_path == Path("config/policy.toml")


def test_home_assistant_is_required_only_when_used() -> None:
    settings = load_settings({"HA_URL": "http://ha:8123"})
    with pytest.raises(ConfigError, match="HA_TOKEN"):
        settings.require_ha()
    with pytest.raises(ConfigError, match="HA_URL, HA_TOKEN"):
        Settings().require_ha()


@pytest.mark.parametrize(
    ("name", "value"), [("BARTIMAEUS_EXPOSURE", "x"), ("BARTIMAEUS_EFFORT", "turbo")]
)
def test_load_settings_rejects_unknown_values(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_settings({name: value})


def test_load_settings_rejects_invalid_url() -> None:
    with pytest.raises(ConfigError, match="HA_URL"):
        load_settings({"HA_URL": "homeassistant.local"})
