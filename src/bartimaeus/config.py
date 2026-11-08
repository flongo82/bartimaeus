"""Configurazione letta dalle variabili d'ambiente (e dal file .env)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit, urlunsplit

from dotenv import find_dotenv, load_dotenv

from bartimaeus.agent import DEFAULT_MODEL, EFFORTS

Exposure = Literal["assist", "all"]
EXPOSURES: tuple[Exposure, ...] = ("assist", "all")


class ConfigError(Exception):
    """Configurazione mancante o non valida."""


@dataclass(frozen=True)
class Settings:
    ha_url: str | None = None
    ha_token: str | None = None
    exposure: Exposure = "assist"
    model: str = DEFAULT_MODEL
    effort: str = "low"
    policy_path: Path | None = None

    @property
    def ha_websocket_url(self) -> str:
        return websocket_url(self.require_ha()[0])

    def require_ha(self) -> tuple[str, str]:
        """URL e token di Home Assistant, o un errore che spiega cosa manca."""
        missing = [n for n, v in (("HA_URL", self.ha_url), ("HA_TOKEN", self.ha_token)) if not v]
        if missing:
            raise ConfigError(
                f"Mancano {', '.join(missing)}: copia .env.example in .env e compilalo "
                "(oppure usa --casa-di-prova)."
            )
        return cast(str, self.ha_url), cast(str, self.ha_token)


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

    url = env.get("HA_URL", "").strip() or None
    if url:
        websocket_url(url)

    exposure = env.get("BARTIMAEUS_EXPOSURE", "assist").strip().lower()
    if exposure not in EXPOSURES:
        raise ConfigError(
            f"BARTIMAEUS_EXPOSURE deve essere uno tra {', '.join(EXPOSURES)}, non {exposure!r}"
        )
    effort = env.get("BARTIMAEUS_EFFORT", "low").strip().lower()
    if effort not in EFFORTS:
        raise ConfigError(
            f"BARTIMAEUS_EFFORT deve essere uno tra {', '.join(EFFORTS)}, non {effort!r}"
        )
    policy = env.get("BARTIMAEUS_POLICY", "").strip()
    return Settings(
        ha_url=url,
        ha_token=env.get("HA_TOKEN", "").strip() or None,
        exposure=cast(Exposure, exposure),
        model=env.get("BARTIMAEUS_MODEL", "").strip() or DEFAULT_MODEL,
        effort=effort,
        policy_path=Path(policy) if policy else None,
    )
