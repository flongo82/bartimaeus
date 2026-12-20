"""What `bartimaeus setup` saves, and how the settings use it."""

import json
import stat
from pathlib import Path

import pytest

from bartimaeus import installation
from bartimaeus.config import ConfigError, load_settings
from bartimaeus.ha.auth import RefreshToken, StaticToken
from bartimaeus.installation import Installation, InstallationError
from bartimaeus.policy import PolicyConfigError, load_policy, with_users

SIGNED_IN = Installation(
    ha_url="http://ha.local:8123",
    ha_client_id="http://127.0.0.1:8766/",
    ha_refresh_token="refresh-1",
    claude_key="sk-ant-test",
    secret="s" * 32,
    roles={"user-1": "adult", "user-2": "teen"},
    serve_host="0.0.0.0",
    serve_port=8765,
    risks={"switch.relay_gate": "red"},
    declined=("alias:light.lamp_23", "local:pipeline-1"),
)


def test_nothing_saved_is_an_empty_installation(tmp_path: Path) -> None:
    assert installation.load(tmp_path / "missing") == Installation()


def test_saved_and_read_back(tmp_path: Path) -> None:
    installation.save(tmp_path, SIGNED_IN)
    assert installation.load(tmp_path) == SIGNED_IN


def test_secrets_stay_in_their_own_file_readable_only_by_the_user(tmp_path: Path) -> None:
    installation.save(tmp_path, SIGNED_IN)
    settings = (tmp_path / installation.SETTINGS_FILE).read_text()
    secrets = tmp_path / installation.SECRETS_FILE
    for secret in ("refresh-1", "sk-ant-test", "s" * 32):
        assert secret not in settings
        assert secret in secrets.read_text()
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    installation.save(tmp_path / "new", SIGNED_IN)
    assert stat.S_IMODE((tmp_path / "new").stat().st_mode) == 0o700


def test_a_damaged_file_says_to_run_setup_again(tmp_path: Path) -> None:
    (tmp_path / installation.SETTINGS_FILE).write_text("{ not json")
    with pytest.raises(InstallationError, match="bartimaeus setup"):
        installation.load(tmp_path)
    (tmp_path / installation.SETTINGS_FILE).write_text(json.dumps({"format": 99}))
    with pytest.raises(InstallationError, match="this version"):
        installation.load(tmp_path)
    (tmp_path / installation.SETTINGS_FILE).write_text(
        json.dumps({"format": 1, "roles": {"user-1": 3}})
    )
    with pytest.raises(InstallationError, match="roles"):
        installation.load(tmp_path)
    (tmp_path / installation.SETTINGS_FILE).write_text(
        json.dumps({"format": 1, "risks": {"switch.x": "purple"}})
    )
    with pytest.raises(InstallationError, match="risks"):
        installation.load(tmp_path)
    (tmp_path / installation.SETTINGS_FILE).write_text(
        json.dumps({"format": 1, "declined": [1, 2]})
    )
    with pytest.raises(InstallationError, match="declined"):
        installation.load(tmp_path)


async def test_the_settings_use_the_sign_in() -> None:
    settings = load_settings({}, saved=SIGNED_IN)
    url, source = settings.require_ha()
    assert url == "http://ha.local:8123"
    assert isinstance(source, RefreshToken)
    assert (source.client_id, source.refresh_token) == ("http://127.0.0.1:8766/", "refresh-1")
    assert settings.claude_key == "sk-ant-test"
    assert settings.secret == "s" * 32
    assert settings.roles == {"user-1": "adult", "user-2": "teen"}
    assert settings.risks == {"switch.relay_gate": "red"}


def test_the_policy_bartimaeus_uses_has_the_agreed_risks_and_roles() -> None:
    from bartimaeus.cli import _policy
    from bartimaeus.policy import Risk

    policy = _policy(load_settings({}, saved=SIGNED_IN))
    assert policy.entity_risk["switch.relay_gate"] is Risk.RED
    assert policy.user_role("user-2").name == "teen"


def test_the_environment_wins() -> None:
    env = {
        "HA_URL": "http://ha.local:8123",
        "HA_TOKEN": "hand-made",
        "ANTHROPIC_API_KEY": "from-env",
        "BARTIMAEUS_SECRET": "e" * 30,
    }
    settings = load_settings(env, saved=SIGNED_IN)
    assert settings.require_ha()[1] == StaticToken("hand-made")
    # The SDK finds the key in the environment by itself.
    assert settings.claude_key is None
    assert settings.secret == "e" * 30


def test_the_sign_in_never_goes_to_another_house() -> None:
    settings = load_settings({"HA_URL": "http://other:8123"}, saved=SIGNED_IN)
    with pytest.raises(ConfigError, match="HA_TOKEN"):
        settings.require_ha()


def test_nothing_set_up_says_to_run_setup() -> None:
    with pytest.raises(ConfigError, match="bartimaeus setup"):
        load_settings({}).require_ha()


def test_the_agreed_roles_join_the_policy() -> None:
    policy = with_users(load_policy(), {"user-1": "adult"})
    assert policy.user_role("user-1").name == "adult"
    assert policy.user_role("someone-else").name == policy.default_role
    with pytest.raises(PolicyConfigError, match="bartimaeus setup"):
        with_users(load_policy(), {"user-1": "wizard"})
