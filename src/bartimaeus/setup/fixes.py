"""Step 9 of the setup: what to fix in the house, one thing at a time.

What the house check (`bartimaeus verify`) points out, the setup proposes to
fix, each with one sentence, and fixes only after a yes. A no is saved: that
fix is never proposed again. In order:

1. pipelines with Bartimaeus where Home Assistant runs the simple commands by
   itself: "Prefer handling commands locally" turned off;
2. devices whose name suggests more than the policy thinks (a "Relay gate"
   that is a switch, so green): the risk the user agrees to;
3. covers without a type: the ones that are a garage, a gate or a door;
4. one name for more than one device in a room: the one the user says by
   voice stays exposed to Assist, the others are hidden;
5. devices Assist does not recognize by name: the name put back among their
   aliases;
6. names hard to say: an alias, proposed by Claude or written by the user.

In Home Assistant only aliases and exposure to Assist change (see `house`).
The risks stay in Bartimaeus's own settings: Home Assistant's "Show as" is
not among what the setup may change.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence

from bartimaeus import verify
from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.languages import Language
from bartimaeus.policy import PolicyConfig, Risk, entity_risk
from bartimaeus.setup import house
from bartimaeus.setup.aliases import BATCH, refusal
from bartimaeus.setup.house import Commands
from bartimaeus.setup.page import Conversation, Question
from bartimaeus.verify import BadName, normalize

Proposer = Callable[[Sequence[BadName], Catalog, Language], Awaitable[dict[str, str]]]
# What a cover can be, besides a blind: its device_class in Home Assistant.
COVER_TYPES = ("garage", "gate", "door")


class HouseFixes:
    def __init__(
        self,
        talk: Conversation,
        client: Commands,
        *,
        catalog: Catalog,
        policy: PolicyConfig,
        language: Language | None,
        declined: Collection[str],
        decline: Callable[[str], None],
        set_risk: Callable[[str, Risk], None],
        propose: Proposer,
    ) -> None:
        self.talk = talk
        self.client = client
        self.catalog = catalog
        self.policy = policy
        # The house's language: without its words, only the checks that need none.
        self.language = language
        self.declined = set(declined)
        self._decline = decline
        self._set_risk = set_risk
        self._propose = propose
        self._introduced = False
        self._colors_told = False
        # Hidden from Assist in this setup: nothing more to fix about them.
        self.hidden: set[str] = set()
        # Room (area ID, "" without one) -> aliases given in this setup.
        self.given: dict[str, set[str]] = {}

    @property
    def t(self) -> Callable[..., str]:
        return self.talk.texts

    async def run(self) -> None:
        await self._local_commands()
        if self.language is not None:
            await self._risky_names(self.language)
            await self._cover_types(self.language)
        await self._same_names()
        await self._names_back()
        if self.language is not None:
            await self._bad_names(self.language)

    # --- Asking -------------------------------------------------------------------------

    def _intro(self) -> None:
        if not self._introduced:
            self.talk.say(self.t("fix_intro"))
            self._introduced = True

    def _colors(self) -> None:
        if not self._colors_told:
            self.talk.say(self.t("fix_colors"))
            self._colors_told = True

    async def _yes(self, text: str) -> bool:
        return await self.talk.ask(Question("yes_no", text)) == "yes"

    async def _choose(self, text: str, options: tuple[tuple[str, str], ...]) -> str:
        return await self.talk.ask(Question("choice", text, options=options))

    def _no(self, key: str) -> None:
        self.declined.add(key)
        self._decline(key)

    def _list(self, entities: Sequence[Entity]) -> str:
        return ", ".join(self.t("quoted", text=e.name) for e in entities)

    def _where(self, entity: Entity) -> str:
        area = self.catalog.area_of(entity)
        return self.t("fix_where", area=area.name) if area else ""

    # --- 1. Pipelines --------------------------------------------------------------------

    async def _local_commands(self) -> None:
        agent = await house.agent_entity(self.client)
        found, _ = await house.pipelines(self.client)
        for pipeline in found:
            key = f"local:{pipeline.get('id')}"
            if (
                pipeline.get("conversation_engine") != agent
                or not pipeline.get("prefer_local_intents")
                or key in self.declined
            ):
                continue
            self._intro()
            if await self._yes(self.t("fix_local_commands", name=pipeline.get("name", "?"))):
                await house.turn_off_local_commands(self.client, pipeline)
                self.talk.say(self.t("fix_done"))
            else:
                self._no(key)

    # --- 2 and 3. How delicate a device is ------------------------------------------------

    async def _risky_names(self, language: Language) -> None:
        for item in verify.risky_names(self.catalog, self.policy, language):
            entity_id = item.entity.entity_id
            key = f"risk:{entity_id}"
            if key in self.declined:
                continue
            self._intro()
            self._colors()
            needed = self.t(f"risk_{item.needed.label}")
            question = self.t(
                "fix_risky",
                name=item.entity.name,
                risk=self.t(f"risk_{item.risk.label}"),
                needed=needed,
            )
            if await self._yes(question):
                self._set_risk(entity_id, item.needed)
                self.talk.say(self.t("fix_risk_done", name=item.entity.name, needed=needed))
            else:
                self._no(key)

    async def _cover_types(self, language: Language) -> None:
        covers = [
            entity
            for entity in verify.covers_without_type(self.catalog, self.policy, language)
            if f"cover:{entity.entity_id}" not in self.declined
        ]
        if not covers:
            return
        self._intro()
        self._colors()
        if await self._yes(self.t("fix_cover_types", names=self._list(covers))):
            for entity in covers:
                self._no(f"cover:{entity.entity_id}")
            return
        options = (
            ("blind", self.t("cover_blind")),
            *((kind, self.t(f"cover_{kind}")) for kind in COVER_TYPES),
        )
        for entity in covers:
            kind = await self._choose(self.t("fix_cover_which", name=entity.name), options)
            current, _ = entity_risk(entity, self.catalog, self.policy)
            # As risky as the policy says that kind of cover is: never less than now.
            risk = max(current, self.policy.domain_risk.get(f"cover.{kind}", current))
            if kind not in COVER_TYPES or risk == current:
                self._no(f"cover:{entity.entity_id}")
                continue
            self._set_risk(entity.entity_id, risk)
            needed = self.t(f"risk_{risk.label}")
            self.talk.say(self.t("fix_risk_done", name=entity.name, needed=needed))

    # --- 4. One name, more devices ---------------------------------------------------------

    async def _same_names(self) -> None:
        for item in verify.same_names(self.catalog):
            entities = [e for e in item.entities if e.entity_id not in self.hidden]
            ids = [e.entity_id for e in entities]
            key = "same:" + ",".join(sorted(ids))
            if len(entities) < 2 or key in self.declined:
                continue
            self._intro()
            where = self.t("fix_where", area=item.area) if item.area else ""
            options = (
                *(
                    (e.entity_id, self.t("fix_same_option", name=e.name, entity_id=e.entity_id))
                    for e in entities
                ),
                ("keep", self.t("fix_same_keep")),
            )
            kept = await self._choose(self.t("fix_same_name", text=item.text, where=where), options)
            if kept not in ids:
                self._no(key)
                continue
            others = [e for e in entities if e.entity_id != kept]
            await house.hide_from_assist(self.client, [e.entity_id for e in others])
            self.hidden.update(e.entity_id for e in others)
            names = ", ".join(self.t("quoted", text=e.entity_id) for e in others)
            self.talk.say(self.t("fix_hidden", names=names))

    # --- 5. Names Assist does not recognize ------------------------------------------------

    async def _names_back(self) -> None:
        missing = [
            entity
            for entity in verify.without_assist_name(self.catalog)
            if entity.entity_id not in self.hidden
            and f"name:{entity.entity_id}" not in self.declined
        ]
        if not missing:
            return
        self._intro()
        if not await self._yes(self.t("fix_name_back", names=self._list(missing))):
            for entity in missing:
                self._no(f"name:{entity.entity_id}")
            return
        for entity in missing:
            await house.add_alias(self.client, entity.entity_id, None)
        self.talk.say(self.t("fix_name_back_done"))

    # --- 6. Names hard to say ------------------------------------------------------------------

    async def _bad_names(self, language: Language) -> None:
        bad = [
            item
            for item in verify.bad_names(self.catalog, language)
            if item.entity.entity_id not in self.hidden
            and f"alias:{item.entity.entity_id}" not in self.declined
        ]
        if not bad:
            return
        self._intro()
        if not await self._yes(self.t("fix_bad_names", count=len(bad))):
            for item in bad:
                self._no(f"alias:{item.entity.entity_id}")
            return
        proposals: dict[str, str] = {}
        for index, item in enumerate(bad):
            if index % BATCH == 0:
                proposals |= await self._propose(bad[index : index + BATCH], self.catalog, language)
            if not await self._alias(item, proposals.get(item.entity.entity_id), language):
                return

    async def _alias(self, item: BadName, proposal: str | None, language: Language) -> bool:
        """Ask for one alias, and add it; False if the user wants no more of them."""
        entity = item.entity
        area = self.catalog.area_of(entity)
        given = self.given.setdefault(area.area_id if area else "", set())
        if proposal and refusal(proposal, entity, self.catalog, language, frozenset(given)):
            proposal = None  # another device of the room got that name in this setup
        problem = self.t(f"name_{item.problem.value}", words=", ".join(item.words))
        where = self._where(entity)
        while True:
            if proposal:
                text = self.t(
                    "fix_alias_ask", name=entity.name, where=where, problem=problem, alias=proposal
                )
                options = (
                    ("yes", self.t("choice_yes")),
                    ("other", self.t("choice_other")),
                    ("no", self.t("choice_no")),
                    ("stop", self.t("choice_stop")),
                )
            else:
                text = self.t("fix_alias_ask_none", name=entity.name, where=where, problem=problem)
                options = (
                    ("other", self.t("choice_write")),
                    ("no", self.t("choice_leave")),
                    ("stop", self.t("choice_stop")),
                )
            match await self._choose(text, options):
                case "yes" if proposal:
                    alias = proposal
                case "other":
                    written = await self.talk.ask(Question("text", self.t("fix_alias_write")))
                    alias = written.strip()
                    why = refusal(alias, entity, self.catalog, language, frozenset(given))
                    if why is not None:
                        reason = self.t(why.key, **why.values)
                        self.talk.say(self.t("fix_alias_refused", alias=alias, why=reason))
                        continue
                case "stop":
                    return False
                case _:
                    self._no(f"alias:{entity.entity_id}")
                    return True
            await house.add_alias(self.client, entity.entity_id, alias)
            given.add(normalize(alias))
            self.talk.say(self.t("fix_alias_done", alias=alias))
            return True
