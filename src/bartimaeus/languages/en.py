"""English: what Bartimaeus says, and the words it listens for, in English."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from bartimaeus.languages.base import Language

if TYPE_CHECKING:
    from bartimaeus.policy import Risk, Rule

_MAX_NAMES = 4


class English(Language):
    code = "en"
    name = "English"

    yes_words = frozenset(
        "yes yeah yep yup sure ok okay confirm confirmed correct proceed absolutely".split()
    )
    no_words = frozenset("no nope cancel stop nothing negative wait".split())
    # Longer phrases first: "don't do it" must not become "don't ok".
    yes_no_phrases = MappingProxyType(
        {
            "don t do it": "no",
            "do not do it": "no",
            "don t": "no",
            "never mind": "no",
            "forget it": "no",
            "better not": "no",
            "go ahead": "ok",
            "do it": "ok",
            "go for it": "ok",
            "of course": "ok",
            "all right": "ok",
            "alright": "ok",
            "that s right": "ok",
            "thank you": "thanks",
        }
    )
    small_talk = MappingProxyType(
        {
            **dict.fromkeys(
                ("thanks", "thank you", "thanks a lot", "ok thanks", "okay thanks"),
                "You're welcome.",
            ),
            **dict.fromkeys(
                ("ok", "okay", "good", "great", "fine", "all right", "alright"), "Okay."
            ),
        }
    )
    fillers = frozenset("please thanks thx bartimaeus bartimeus well just then oh".split())
    undo_phrases = frozenset(
        {
            "undo",
            "undo that",
            "undo it",
            "undo the last command",
            "undo the last action",
            "undo the last thing",
            "undo what you did",
            "go back",
            "put it back",
            "put it back as it was",
            "put everything back",
            "put everything back as it was",
            "revert",
            "revert that",
            "restore",
            "restore it",
        }
    )
    # "Sure" stays a yes word: in English it is a common yes. "Sure?" is a doubt.
    doubt_phrases = frozenset(
        {
            "sure",
            "are you sure",
            "really",
            "seriously",
            "what",
            "huh",
            "pardon",
            "sorry",
            "come again",
            "say again",
            "say that again",
            "repeat",
            "can you repeat",
            "what did you say",
            "i didn t understand",
        }
    )
    # "in" is left out: "in the kitchen" is far more common than "in 5 minutes",
    # which the time words catch anyway. "second" too, for "second floor".
    agent_words = frozenset(
        "not don doesn isn never instead unless if when after before until till while then "
        "later tomorrow tonight at seconds minute minutes hour hours except but".split()
    )

    action_phrases = MappingProxyType(
        {
            "turn_on": ("I'll turn on {names}", "I turned on {names}"),
            "light.turn_on+brightness_pct": (
                "I'll turn on {names} at {brightness_pct}%",
                "I turned on {names} at {brightness_pct}%",
            ),
            "turn_off": ("I'll turn off {names}", "I turned off {names}"),
            "toggle": ("I'll toggle {names}", "I toggled {names}"),
            "open_cover": ("I'll open {names}", "I opened {names}"),
            "close_cover": ("I'll close {names}", "I closed {names}"),
            "stop_cover": ("I'll stop {names}", "I stopped {names}"),
            "set_cover_position": (
                "I'll set {names} to {position}%",
                "I set {names} to {position}%",
            ),
            "set_temperature": (
                "I'll set {names} to {temperature} degrees",
                "I set {names} to {temperature} degrees",
            ),
            "set_temperature+hvac_mode+temperature": (
                "I'll set {names} to {temperature} degrees in {hvac_mode} mode",
                "I set {names} to {temperature} degrees in {hvac_mode} mode",
            ),
            "set_hvac_mode": (
                "I'll set {names} to {hvac_mode} mode",
                "I set {names} to {hvac_mode} mode",
            ),
            "volume_set": (
                "I'll set the volume of {names} to {volume_level}",
                "I set the volume of {names} to {volume_level}",
            ),
            "scene.turn_on": ("I'll activate {names}", "I activated {names}"),
            "lock.lock": ("I'll lock {names}", "I locked {names}"),
            "lock.unlock": ("I'll unlock {names}", "I unlocked {names}"),
            "lock.open": ("I'll open {names}", "I opened {names}"),
            # The mode changes what the alarm watches: the user must hear it.
            "alarm_control_panel.alarm_arm_home": (
                "I'll arm {names} in home mode",
                "I armed {names} in home mode",
            ),
            "alarm_control_panel.alarm_arm_away": (
                "I'll arm {names} in away mode",
                "I armed {names} in away mode",
            ),
            "alarm_control_panel.alarm_arm_night": (
                "I'll arm {names} in night mode",
                "I armed {names} in night mode",
            ),
            "alarm_control_panel.alarm_arm_vacation": (
                "I'll arm {names} in vacation mode",
                "I armed {names} in vacation mode",
            ),
            "alarm_control_panel.alarm_arm_custom_bypass": (
                "I'll arm {names} in custom bypass mode",
                "I armed {names} in custom bypass mode",
            ),
            "alarm_control_panel.alarm_disarm": ("I'll disarm {names}", "I disarmed {names}"),
            "valve.open_valve": ("I'll open {names}", "I opened {names}"),
            "valve.close_valve": ("I'll close {names}", "I closed {names}"),
        }
    )
    domain_nouns = MappingProxyType({"scene": ("the scene", "the scenes")})
    risk_names = MappingProxyType({"green": "green", "yellow": "yellow", "red": "red"})

    search_words = MappingProxyType(
        {
            "alarm_control_panel": "alarm security",
            "climate": "climate thermostat heating ac aircon",
            "cover": "blind shutter shade curtain",
            "cover.awning": "awning",
            "cover.blind": "blind shade",
            "cover.curtain": "curtain drape",
            "cover.door": "door",
            "cover.garage": "garage door",
            "cover.gate": "gate",
            "cover.shutter": "shutter blind",
            "cover.window": "window",
            "fan": "fan",
            "light": "light lamp",
            "lock": "lock door",
            "media_player": "tv television music speaker",
            "scene": "scene",
            "sensor.humidity": "humidity",
            "sensor.temperature": "temperature",
            "switch": "plug outlet socket switch",
            "vacuum": "vacuum robot",
            "water_heater": "water heater boiler",
        }
    )
    stopwords = frozenset("the a an of in on at to for from with and all every my".split())

    expired = "The request has expired, so I didn't do anything. Say it again if you like."
    cancelled = "All right, I won't do anything."
    confirm = "Shall I go ahead?"
    confirm_second_factor = (
        "It's a sensitive action: after your yes, the second factor will be needed too. "
        "Shall I go ahead?"
    )
    not_done_yet = "I haven't done anything yet."
    not_understood = "I didn't catch that."
    answer_yes_or_no = "Please answer yes or no."
    house_changed = "Something changed in the house in the meantime, so I won't do it."
    no_second_factor = (
        "That's a sensitive action and needs the second factor, which isn't available yet, "
        "so I won't do it."
    )
    second_factor_denied = "The second factor wasn't confirmed, so I won't do it."
    nothing_to_undo = "I have nothing to undo."
    undo_too_late = (
        "Too much time has passed since the last command, so I won't undo it. "
        "Tell me what you'd like to do."
    )
    already_restored = "Everything is already as it was."
    refusal = "Sorry, I can't help with that request."
    gave_up = "I couldn't work out what to do. Could you say it another way?"
    unavailable = "Sorry, I can't answer right now. Please try again in a moment."
    dry_run = "This was only a trial run: nothing really happened."
    listening = "I'm listening."

    access_words = MappingProxyType(
        {
            "gate": "a gate",
            "garage": "the garage",
            "door": "a door",
            "doors": "a door",
            "opener": "a door",
            "lock": "a lock",
            "deadbolt": "a lock",
            "latch": "a lock",
            "alarm": "an alarm",
            "security": "an alarm",
            "valve": "a valve",
            "gas": "the gas",
        }
    )
    heat_words = frozenset(
        "heater heaters oven stove hob cooktop boiler kettle iron radiator toaster fryer "
        "griddle".split()
    )
    actuator_words = frozenset(
        "relay shelly sonoff switch button control open close trigger contact output module "
        "actuator pulse the a an front back main".split()
    )
    compound_heads = MappingProxyType(
        {("french", "door"): "french door", ("patio", "door"): "patio door"}
    )
    generic_words = frozenset(
        "light lights lamp bulb spot spots plug plugs socket outlet switch relay blind cover "
        "sensor device channel ch output thermostat fan module group new unnamed entity".split()
    )
    foreign_words = frozenset()
    foreign_language = ""
    alias_example = "kitchen ceiling light"

    def join_names(self, names: Sequence[str], *, every: bool = False) -> str:
        if len(names) > _MAX_NAMES and not every:
            shown = names[: _MAX_NAMES - 1]
            return f"{', '.join(shown)} and {len(names) - len(shown)} more"
        if len(names) == 1:
            return names[0]
        return f"{', '.join(names[:-1])} and {names[-1]}"

    def spoken(self, value: Any) -> Any:
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, float):
            return f"{value:g}"
        return value

    def say_parameter(self, name: str, value: Any) -> str:
        # A code is not repeated out loud.
        return "with the code" if name == "code" else f"{name} {self.spoken(value)}"

    def generic_action(
        self, domain: str, service: str, targets: str, data: Mapping[str, Any], *, done: bool
    ) -> str:
        details = ", ".join(f"{k}={v}" for k, v in data.items())
        verb = "I ran" if done else "I'll run"
        return (
            f"{verb} {domain}.{service}" + (f" ({details})" if details else "") + f" on {targets}"
        )

    def denied(self, reason: str) -> str:
        return f"I can't do that: {reason}."

    def done(self, description: str) -> str:
        return f"Done: {description}."

    def problem(self, problems: Sequence[str]) -> str:
        return f"There's a problem: {'; '.join(problems)}."

    def rest_done(self, names: Sequence[str]) -> str:
        return f"I did the rest: {self.join_names(names)}."

    def undo_proposal(self, description: str) -> str:
        return f"To undo the last command: {description}."

    def cannot_restore(self, names: Sequence[str]) -> str:
        was = "it was" if len(names) == 1 else "they were"
        return f"I can't put {self.join_names(names)} back the way {was}."

    def failed(self, names: Sequence[str]) -> str:
        return f"I couldn't control {self.join_names(names)}"

    def uncertain(self, names: Sequence[str]) -> str:
        return (
            "Home Assistant didn't answer, so I don't know whether "
            f"{self.join_names(names)} got the command"
        )

    def no_response(self, names: Sequence[str]) -> str:
        return f"{self.join_names(names)} didn't respond"

    def skipped(self, names: Sequence[str]) -> str:
        return f"so I stopped and didn't touch {self.join_names(names)}"

    def still_moving(self, names: Sequence[str]) -> str:
        if len(names) == 1:
            return f"{names[0]} hasn't finished moving yet: check that it gets all the way"
        return (
            f"{self.join_names(names)} haven't finished moving yet: check that they get all the way"
        )

    def changed_since(self, names: Sequence[str]) -> str:
        pronoun = "it" if len(names) == 1 else "them"
        return (
            f"I won't put back {self.join_names(names)}: "
            f"someone else changed {pronoun} after my command."
        )

    def unverified(self, names: Sequence[str]) -> str:
        return (
            f"I sent the command to {self.join_names(names)}, but I couldn't check that it worked."
        )

    def already(self, names: Sequence[str]) -> str:
        verb = "was" if len(names) == 1 else "were"
        return f"{self.join_names(names)} {verb} already as you asked."

    def rule(self, rule: Rule) -> str:
        match rule.kind:
            case "entity":
                assert rule.risk is not None
                return f"{self.risk_name(rule.risk)} level (set for this entity)"
            case "type":
                return f"type {rule.key}"
            case "service":
                return f"action {rule.key}"
            case "domain":
                return f"domain {rule.key}"
            case "unclassified":
                return f"domain {rule.key} is not classified"
            case "scene_unknown":
                return "I don't know which devices it controls"
            case "scene_unseen":
                return f"it controls {rule.key}, which Bartimaeus can't see"
            case "scene_member":
                assert rule.risk is not None
                return f"it controls {rule.key} ({self.risk_name(rule.risk)} level)"
        raise ValueError(f"unknown rule: {rule.kind}")

    def quiet_hours(self, domain: str) -> str:
        return f"{domain} during quiet hours"

    def many_devices(self, count: int) -> str:
        return f"it involves {count} devices"

    def assumptions(self, items: Sequence[str]) -> str:
        return "I had to make some assumptions: " + "; ".join(items)

    def misheard_as(self, corrections: Sequence[tuple[str, str]]) -> str:
        return "I took " + ", ".join(f"“{heard}” for “{meant}”" for heard, meant in corrections)

    def too_many(self, count: int, maximum: int) -> str:
        return f"it involves {count} devices, and the maximum for one command is {maximum}"

    def role_denied_domains(self, role: str, domains: Sequence[str]) -> str:
        return f"the {role!r} role can't use: {', '.join(domains)}"

    def role_max_risk(self, role: str, risk: Risk) -> str:
        return f"the {role!r} role only goes up to {self.risk_name(risk)}"

    def no_guessing(self, names: Sequence[str]) -> str:
        return (
            f"for a sensitive action ({self.join_names(names)}) I don't go by guesswork: "
            "ask me explicitly"
        )

    def out_of_range(self, name: str, value: Any, low: float, high: float) -> str:
        return f"{name}={value} is outside the usual range {low}–{high}"

    quiet_hours_notice = "It's quiet hours."

    def out_of_range_notice(self, value: Any, low: float, high: float) -> str:
        return (
            f"Note: {self.spoken(value)} is outside the usual range, "
            f"{self.spoken(low)} to {self.spoken(high)}."
        )
