import os
from pathlib import Path

import pytest

from bartimaeus.config import ConfigError, Settings, load_settings, websocket_url


@pytest.mark.parametrize(
    ("ha_url", "expected"),
    [
        ("http://homeassistant.local:8123", "ws://homeassistant.local:8123/api/websocket"),
        ("https://home.example.org/", "wss://home.example.org/api/websocket"),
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
    assert settings.language is None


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


def test_audit_log_location() -> None:
    assert load_settings({"XDG_STATE_HOME": "/state"}).audit_path == Path(
        "/state/bartimaeus/audit.jsonl"
    )
    default = load_settings({}).audit_path
    assert default == Path.home() / ".local/state/bartimaeus/audit.jsonl"
    custom = load_settings({"BARTIMAEUS_AUDIT_LOG": "~/a.jsonl"}).audit_path
    assert custom == Path.home() / "a.jsonl"
    for off in ("no", "off", "OFF"):
        assert load_settings({"BARTIMAEUS_AUDIT_LOG": off}).audit_path is None


@pytest.mark.parametrize("value", ["it", "en", "en-GB", " it "])
def test_language_can_be_chosen(value: str) -> None:
    assert load_settings({"BARTIMAEUS_LANGUAGE": value}).language == value.strip()


@pytest.mark.parametrize("value", ["", "  "])
def test_without_a_language_the_house_decides(value: str) -> None:
    assert load_settings({"BARTIMAEUS_LANGUAGE": value}).language is None


def test_unsupported_language_is_rejected() -> None:
    with pytest.raises(ConfigError, match=r"BARTIMAEUS_LANGUAGE: .*'pt'.*available: en, it"):
        load_settings({"BARTIMAEUS_LANGUAGE": "pt"})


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


@pytest.fixture
def two_houses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A .env for the real house; the process environment is an empty dictionary."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {})
    (tmp_path / ".env").write_text(
        "HA_URL=http://home:8123\nHA_TOKEN=real\nBARTIMAEUS_MODEL=claude-haiku-5-5\n"
    )
    return tmp_path


def test_bartimaeus_env_points_to_another_house(two_houses: Path) -> None:
    (two_houses / ".env.sandbox").write_text("HA_URL=http://127.0.0.1:8123\nHA_TOKEN=sandbox\n")
    os.environ["BARTIMAEUS_ENV"] = ".env.sandbox"

    settings = load_settings()
    assert (settings.ha_url, settings.ha_token) == ("http://127.0.0.1:8123", "sandbox")
    assert settings.model == "claude-haiku-5-5"  # the rest comes from .env


def test_without_bartimaeus_env_dotenv_is_used(two_houses: Path) -> None:
    settings = load_settings()
    assert (settings.ha_url, settings.ha_token) == ("http://home:8123", "real")


def test_bartimaeus_env_must_exist(two_houses: Path) -> None:
    os.environ["BARTIMAEUS_ENV"] = ".env.sandbox"
    with pytest.raises(ConfigError, match="that file does not exist"):
        load_settings()


@pytest.mark.parametrize(
    ("content", "missing"),
    [("HA_URL=http://127.0.0.1:8123\n", "HA_TOKEN"), ("HA_TOKEN=sandbox\n", "HA_URL")],
)
def test_bartimaeus_env_must_name_both_url_and_token(
    two_houses: Path, content: str, missing: str
) -> None:
    (two_houses / ".env.sandbox").write_text(content)
    os.environ["BARTIMAEUS_ENV"] = ".env.sandbox"
    with pytest.raises(ConfigError, match=f"{missing} missing in .env.sandbox"):
        load_settings()


def test_the_speech_hints_are_optional() -> None:
    assert load_settings({}).speech_hints is None
    assert load_settings({"BARTIMAEUS_SPEECH_HINTS": "  "}).speech_hints is None
    hints = "Yes, no, cancel. Kitchen light."
    assert load_settings({"BARTIMAEUS_SPEECH_HINTS": f" {hints} "}).speech_hints == hints


def test_the_secret_for_home_assistant() -> None:
    assert load_settings({}).secret is None
    secret = "s" * 24
    assert load_settings({"BARTIMAEUS_SECRET": f" {secret} "}).secret == secret
    with pytest.raises(ConfigError, match="BARTIMAEUS_SECRET is too short"):
        load_settings({"BARTIMAEUS_SECRET": "s" * 23})
    with pytest.raises(ConfigError, match=r"BARTIMAEUS_SECRET missing.*token_urlsafe"):
        Settings().require_secret()


def test_each_house_has_its_own_memory(tmp_path: Path) -> None:
    sandbox = load_settings({"HA_URL": "http://127.0.0.1:8123", "XDG_STATE_HOME": str(tmp_path)})
    home = load_settings({"HA_URL": "http://10.0.0.7:8123", "XDG_STATE_HOME": str(tmp_path)})

    assert sandbox.memory_path == tmp_path / "bartimaeus" / "memory-127-0-0-1-8123.json"
    assert home.memory_path == tmp_path / "bartimaeus" / "memory-10-0-0-7-8123.json"
    assert load_settings({}).memory_path is None
