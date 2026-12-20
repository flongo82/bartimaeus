"""What the setup reads and changes in Home Assistant, signed in as an administrator.

Only what the user agreed to, and always after their yes in the conversation:
the voice services (Wyoming), the Bartimaeus integration, the "Bartimaeus"
Assist pipeline and which pipeline is preferred, "Prefer handling commands
locally", the aliases of a device, and whether a device is exposed to
Assist. Never automations, scripts, users, people, network, updates or
other integrations: there is no function here that could.

Adding an integration goes through Home Assistant's config flows, the same
the user would fill in by hand (REST, /api/config/config_entries/flow).
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import aiohttp

from bartimaeus.ha.client import HACommandError, HAConnectionError, HAError, TokenSource
from bartimaeus.ha.loader import ASSIST

PIPELINE_NAME = "Bartimaeus"
FLOW_PATH = "/api/config/config_entries/flow"
TIMEOUT = aiohttp.ClientTimeout(total=60)
ADMIN_GROUP = "system-admin"
# Fields of a pipeline that `assist_pipeline/pipeline/update` wants back.
PIPELINE_FIELDS = (
    "conversation_engine",
    "conversation_language",
    "language",
    "name",
    "stt_engine",
    "stt_language",
    "tts_engine",
    "tts_language",
    "tts_voice",
    "wake_word_entity",
    "wake_word_id",
    "prefer_local_intents",
)


class Commands(Protocol):
    """What this module needs from a connection to Home Assistant (an HAClient)."""

    async def command(self, command_type: str, **payload: Any) -> Any: ...


@dataclass(frozen=True)
class FlowResult:
    """How a config flow ended: "create_entry", "abort" or "form" (with errors)."""

    type: str
    title: str | None = None
    reason: str | None = None
    errors: dict[str, str] | None = None
    # Which of the answers given to the form it took (see `add_entry`).
    used: int | None = None

    @property
    def created(self) -> bool:
        return self.type == "create_entry"

    @property
    def cannot_connect(self) -> bool:
        """Home Assistant could not reach the address it was given."""
        return self.type == "form" and (self.errors or {}).get("base") == "cannot_connect"


@dataclass(frozen=True)
class Person:
    name: str
    user_id: str
    admin: bool


@dataclass(frozen=True)
class Engines:
    """Speech recognition and synthesis that speak the house's language, if any."""

    stt: str | None
    stt_language: str | None
    tts: str | None
    tts_language: str | None


async def current_user(client: Commands) -> dict[str, Any]:
    return await client.command("auth/current_user")


async def house_config(client: Commands) -> dict[str, Any]:
    return await client.command("get_config")


async def entries(client: Commands, domain: str) -> list[dict[str, Any]]:
    return await client.command("config_entries/get", domain=domain)


async def has_integration(client: Commands, domain: str) -> bool:
    """Whether Home Assistant knows this integration (installed, even if not set up)."""
    try:
        await client.command("manifest/get", integration=domain)
    except HACommandError as err:
        if err.code == "not_found":
            return False
        raise
    return True


async def integration_version(client: Commands, domain: str) -> str | None:
    """The version of the integration Home Assistant has; None if it has none."""
    try:
        manifest = await client.command("manifest/get", integration=domain)
    except HACommandError as err:
        if err.code == "not_found":
            return None
        raise
    version = manifest.get("version") if isinstance(manifest, dict) else None
    return str(version) if version else None


@dataclass(frozen=True)
class HacsRepository:
    """A repository in HACS's list."""

    id: str
    installed: bool
    # HACS has a newer version than the one downloaded.
    pending_upgrade: bool


async def hacs_repositories(client: Commands) -> list[dict[str, Any]] | None:
    """HACS's list of integrations; None if there is no HACS to ask."""
    try:
        found = await client.command("hacs/repositories/list", categories=["integration"])
    except HACommandError:
        return None
    return [r for r in found if isinstance(r, dict)] if isinstance(found, list) else []


def hacs_repository(listed: Sequence[dict[str, Any]], full_name: str) -> HacsRepository | None:
    """This GitHub repository ("owner/name") in HACS's list, if it is there."""
    for repository in listed:
        if str(repository.get("full_name", "")).lower() == full_name.lower():
            return HacsRepository(
                str(repository.get("id", "")),
                bool(repository.get("installed")),
                bool(repository.get("pending_upgrade")),
            )
    return None


async def hacs_add(client: Commands, url: str) -> None:
    """Add a custom repository of integrations to HACS. HACS answers nothing either
    way: whether it took it shows in its list."""
    await client.command("hacs/repositories/add", repository=url, category="integration")


async def hacs_download(client: Commands, repository_id: str) -> None:
    """Have HACS download a repository of its list, its latest version."""
    await client.command("hacs/repository/download", repository=repository_id)


async def engines(client: Commands, language: str) -> Engines:
    """The first speech recognition and synthesis for the language; Wyoming ones first."""
    registry = await client.command("config/entity_registry/list")
    wyoming = {e["entity_id"] for e in registry if e.get("platform") == "wyoming"}
    stt = await _engine(client, "stt", language, wyoming)
    tts = await _engine(client, "tts", language, wyoming)
    return Engines(stt[0], stt[1], tts[0], tts[1])


async def _engine(
    client: Commands, kind: str, language: str, preferred: set[str]
) -> tuple[str | None, str | None]:
    data = await client.command(f"{kind}/engine/list", language=language)
    found = [
        (p["engine_id"], _dialect(p.get("supported_languages") or [], language))
        for p in data.get("providers", [])
    ]
    found = [(engine, dialect) for engine, dialect in found if dialect]
    found.sort(key=lambda item: item[0] not in preferred)
    return found[0] if found else (None, None)


