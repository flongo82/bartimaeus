"""Settings read from the environment variables (and from the .env file).

What they do not say comes from what `bartimaeus setup` saved (see
`bartimaeus.installation`): an installed Bartimaeus needs no .env file.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values, find_dotenv, load_dotenv

from bartimaeus import installation
from bartimaeus.agent import DEFAULT_MODEL, EFFORTS
from bartimaeus.ha.auth import RefreshToken, StaticToken, TokenSource
from bartimaeus.installation import Installation, InstallationError
from bartimaeus.languages import UnsupportedLanguage, get_language

Exposure = Literal["assist", "all"]
EXPOSURES: tuple[Exposure, ...] = ("assist", "all")


class ConfigError(Exception):
    """Missing or invalid settings."""


@dataclass(frozen=True)
class Settings:
    ha_url: str | None = None
    # A long-lived token made by hand (developers), or the sign-in that
    # `bartimaeus setup` made: its refresh token and client ID.
    ha_token: str | None = None
    ha_refresh_token: str | None = None
    ha_client_id: str | None = None
    exposure: Exposure = "assist"
    model: str = DEFAULT_MODEL
    effort: str = "low"
    policy_path: Path | None = None
    # Audit log of the sentences (JSONL); None if turned off.
    audit_path: Path | None = None
    # The language Bartimaeus speaks; None to use the house's.
    language: str | None = None
    # Shared with Home Assistant's custom component, for `bartimaeus serve`.
    secret: str | None = None
    # The words speech recognition was told to expect, if any: a sentence that
    # only repeats some of them is not something the user said.
    speech_hints: str | None = None
    # Where Bartimaeus keeps what it learns (XDG_STATE_HOME/bartimaeus).
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local" / "state" / "bartimaeus")
    # Where `bartimaeus setup` saves the settings (XDG_CONFIG_HOME/bartimaeus).
    config_dir: Path = field(default_factory=lambda: Path.home() / ".config" / "bartimaeus")
    # The Claude key `bartimaeus setup` saved; None to let the SDK find one
    # (ANTHROPIC_API_KEY in the environment or in .env).
    claude_key: str | None = None
    # Home Assistant user ID -> role, as `bartimaeus setup` agreed it with the user.
    roles: Mapping[str, str] = field(default_factory=dict)
    # Entity ID -> risk label, as the user told `bartimaeus setup`.
    risks: Mapping[str, str] = field(default_factory=dict)

    @property
    def memory_path(self) -> Path | None:
        """The house memory: one file for each Home Assistant, named after its address.

        Nothing to configure: another house, another file.
        """
        if not self.ha_url:
            return None
        netloc = urlsplit(self.ha_url).netloc.lower()
        return self.state_dir / f"memory-{re.sub(r'[^a-z0-9]+', '-', netloc).strip('-')}.json"

    @property
    def ha_websocket_url(self) -> str:
        return websocket_url(self.require_ha()[0])

    def require_ha(self) -> tuple[str, TokenSource]:
        """Home Assistant's URL and where its tokens come from, or an error that
        explains what is missing."""
        if self.ha_url and self.ha_token:
            return self.ha_url, StaticToken(self.ha_token)
        if self.ha_url and self.ha_refresh_token and self.ha_client_id:
            return self.ha_url, RefreshToken(self.ha_url, self.ha_client_id, self.ha_refresh_token)
        missing = [n for n, v in (("HA_URL", self.ha_url), ("HA_TOKEN", self.ha_token)) if not v]
        raise ConfigError(
            f"Home Assistant is not set up ({', '.join(missing)} missing): run "
            "`bartimaeus setup`, or (developers) copy .env.example to .env and fill it in, "
            "or use --sample-house."
        )

    def require_secret(self) -> str:
        """The secret Home Assistant's component must send, or an error that explains it."""
        if not self.secret:
            raise ConfigError(
                "BARTIMAEUS_SECRET missing: put a long random string in the .env file, the "
                "same one you give the Bartimaeus integration in Home Assistant. To make one: "
                "python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"
            )
        return self.secret


# Shorter than this, a secret could be guessed by trying.
MIN_SECRET_LENGTH = 24


