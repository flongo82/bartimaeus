"""Italian: what Bartimaeus says, and the words it listens for, in Italian."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from bartimaeus.languages.base import Language, lower_first

if TYPE_CHECKING:
    from bartimaeus.policy import Risk, Rule

_MAX_NAMES = 4


class Italian(Language):
    code = "it"
    name = "Italian"

    yes_words = frozenset(
        "si certo confermo conferma vai ok okay procedi esatto fallo perfetto".split()
    )
    no_words = frozenset("no annulla stop niente negativo aspetta".split())
    yes_no_phrases = MappingProxyType(
        {
            "va bene": "ok",
            "d accordo": "ok",
            "lascia stare": "no",
            "lascia perdere": "no",
            "non farlo": "no",
            "non lo fare": "no",
            "meglio di no": "no",
        }
    )
    misheard = MappingProxyType(
        {
            # Fluid Speech Pro (Whisper's default for Italian) guesses the
            # language from the audio: a lone "sì" sounds English, the letter C.
            "c": "si",
            # Canary-1b-v2 splits it...
            "a nulla": "annulla",
            # ...or, when the audio starts right on the "a" (said straight
            # after the name), hears a "d" in it or drops it: the "s" of the
            # name sticks to it. Before "nulla", in this order.
            "da nulla": "annulla",
            "dannule": "annulla",
            "nulla": "annulla",
        }
    )
    small_talk = MappingProxyType(
        {
            **dict.fromkeys(
                ("grazie", "grazie mille", "ok grazie", "va bene grazie", "perfetto grazie"),
                "Prego.",
            ),
            **dict.fromkeys(("ok", "okay", "va bene", "bene", "perfetto", "ottimo"), "Ok."),
        }
    )
    fillers = frozenset("grazie pure dai per favore bartimeus bartimaeus allora beh".split())
    undo_phrases = frozenset(
        {
            "annulla",
            "annulla l ultima azione",
            "annulla l ultimo comando",
            "annulla quello che hai fatto",
            "annulla l ultima cosa",
            "torna indietro",
            "rimetti come prima",
            "rimetti com era",
            "rimetti tutto come prima",
            "rimetti tutto com era",
            "ripristina",
            "ripristina com era",
        }
    )
    # "Sicuro" is not a yes word: "Sicuro?" is a doubt, and without the
    # question mark (speech recognition may drop it) it would sound the same.
    doubt_phrases = frozenset(
        {
            "sicuro",
            "sei sicuro",
            "ne sei sicuro",
            "davvero",
            "sul serio",
            "come",
            "cosa",
            "che cosa",
            "eh",
            "scusa",
            "ripeti",
            "puoi ripetere",
            "che hai detto",
            "cosa hai detto",
            "non ho capito",
        }
    )
    agent_words = frozenset(
        "non anzi se quando dopo tra fra alle entro finche appena mentre poi".split()
    )
    name_links = frozenset("di del dello della dell dei degli delle d da".split())

    # {al_x} is the number x with the right preposition and article: "al 40", "all'80".
    action_phrases = MappingProxyType(
        {
            "turn_on": ("accendo {names}", "ho acceso {names}"),
            "light.turn_on+brightness_pct": (
                "accendo {names} {al_brightness_pct}%",
                "ho acceso {names} {al_brightness_pct}%",
            ),
            "turn_off": ("spengo {names}", "ho spento {names}"),
            "toggle": ("inverto {names}", "ho invertito {names}"),
            "open_cover": ("apro {names}", "ho aperto {names}"),
            "close_cover": ("chiudo {names}", "ho chiuso {names}"),
            "stop_cover": ("fermo {names}", "ho fermato {names}"),
            "set_cover_position": (
                "porto {names} {al_position}%",
                "ho portato {names} {al_position}%",
            ),
            "set_temperature": (
                "imposto {names} a {temperature} gradi",
                "ho impostato {names} a {temperature} gradi",
            ),
            "set_temperature+hvac_mode+temperature": (
                "imposto {names} a {temperature} gradi in modalità {hvac_mode}",
                "ho impostato {names} a {temperature} gradi in modalità {hvac_mode}",
            ),
            "set_hvac_mode": (
                "imposto {names} in modalità {hvac_mode}",
                "ho impostato {names} in modalità {hvac_mode}",
            ),
            "volume_set": (
                "imposto il volume di {names} a {volume_level}",
                "ho impostato il volume di {names} a {volume_level}",
            ),
            "scene.turn_on": ("attivo {names}", "ho attivato {names}"),
            "lock.lock": ("chiudo a chiave {names}", "ho chiuso a chiave {names}"),
            "lock.unlock": ("sblocco {names}", "ho sbloccato {names}"),
            "lock.open": ("apro {names}", "ho aperto {names}"),
            # The mode changes what the alarm watches: the user must hear it.
            "alarm_control_panel.alarm_arm_home": (
                "inserisco {names} in modalità casa",
                "ho inserito {names} in modalità casa",
            ),
            "alarm_control_panel.alarm_arm_away": (
                "inserisco {names} in modalità fuori casa",
                "ho inserito {names} in modalità fuori casa",
            ),
            "alarm_control_panel.alarm_arm_night": (
                "inserisco {names} in modalità notte",
                "ho inserito {names} in modalità notte",
            ),
            "alarm_control_panel.alarm_arm_vacation": (
                "inserisco {names} in modalità vacanza",
                "ho inserito {names} in modalità vacanza",
            ),
            "alarm_control_panel.alarm_arm_custom_bypass": (
                "inserisco {names} in modalità personalizzata",
                "ho inserito {names} in modalità personalizzata",
            ),
            "alarm_control_panel.alarm_disarm": ("disattivo {names}", "ho disattivato {names}"),
            "valve.open_valve": ("apro {names}", "ho aperto {names}"),
            "valve.close_valve": ("chiudo {names}", "ho chiuso {names}"),
        }
    )
    domain_nouns = MappingProxyType({"scene": ("la scena", "le scene")})
    risk_names = MappingProxyType({"green": "verde", "yellow": "giallo", "red": "rosso"})

    search_words = MappingProxyType(
        {
            "alarm_control_panel": "allarme antifurto",
            "climate": "clima termostato riscaldamento condizionatore",
            "cover": "tapparella persiana tenda serranda",
            "cover.awning": "tenda",
            "cover.blind": "tapparella persiana veneziana",
            "cover.curtain": "tenda",
            "cover.door": "porta",
            "cover.garage": "garage basculante portone",
            "cover.gate": "cancello",
            "cover.shutter": "tapparella persiana serranda",
            "cover.window": "finestra",
            "fan": "ventilatore",
            "light": "luce lampada lampadario",
            "lock": "serratura porta",
            "media_player": "tv televisore musica",
            "scene": "scena",
            "sensor.humidity": "umidità",
            "sensor.temperature": "temperatura",
            "switch": "presa interruttore",
            "vacuum": "aspirapolvere robot",
            "water_heater": "scaldabagno boiler",
        }
    )
    stopwords = frozenset(
        "il lo la i gli le l un uno una di del dello della dei degli delle d da dal dalla dai "
        "in nel nello nella nei negli nelle con su sul sulla per a al allo alla ai agli alle "
        "e ed tutto tutta tutti tutte".split()
    )

    expired = "La richiesta è scaduta, quindi non ho fatto niente. Se vuoi, ripetila."
    cancelled = "Va bene, non faccio niente."
    confirm = "Confermi?"
    confirm_second_factor = (
        "È un'azione delicata: dopo il tuo sì servirà anche il secondo fattore. Confermi?"
    )
    not_done_yet = "Non ho ancora fatto niente."
    not_understood = "Non ho capito."
    answer_yes_or_no = "Rispondi sì o no."
    house_changed = "Nel frattempo qualcosa è cambiato in casa, quindi non lo faccio."
    no_second_factor = (
        "È un'azione delicata e serve il secondo fattore, che non è ancora disponibile: "
        "non la faccio."
    )
    second_factor_denied = "Il secondo fattore non è stato confermato, quindi non lo faccio."
    nothing_to_undo = "Non ho niente da annullare."
    undo_too_late = (
        "È passato troppo tempo dall'ultimo comando, quindi non lo annullo. "
        "Dimmi tu cosa vuoi fare."
    )
    already_restored = "È già tutto com'era prima."
    refusal = "Mi dispiace, non posso aiutarti con questa richiesta."
    gave_up = "Non sono riuscito a capire cosa fare. Puoi ripetere in un altro modo?"
    unavailable = "Scusa, in questo momento non riesco a rispondere. Riprova tra poco."
    dry_run = "Era solo una prova: in realtà non ho fatto niente."
    listening = "Dimmi."

    access_words = MappingProxyType(
        {
            "cancello": "a gate",
            "cancelletto": "a gate",
            "gate": "a gate",
            "portone": "a main door",
            "garage": "the garage",
            "basculante": "the garage",
            "porta": "a door",
            "apriporta": "a door",
            "door": "a door",
            "serratura": "a lock",
            "chiavistello": "a lock",
            "lock": "a lock",
            "allarme": "an alarm",
            "antifurto": "an alarm",
            "alarm": "an alarm",
            "valvola": "a valve",
            "elettrovalvola": "a valve",
            "valve": "a valve",
            "gas": "the gas",
        }
    )
    heat_words = frozenset(
        "stufa stufetta forno fornello fornelli piastra scaldabagno boiler caldaia bollitore "
        "termoventilatore termoconvettore ferro heater oven stove kettle".split()
    )
    actuator_words = frozenset(
        "rele relay shelly sonoff interruttore comando apertura apri chiudi attiva pulsante "
        "contatto uscita switch modulo attuatore impulso open il lo la l i gli le del della "
        "dello the".split()
    )
    # "Porta finestra" is a French window, not a door.
    compound_heads = MappingProxyType({("porta", "finestra"): "portafinestra"})
    generic_words = frozenset(
        "luce luci lampada lampadina faretto faretti presa prese interruttore rele relay switch "
        "light lights lamp bulb plug socket outlet tapparella cover sensore sensor dispositivo "
        "device canale channel ch uscita output termostato thermostat ventilatore fan modulo "
        "module gruppo group nuovo new unnamed entity entita".split()
    )
    # Frequent English words in device names. Words also used in Italian
    # (garage, tv, living, hall, led, spot, strip) are left out.
    foreign_words = frozenset(
        "light lights lamp bulb switch plug socket outlet ceiling kitchen bedroom bathroom room "
        "dining door window blind blinds shutter curtain curtains gate heater heating thermostat "
        "sensor temperature humidity motion office kids master guest front back main upstairs "
        "downstairs outdoor outside indoor garden porch hallway stairs lock alarm speaker fan "
        "desk bed table power energy battery the of and left right entrance entry".split()
    )
    foreign_language = "English"
    alias_example = "plafoniera cucina"

    def join_names(self, names: Sequence[str], *, every: bool = False) -> str:
        if len(names) > _MAX_NAMES and not every:
            shown = names[: _MAX_NAMES - 1]
            return f"{', '.join(shown)} e altre {len(names) - len(shown)}"
        if len(names) == 1:
            return names[0]
        return f"{', '.join(names[:-1])} e {names[-1]}"

    def spoken(self, value: Any) -> Any:
        # 21.0 is said 21, 20.5 is said 20,5.
        if not isinstance(value, float):
            return value
        if value.is_integer():
            return int(value)
        return f"{value:g}".replace(".", ",")

    def number_forms(self, name: str, value: float) -> dict[str, str]:
        return {f"al_{name}": self._al(value)}

    def _al(self, number: float) -> str:
        """The number with the right article: 'al 30', 'all'80', 'allo 0'."""
        if number == 0:
            return "allo 0"
        whole = int(number)
        # Uno, otto, undici, ottanta...: they start with a vowel.
        vowel = whole in (1, 8, 11) or 80 <= whole <= 89
        article = "all'" if vowel else "al "
        return f"{article}{self.spoken(number)}"

    def say_parameter(self, name: str, value: Any) -> str:
        # A code is not repeated out loud.
        return "con il codice" if name == "code" else f"{name} {self.spoken(value)}"

    def generic_action(
        self, domain: str, service: str, targets: str, data: Mapping[str, Any], *, done: bool
    ) -> str:
        details = ", ".join(f"{k}={v}" for k, v in data.items())
        verb = "ho eseguito" if done else "eseguo"
        return (
            f"{verb} {domain}.{service}" + (f" ({details})" if details else "") + f" su {targets}"
        )

    def denied(self, reason: str) -> str:
        return f"Non posso farlo: {reason}."

    def done(self, description: str) -> str:
        return f"Fatto: {lower_first(description)}."

    def problem(self, problems: Sequence[str]) -> str:
        return f"C'è un problema: {'; '.join(problems)}."

    def rest_done(self, names: Sequence[str]) -> str:
        return f"Il resto l'ho fatto: {self.join_names(names)}."

    def undo_proposal(self, description: str) -> str:
        return f"Per annullare l'ultimo comando: {lower_first(description)}."

    def cannot_restore(self, names: Sequence[str]) -> str:
        return f"Non posso rimettere com'era {self.join_names(names)}."

    def failed(self, names: Sequence[str]) -> str:
        return f"non sono riuscito a comandare {self.join_names(names)}"

    def uncertain(self, names: Sequence[str]) -> str:
        verb = "abbia" if len(names) == 1 else "abbiano"
        return (
            f"Home Assistant non ha risposto, quindi non so se {self.join_names(names)} "
            f"{verb} ricevuto il comando"
        )

    def no_response(self, names: Sequence[str]) -> str:
        verb = "ha" if len(names) == 1 else "hanno"
        return f"{self.join_names(names)} non {verb} risposto"

    def skipped(self, names: Sequence[str]) -> str:
        return f"per questo mi sono fermato e non ho toccato {self.join_names(names)}"

    def still_moving(self, names: Sequence[str]) -> str:
        plural = len(names) > 1
        return (
            f"{self.join_names(names)} non {'hanno' if plural else 'ha'} ancora finito: "
            f"controlla che {'arrivino' if plural else 'arrivi'} in fondo"
        )

    def changed_since(self, names: Sequence[str]) -> str:
        return (
            f"Non riporto indietro {self.join_names(names)}: "
            "dopo il mio comando qualcun altro ci ha messo mano."
        )

    def unverified(self, names: Sequence[str]) -> str:
        return (
            f"Ho mandato il comando a {self.join_names(names)}, "
            "ma non ho potuto verificare che abbia funzionato."
        )

    def already(self, names: Sequence[str]) -> str:
        verb = "era" if len(names) == 1 else "erano"
        return f"{self.join_names(names)} {verb} già come chiedevi."

    def rule(self, rule: Rule) -> str:
        match rule.kind:
            case "entity":
                assert rule.risk is not None
                return f"livello {self.risk_name(rule.risk)} (impostato per questa entità)"
            case "type":
                return f"tipo {rule.key}"
            case "service":
                return f"azione {rule.key}"
            case "domain":
                return f"dominio {rule.key}"
            case "unclassified":
                return f"dominio {rule.key} non classificato"
            case "scene_unknown":
                return "non so quali dispositivi comanda"
            case "scene_unseen":
                return f"comanda {rule.key}, che Bartimaeus non vede"
            case "scene_member":
                assert rule.risk is not None
                return f"comanda {rule.key} (livello {self.risk_name(rule.risk)})"
        raise ValueError(f"unknown rule: {rule.kind}")

    def quiet_hours(self, domain: str) -> str:
        return f"{domain} in orario silenzioso"

    def many_devices(self, count: int) -> str:
        return f"coinvolge {count} dispositivi"

    def assumptions(self, items: Sequence[str]) -> str:
        return "ho dovuto fare delle ipotesi: " + "; ".join(items)

    def misheard_as(self, corrections: Sequence[tuple[str, str]]) -> str:
        return "ho inteso " + ", ".join(f"«{heard}» come «{meant}»" for heard, meant in corrections)

    def too_many(self, count: int, maximum: int) -> str:
        return f"coinvolge {count} dispositivi, il massimo per un comando è {maximum}"

    def role_denied_domains(self, role: str, domains: Sequence[str]) -> str:
        return f"il ruolo {role!r} non può usare: {', '.join(domains)}"

    def role_max_risk(self, role: str, risk: Risk) -> str:
        return f"il ruolo {role!r} arriva al massimo al livello {self.risk_name(risk)}"

    def no_guessing(self, names: Sequence[str]) -> str:
        return (
            f"su un'azione delicata ({self.join_names(names)}) non vado a intuito, "
            "chiedimelo in modo esplicito"
        )

    def out_of_range(self, name: str, value: Any, low: float, high: float) -> str:
        return f"{name}={value} è fuori dall'intervallo abituale {low}–{high}"

    quiet_hours_notice = "Siamo nelle ore di silenzio."

    def out_of_range_notice(self, value: Any, low: float, high: float) -> str:
        return (
            f"Attenzione: {self.spoken(value)} è fuori dall'intervallo abituale, "
            f"da {self.spoken(low)} a {self.spoken(high)}."
        )