def _dialect(languages: list[str], language: str) -> str | None:
    """The engine's own name for the language: "it_IT" for "it", or "it" itself."""
    if language in languages:
        return language
    code = language.replace("_", "-").split("-")[0].lower()
    for item in languages:
        if item.replace("_", "-").split("-")[0].lower() == code:
            return item
    return None


async def voice(client: Commands, engine: str, language: str, wanted: str) -> str | None:
    """The voice to use: the wanted one if the engine has it, else its first medium one."""
    data = await client.command("tts/engine/voices", engine_id=engine, language=language)
    voices = [v["voice_id"] for v in data.get("voices") or []]
    if wanted in voices:
        return wanted
    return next((v for v in voices if v.endswith("-medium")), voices[0] if voices else None)


async def agent_entity(client: Commands) -> str | None:
    """The conversation agent the Bartimaeus integration made (its ID can be renamed)."""
    registry = await client.command("config/entity_registry/list")
    return next(
        (
            e["entity_id"]
            for e in registry
            if e.get("platform") == "bartimaeus" and e["entity_id"].startswith("conversation.")
        ),
        None,
    )


async def pipelines(client: Commands) -> tuple[list[dict[str, Any]], str | None]:
    """The Assist pipelines, and the preferred one's ID."""
    data = await client.command("assist_pipeline/pipeline/list")
    return list(data.get("pipelines", [])), data.get("preferred_pipeline")


async def save_pipeline(client: Commands, fields: dict[str, Any], *, existing: str | None) -> str:
    """Create the pipeline, or update the one with ID `existing`; its ID."""
    values = {k: fields.get(k) for k in PIPELINE_FIELDS}
    if existing is None:
        created = await client.command("assist_pipeline/pipeline/create", **values)
        return str(created["id"])
    await client.command("assist_pipeline/pipeline/update", pipeline_id=existing, **values)
    return existing


async def set_preferred(client: Commands, pipeline_id: str) -> None:
    await client.command("assist_pipeline/pipeline/set_preferred", pipeline_id=pipeline_id)


async def turn_off_local_commands(client: Commands, pipeline: dict[str, Any]) -> None:
    """Turn off "Prefer handling commands locally" in a pipeline, changing nothing else."""
    await save_pipeline(
        client, {**pipeline, "prefer_local_intents": False}, existing=pipeline["id"]
    )


async def add_alias(client: Commands, entity_id: str, alias: str | None) -> None:
    """Add an alias to a device, keeping the others; None stands for its own name."""
    entry = await client.command("config/entity_registry/get", entity_id=entity_id)
    aliases = list(entry.get("aliases") or [])
    if alias in aliases:
        return
    await client.command(
        "config/entity_registry/update", entity_id=entity_id, aliases=[*aliases, alias]
    )


async def hide_from_assist(client: Commands, entity_ids: list[str]) -> None:
    """Stop exposing these devices to Assist (and so to Bartimaeus)."""
    await client.command(
        "homeassistant/expose_entity",
        assistants=[ASSIST],
        entity_ids=entity_ids,
        should_expose=False,
    )


async def people(client: Commands) -> list[Person]:
    """The house's people with a user: the ones who can talk to Assist signed in."""
    users = {u["id"]: u for u in await client.command("config/auth/list")}
    data = await client.command("person/list")
    found = []
    for person in [*data.get("storage", []), *data.get("config", [])]:
        user = users.get(person.get("user_id") or "")
        if user is None or not user.get("is_active", True) or user.get("system_generated"):
            continue
        found.append(
            Person(
                name=str(person.get("name") or user.get("name") or user["id"]),
                user_id=user["id"],
                admin=ADMIN_GROUP in (user.get("group_ids") or []) or bool(user.get("is_owner")),
            )
        )
    return found


async def restart(client: Commands) -> None:
    """Ask Home Assistant to restart (to load a new integration)."""
    # It may close the connection while restarting: that is the restart.
    with contextlib.suppress(HAConnectionError):
        await client.command("call_service", domain="homeassistant", service="restart")


async def add_entry(
    ha_url: str, token: TokenSource, handler: str, answers: Sequence[dict[str, Any]]
) -> FlowResult:
    """Set up an integration through its config flow: each answer to its form in
    turn, while Home Assistant says it cannot connect, as a user would retry."""
    headers = {"Authorization": f"Bearer {await token.access_token()}"}
    base = f"{ha_url.rstrip('/')}{FLOW_PATH}"
    used = None
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT, headers=headers) as session:
            result = await _post(
                session, base, {"handler": handler, "show_advanced_options": False}
            )
            flow_id = result.get("flow_id")
            for index, answer in enumerate(answers):
                if result.get("type") != "form":
                    break
                result = await _post(session, f"{base}/{flow_id}", answer)
                used = index
                if (result.get("errors") or {}).get("base") != "cannot_connect":
                    break
            if result.get("type") == "form":
                # A form left open, with errors or one nobody fills in: close it.
                await session.delete(f"{base}/{result.get('flow_id') or flow_id}")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HAConnectionError(f"Cannot reach Home Assistant at {ha_url}: {err}") from err
    return FlowResult(
        type=str(result.get("type")),
        title=result.get("title") or (result.get("result") or {}).get("title"),
        reason=result.get("reason"),
        errors=result.get("errors") or None,
        used=used,
    )


async def _post(session: aiohttp.ClientSession, url: str, body: dict[str, Any]) -> dict[str, Any]:
    async with session.post(url, json=body) as response:
        data = await response.json(content_type=None)
        if response.status != 200 or not isinstance(data, dict):
            message = data.get("message") if isinstance(data, dict) else None
            raise HAError(f"Home Assistant answered {response.status}: {message or data}")
        return data