def websocket_url(ha_url: str) -> str:
    """The WebSocket API address, from Home Assistant's."""
    parts = urlsplit(ha_url)
    if parts.scheme not in ("http", "https", "ws", "wss") or not parts.netloc:
        raise ConfigError(f"Invalid HA_URL: {ha_url!r} (example: http://homeassistant.local:8123)")
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
    path = parts.path.rstrip("/")
    if not path.endswith("/api/websocket"):
        path += "/api/websocket"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _house_file(name: str) -> Path:
    """The file BARTIMAEUS_ENV points to, if it exists and says by itself which house to use."""
    path = Path(name).expanduser()
    if not path.is_file():
        raise ConfigError(f"BARTIMAEUS_ENV points to {name!r}, but that file does not exist")
    values = dotenv_values(path)
    missing = [k for k in ("HA_URL", "HA_TOKEN") if not (values.get(k) or "").strip()]
    if missing:
        # With only one of the two, the other would come from .env: one house's
        # address with the other's token.
        raise ConfigError(
            f"{', '.join(missing)} missing in {name}: it needs both HA_URL and HA_TOKEN, "
            "so that address and token belong to the same house"
        )
    return path


def load_settings(
    env: Mapping[str, str] | None = None, *, saved: Installation | None = None
) -> Settings:
    """Read the settings; without `env`, from the environment plus the .env file,
    and then from what `bartimaeus setup` saved.

    If BARTIMAEUS_ENV points to another file (for example .env.sandbox), that
    one is read before .env and wins over it: it is for talking to another
    house, like the sandbox HA, without touching .env.

    With `env` (the tests), only `saved` is used, never the files on disk.
    """
    if env is None:
        # Variables already in the environment take precedence over the files.
        extra = os.environ.get("BARTIMAEUS_ENV", "").strip()
        if extra:
            load_dotenv(_house_file(extra))
        load_dotenv(find_dotenv(usecwd=True))
        env = os.environ
        try:
            saved = installation.load(installation.config_dir(env))
        except InstallationError as err:
            raise ConfigError(str(err)) from None
    saved = saved or Installation()

    url = env.get("HA_URL", "").strip() or None
    token = env.get("HA_TOKEN", "").strip() or None
    refresh = client_id = None
    if saved.signed_in and not token and url in (None, saved.ha_url):
        # The sign-in belongs to the house it was made with: never another's address.
        url, refresh, client_id = saved.ha_url, saved.ha_refresh_token, saved.ha_client_id
    if url:
        websocket_url(url)

    exposure = env.get("BARTIMAEUS_EXPOSURE", "assist").strip().lower()
    if exposure not in EXPOSURES:
        raise ConfigError(
            f"BARTIMAEUS_EXPOSURE must be one of {', '.join(EXPOSURES)}, not {exposure!r}"
        )
    effort = env.get("BARTIMAEUS_EFFORT", "low").strip().lower()
    if effort not in EFFORTS:
        raise ConfigError(f"BARTIMAEUS_EFFORT must be one of {', '.join(EFFORTS)}, not {effort!r}")
    policy = env.get("BARTIMAEUS_POLICY", "").strip()
    language = env.get("BARTIMAEUS_LANGUAGE", "").strip() or None
    if language is not None:
        try:
            get_language(language)
        except UnsupportedLanguage as err:
            raise ConfigError(f"BARTIMAEUS_LANGUAGE: {err}") from None
    secret = env.get("BARTIMAEUS_SECRET", "").strip() or saved.secret
    if secret is not None and len(secret) < MIN_SECRET_LENGTH:
        raise ConfigError(
            f"BARTIMAEUS_SECRET is too short: it needs at least {MIN_SECRET_LENGTH} characters"
        )
    state = env.get("XDG_STATE_HOME", "").strip()
    state_dir = (Path(state) if state else Path.home() / ".local" / "state") / "bartimaeus"
    audit = env.get("BARTIMAEUS_AUDIT_LOG", "").strip()
    if audit.lower() in ("no", "off"):
        audit_path = None
    elif audit:
        audit_path = Path(audit).expanduser()
    else:
        audit_path = state_dir / "audit.jsonl"
    return Settings(
        ha_url=url,
        ha_token=token,
        ha_refresh_token=refresh,
        ha_client_id=client_id,
        exposure=cast(Exposure, exposure),
        model=env.get("BARTIMAEUS_MODEL", "").strip() or DEFAULT_MODEL,
        effort=effort,
        policy_path=Path(policy) if policy else None,
        audit_path=audit_path,
        language=language,
        secret=secret,
        speech_hints=env.get("BARTIMAEUS_SPEECH_HINTS", "").strip() or saved.speech_hints,
        state_dir=state_dir,
        config_dir=installation.config_dir(env),
        claude_key=None if env.get("ANTHROPIC_API_KEY", "").strip() else saved.claude_key,
        roles=dict(saved.roles),
        risks=dict(saved.risks),
    )
