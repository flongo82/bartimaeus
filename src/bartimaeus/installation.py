"""What `bartimaeus setup` saves. Bartimaeus writes these files, nobody else.

Two files in the configuration folder (XDG_CONFIG_HOME/bartimaeus):
- settings.json, with what is not secret: Home Assistant's address, the
  sign-in's client ID, the role of each of the house's users, the devices the
  user said are more delicate than the policy thought, the fixes the user
  said no to, where `serve` listens;
- secrets.json, readable only by the user: Home Assistant's refresh token,
  the Claude key and the secret shared with the integration.

The settings in the environment and in a .env file (developers) come first:
these files fill in what they do not say.

Written atomically: an interrupted write leaves the old file whole.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

SETTINGS_FILE = "settings.json"
SECRETS_FILE = "secrets.json"
FORMAT = 1

# Which fields go into the secrets file.
SECRET_FIELDS = frozenset({"ha_refresh_token", "claude_key", "secret"})
RISK_LABELS = frozenset({"green", "yellow", "red"})


class InstallationError(Exception):
    """The saved settings cannot be read."""


@dataclass(frozen=True)
class Installation:
    """Everything `bartimaeus setup` found out or was told."""

    ha_url: str | None = None
    # The address Bartimaeus signed in to Home Assistant with (see ha.auth).
    ha_client_id: str | None = None
    ha_refresh_token: str | None = None
    claude_key: str | None = None
    # Shared with Home Assistant's Bartimaeus integration.
    secret: str | None = None
    # Home Assistant user ID -> role in the policy.
    roles: Mapping[str, str] = field(default_factory=dict)
    # Where `bartimaeus serve` listens, as the integration was told.
    serve_host: str | None = None
    serve_port: int | None = None
    # The address the integration in Home Assistant was set up with, with the
    # secret saved here: Home Assistant does not show an entry's data.
    integration_address: str | None = None
    # The guided warm-up was done, or the user did not want it.
    warm_up_done: bool = False
    # Entity ID -> "green", "yellow" or "red": what the user said a device
    # really is, where its name suggested more than the policy thought.
    risks: Mapping[str, str] = field(default_factory=dict)
    # The fixes the user said no to: never proposed again (see setup.fixes).
    declined: tuple[str, ...] = ()
    # The names of the house given to the setup's Whisper (see speech_hints).
    speech_hints: str | None = None
    # How Home Assistant calls this computer when it runs here in a container
    # with a network of its own ("host.containers.internal"); None otherwise.
    ha_reaches: str | None = None

    @property
    def signed_in(self) -> bool:
        return bool(self.ha_url and self.ha_client_id and self.ha_refresh_token)


def config_dir(env: Mapping[str, str]) -> Path:
    base = env.get("XDG_CONFIG_HOME", "").strip()
    return (Path(base) if base else Path.home() / ".config") / "bartimaeus"


def load(folder: Path) -> Installation:
    """What was saved in `folder`; nothing saved yet is an empty installation."""
    values: dict[str, Any] = {}
    for name in (SETTINGS_FILE, SECRETS_FILE):
        path = folder / name
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as err:
            raise InstallationError(
                f"Cannot read {path} ({err}): run `bartimaeus setup` again"
            ) from err
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            raise InstallationError(
                f"{path} was not written by this version of Bartimaeus: "
                "run `bartimaeus setup` again"
            )
        values.update({k: v for k, v in data.items() if k != "format"})
    if isinstance(values.get("declined"), list):
        values["declined"] = tuple(values["declined"])
    known = {f.name for f in fields(Installation)}
    try:
        installation = Installation(**{k: v for k, v in values.items() if k in known})
    except TypeError as err:  # pragma: no cover - fields are all optional
        raise InstallationError(f"Invalid settings in {folder}: {err}") from err
    _check(installation, folder)
    return installation


def save(folder: Path, installation: Installation) -> None:
    """Write both files; the secrets one readable only by the user."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = asdict(installation)
    data["roles"] = dict(installation.roles)
    data["risks"] = dict(installation.risks)
    data["declined"] = list(installation.declined)
    empty = (None, {}, [])
    settings = {k: v for k, v in data.items() if k not in SECRET_FIELDS and v not in empty}
    secrets = {k: v for k, v in data.items() if k in SECRET_FIELDS and v is not None}
    _write(folder / SETTINGS_FILE, {"format": FORMAT, **settings}, mode=0o644)
    _write(folder / SECRETS_FILE, {"format": FORMAT, **secrets}, mode=0o600)


def _check(installation: Installation, folder: Path) -> None:
    for name in (
        "ha_url",
        "ha_client_id",
        "ha_refresh_token",
        "claude_key",
        "secret",
        "serve_host",
        "integration_address",
        "speech_hints",
        "ha_reaches",
    ):
        value = getattr(installation, name)
        if value is not None and not isinstance(value, str):
            raise InstallationError(f"{name} in {folder} is not text: run `bartimaeus setup` again")
    roles = installation.roles
    if not isinstance(roles, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in roles.items()
    ):
        raise InstallationError(f"roles in {folder} are not valid: run `bartimaeus setup` again")
    risks = installation.risks
    if not isinstance(risks, Mapping) or not all(
        isinstance(k, str) and v in RISK_LABELS for k, v in risks.items()
    ):
        raise InstallationError(f"risks in {folder} are not valid: run `bartimaeus setup` again")
    declined = installation.declined
    if not isinstance(declined, tuple) or not all(isinstance(item, str) for item in declined):
        raise InstallationError(f"declined in {folder} is not a list of text")
    if not isinstance(installation.warm_up_done, bool):
        raise InstallationError(f"warm_up_done in {folder} is not true or false")
    port = installation.serve_port
    if port is not None and not (isinstance(port, int) and 0 < port < 65536):
        raise InstallationError(f"serve_port in {folder} is not a port")


def _write(path: Path, data: dict[str, Any], *, mode: int) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(handle, mode)
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
