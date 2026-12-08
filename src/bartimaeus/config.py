"""Configurazione letta dalle variabili d'ambiente (e dal file .env)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values, find_dotenv, load_dotenv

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
    # Registro delle frasi (JSONL); None se disattivato.
    audit_path: Path | None = None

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


def _house_file(name: str) -> Path:
    """Il file indicato da BARTIMAEUS_ENV, se esiste e dice da solo quale casa usare."""
    path = Path(name).expanduser()
    if not path.is_file():
        raise ConfigError(f"BARTIMAEUS_ENV indica {name!r}, ma quel file non c'è")
    values = dotenv_values(path)
    missing = [k for k in ("HA_URL", "HA_TOKEN") if not (values.get(k) or "").strip()]
    if missing:
        # Con uno solo dei due, l'altro verrebbe da .env: l'indirizzo di una
        # casa col token dell'altra.
        raise ConfigError(
            f"In {name} mancano {', '.join(missing)}: servono sia HA_URL sia HA_TOKEN, "
            "così indirizzo e token sono della stessa casa"
        )
    return path


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Legge la configurazione; senza `env` usa l'ambiente più il file .env.

    Se BARTIMAEUS_ENV indica un altro file (per esempio .env.ha-prova), quello
    si legge prima di .env e vince su di esso: serve a parlare con un'altra
    casa, come l'HA di prova, senza toccare .env.
    """
    if env is None:
        # Le variabili già presenti nell'ambiente hanno la precedenza sui file.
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
            f"BARTIMAEUS_EXPOSURE deve essere uno tra {', '.join(EXPOSURES)}, non {exposure!r}"
        )
    effort = env.get("BARTIMAEUS_EFFORT", "low").strip().lower()
    if effort not in EFFORTS:
        raise ConfigError(
            f"BARTIMAEUS_EFFORT deve essere uno tra {', '.join(EFFORTS)}, non {effort!r}"
        )
    policy = env.get("BARTIMAEUS_POLICY", "").strip()
    audit = env.get("BARTIMAEUS_REGISTRO", "").strip()
    if audit.lower() in ("no", "off"):
        audit_path = None
    elif audit:
        audit_path = Path(audit).expanduser()
    else:
        state = env.get("XDG_STATE_HOME", "").strip()
        audit_path = (
            (Path(state) if state else Path.home() / ".local" / "state")
            / "bartimaeus"
            / "registro.jsonl"
        )
    return Settings(
        ha_url=url,
        ha_token=env.get("HA_TOKEN", "").strip() or None,
        exposure=cast(Exposure, exposure),
        model=env.get("BARTIMAEUS_MODEL", "").strip() or DEFAULT_MODEL,
        effort=effort,
        policy_path=Path(policy) if policy else None,
        audit_path=audit_path,
    )
