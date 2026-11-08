"""Configurazione letta dalle variabili d'ambiente (e dal file .env)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast
from urllib.parse import urlsplit, urlunsplit

from dotenv import find_dotenv, load_dotenv

Exposure = Literal["assist", "all"]
EXPOSURES: tuple[Exposure, ...] = ("assist", "all")


class ConfigError(Exception):
    """Configurazione mancante o non valida."""


@dataclass(frozen=True)
class Settings:
    ha_url: str
    ha_token: str
    exposure: Exposure = "assist"

    @property
    def ha_websocket_url(self) -> str:
        return websocket_url(self.ha_url)


def websocket_url(ha_url: str) -> str:
    """Ricava l'indirizzo dell'API WebSocket da quello di Home Assistant."""
    parts = urlsplit(ha_url)
    if parts.scheme not in ("http", "https", "ws", "wss") or not parts.netloc:
        raise ConfigError(
            f"HA_URL non valido: {ha_url!r} (esempio: http://homeassistant.local:8123)"
        )
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
    path = parts.path.rstrip("/")
    if not path.endswith("/api/websocket"):
        path += "/api/websocket"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Legge la configurazione; senza `env` usa l'ambiente più il file .env."""
    if env is None:
        # Le variabili già presenti nell'ambiente hanno la precedenza sul file.
        load_dotenv(find_dotenv(usecwd=True))
        env = os.environ

    url = env.get("HA_URL", "").strip()
    token = env.get("HA_TOKEN", "").strip()
    missing = [name for name, value in (("HA_URL", url), ("HA_TOKEN", token)) if not value]
    if missing:
        raise ConfigError(f"Mancano {', '.join(missing)}: copia .env.example in .env e compilalo.")
    websocket_url(url)

    exposure = env.get("BARTIMAEUS_EXPOSURE", "assist").strip().lower()
    if exposure not in EXPOSURES:
        raise ConfigError(
            f"BARTIMAEUS_EXPOSURE deve essere uno tra {', '.join(EXPOSURES)}, non {exposure!r}"
        )
    return Settings(ha_url=url, ha_token=token, exposure=cast(Exposure, exposure))
