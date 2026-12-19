"""Settings read from the environment variables (and from the .env file)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values, find_dotenv, load_dotenv

from bartimaeus.agent import DEFAULT_MODEL, EFFORTS
from bartimaeus.languages import UnsupportedLanguage, get_language

Exposure = Literal["assist", "all"]
EXPOSURES: tuple[Exposure, ...] = ("assist", "all")


class ConfigError(Exception):
    """Missing or invalid settings."""


@dataclass(frozen=True)
class Settings:
    ha_url: str | None = None
    ha_token: str | None = None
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

    def require_ha(self) -> tuple[str, str]:
        """Home Assistant's URL and token, or an error that explains what is missing."""
        missing = [n for n, v in (("HA_URL", self.ha_url), ("HA_TOKEN", self.ha_token)) if not v]
        if missing:
            raise ConfigError(
                f"{', '.join(missing)} missing: copy .env.example to .env and fill it in "
                "(or use --sample-house)."
            )
        return cast(str, self.ha_url), cast(str, self.ha_token)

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


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Read the settings; without `env`, from the environment plus the .env file.

    If BARTIMAEUS_ENV points to another file (for example .env.sandbox), that
    one is read before .env and wins over it: it is for talking to another
    house, like the sandbox HA, without touching .env.
    """
    if env is None:
        # Variables already in the environment take precedence over the files.
        extra = os.environ.get("BARTIMAEUS_ENV", "").strip()
        if extra:
            load_dotenv(_house_file(extra))
        load_dotenv(find_dotenv(usecwd=True))
        env = os.environ

    url = env.get("HA_URL", "").strip() or None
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
    secret = env.get("BARTIMAEUS_SECRET", "").strip() or None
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
        ha_token=env.get("HA_TOKEN", "").strip() or None,
        exposure=cast(Exposure, exposure),
        model=env.get("BARTIMAEUS_MODEL", "").strip() or DEFAULT_MODEL,
        effort=effort,
        policy_path=Path(policy) if policy else None,
        audit_path=audit_path,
        language=language,
        secret=secret,
        speech_hints=env.get("BARTIMAEUS_SPEECH_HINTS", "").strip() or None,
        state_dir=state_dir,
    )
