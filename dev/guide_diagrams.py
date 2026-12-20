"""Draw the diagrams of the user guide, into guide/images/.

    .venv/bin/python dev/guide_diagrams.py

Plain SVG, with their own background and colors for light and dark pages, so that
they read the same on GitHub in either theme. Change the text here, not in the SVGs.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from pathlib import Path
from xml.sax.saxutils import escape

OUT = Path(__file__).resolve().parent.parent / "guide" / "images"

STYLE = """
.bg{fill:#ffffff;stroke:#d0d7de}
.t{fill:#1f2328;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans",
Helvetica,Arial,sans-serif}
.m{fill:#59636e}
.title{font-size:20px;font-weight:600}
.h{font-size:14px;font-weight:600}
.h13{font-size:13px;font-weight:600}
.s{font-size:12px}
.xs{font-size:11px}
.b{font-weight:600}
.ha{fill:#ddf4ff;stroke:#0969da}
.ha2{fill:#ffffff;stroke:#0969da}
.bt{fill:#fbefff;stroke:#8250df}
.bt2{fill:#ffffff;stroke:#8250df}
.sp{fill:#dafbe1;stroke:#1a7f37}
.cl{fill:#fff8c5;stroke:#9a6700}
.nt{fill:#f6f8fa;stroke:#8c959f}
.cloud{fill:#f6f8fa;stroke:#59636e;stroke-dasharray:5 4}
.zone{fill:#f6f8fa;stroke:#8c959f;stroke-dasharray:6 5}
.def{stroke-width:2.5}
.line{stroke:#59636e;fill:none;stroke-width:1.5}
.dash{stroke-dasharray:5 4}
.life{stroke:#8c959f;fill:none;stroke-dasharray:4 5}
.head{fill:#59636e}
.ha-k{fill:#0969da}.bt-k{fill:#8250df}.sp-k{fill:#1a7f37}.cl-k{fill:#9a6700}.nt-k{fill:#59636e}
.num{fill:#1f2328}
.numt{fill:#ffffff;font-size:12px;font-weight:600}
@media (prefers-color-scheme: dark){
.bg{fill:#0d1117;stroke:#30363d}
.t{fill:#e6edf3}
.m{fill:#9198a1}
.ha{fill:#0c2d4f;stroke:#4493f8}
.ha2{fill:#0d1117;stroke:#4493f8}
.bt{fill:#2b1d47;stroke:#ab7df8}
.bt2{fill:#0d1117;stroke:#ab7df8}
.sp{fill:#0f3320;stroke:#3fb950}
.cl{fill:#3a2d05;stroke:#d29922}
.nt{fill:#151b23;stroke:#656c76}
.cloud{fill:#151b23;stroke:#9198a1}
.zone{fill:#151b23;stroke:#656c76}
.line{stroke:#9198a1}
.life{stroke:#656c76}
.head{fill:#9198a1}
.ha-k{fill:#4493f8}.bt-k{fill:#ab7df8}.sp-k{fill:#3fb950}.cl-k{fill:#d29922}.nt-k{fill:#9198a1}
.num{fill:#e6edf3}
.numt{fill:#0d1117}
}
"""

# A piece of text: plain, or (text, extra classes).
Piece = str | tuple[str, str]


class Svg:
    def __init__(self, width: int, height: int, title: str, description: str) -> None:
        self.width, self.height = width, height
        self.title, self.description = title, description
        self.parts: list[str] = []

    def rect(self, x: float, y: float, w: float, h: float, cls: str, r: float = 10) -> None:
        self.parts.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" class="{cls}"/>'
        )

    def text(
        self,
        x: float,
        y: float,
        pieces: Piece | Sequence[Piece],
        cls: str = "s",
        anchor: str = "start",
    ) -> None:
        if isinstance(pieces, str | tuple):
            pieces = [pieces]
        spans = []
        for piece in pieces:
            words, extra = (piece, "") if isinstance(piece, str) else piece
            words = escape(words.replace(" ", "\u00a0") if words.endswith(" ") else words)
            spans.append(f'<tspan class="{extra}">{words}</tspan>' if extra else words)
        self.parts.append(
            f'<text x="{x}" y="{y}" class="t {cls}" text-anchor="{anchor}">{"".join(spans)}</text>'
        )

    def box(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        cls: str,
        title: str,
        lines: Sequence[Piece | Sequence[Piece]] = (),
        *,
        center: bool = True,
        muted_from: int = 99,
        title_cls: str = "h",
    ) -> None:
        """A box with a bold title and lines under it, all centered on its height."""
        self.rect(x, y, w, h, cls)
        rows = 1 + len(lines)
        top = y + h / 2 - (rows - 1) * 8 + 4.5
        anchor, tx = ("middle", x + w / 2) if center else ("start", x + 14)
        self.text(tx, top, title, title_cls, anchor)
        for i, line in enumerate(lines):
            self.text(tx, top + 17 * (i + 1) - 1, line, "s m" if i >= muted_from else "s", anchor)

    def arrow(
        self,
        points: Sequence[tuple[float, float]],
        *,
        dashed: bool = False,
        both: bool = False,
    ) -> None:
        path = " ".join(f"{x},{y}" for x, y in points)
        extra = ' marker-start="url(#a)"' if both else ""
        cls = "line dash" if dashed else "line"
        self.parts.append(f'<polyline points="{path}" class="{cls}" marker-end="url(#a)"{extra}/>')

    def line(self, x1: float, y1: float, x2: float, y2: float, cls: str = "line dash") -> None:
        self.parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" class="{cls}"/>')

    def number(self, x: float, y: float, n: int | str) -> None:
        self.parts.append(f'<circle cx="{x}" cy="{y}" r="10" class="num"/>')
        self.parts.append(
            f'<text x="{x}" y="{y + 4.2}" class="t numt" text-anchor="middle">{n}</text>'
        )

    def headline(self, title: str, subtitle: str) -> None:
        self.text(20, 38, title, "title")
        self.text(20, 60, subtitle, "s m")

    def save(self, name: str) -> None:
        OUT.mkdir(parents=True, exist_ok=True)
        body = "\n".join(self.parts)
        (OUT / name).write_text(
            f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.width} {self.height}" \
width="{self.width}" height="{self.height}" role="img" aria-labelledby="title desc">
<title id="title">{escape(self.title)}</title>
<desc id="desc">{escape(self.description)}</desc>
<style>{STYLE}</style>
<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" \
orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" class="head"/></marker></defs>
<rect x="0.5" y="0.5" width="{self.width - 1}" height="{self.height - 1}" rx="12" class="bg"/>
{body}
</svg>
""",
            encoding="utf-8",
        )


def overview() -> None:
    svg = Svg(
        1004,
        508,
        "How a sentence travels",
        "A voice client sends audio to Home Assistant; Whisper turns it into text; the "
        "Bartimaeus integration passes the text to bartimaeus serve, which understands it "
        "with fixed phrases, the fast lane or Claude, makes a plan, judges it with the "
        "policy, runs it on Home Assistant and checks the effect; the reply goes back "
        "through Home Assistant, and Piper speaks it.",
    )
    svg.headline(
        "How a sentence travels",
        "Voice or text, through Home Assistant's Assist, to Bartimaeus and back.",
    )
    # Claude, in the cloud.
    svg.rect(760, 16, 228, 56, "cloud")
    svg.text(874, 40, "Claude API", "h", "middle")
    svg.text(874, 59, "Anthropic, in the cloud", "s m", "middle")
    # The voice client.
    svg.box(
        16,
        150,
        150,
        230,
        "cl",
        "Voice client",
        ["Ogion", "the HA app", "a voice satellite", "", "or text typed", "in Assist"],
        muted_from=4,
    )
    # Home Assistant.
    svg.rect(262, 96, 280, 394, "ha")
    svg.text(278, 122, "Home Assistant", "h")
    svg.text(278, 140, "Assist pipeline “Bartimaeus”", "s m")
    svg.box(278, 156, 248, 52, "sp", "Speech to text", ["Whisper, on the PC"])
    svg.box(278, 244, 248, 52, "bt2", "Conversation agent", ["the Bartimaeus integration"])
    svg.box(278, 332, 248, 52, "sp", "Text to speech", ["Piper, on the PC"])
    svg.line(270, 404, 534, 404)
    svg.box(
        278, 422, 248, 56, "ha2", "Devices and their states", ["lights, blinds, heating, locks…"]
    )
    # Bartimaeus.
    svg.rect(652, 96, 336, 394, "bt")
    svg.text(668, 122, "bartimaeus serve", "h")
    svg.text(668, 140, "on the PC, as a service of your user", "s m")
    for x, title, lines in (
        (666, "Fixed phrases", ["yes, no, undo", "no LLM"]),
        (772, "Fast lane", ["HA's recognizer", "a few ms"]),
        (878, "Agent", ["Claude", "2–3 s"]),
    ):
        svg.box(x, 156, 96, 62, "bt2", title, lines, title_cls="h13")
        svg.arrow([(x + 48, 218), (x + 48, 248)])
    steps = (
        (248, [("Plan", "b"), " · checked against the house"]),
        (302, [("Policy", "b"), " · run, confirm, second factor, deny"]),
        (356, [("Execution", "b"), " · one action at a time, checked"]),
        (410, [("Audit log", "b"), " · one line per sentence, on the PC"]),
    )
    for y, words in steps:
        svg.rect(666, y, 308, 36, "bt2")
        svg.text(820, y + 22.5, words, "s", "middle")
    for (y, _), (below, _) in itertools.pairwise(steps):
        svg.arrow([(820, y + 36), (820, below)])
    svg.text(820, 471, "Every plan goes through the same policy.", "s m", "middle")
    # The way of a sentence.
    svg.arrow([(166, 182), (278, 182)])
    svg.text(176, 174, "1 audio", "xs m")
    svg.arrow([(166, 270), (278, 270)], dashed=True)
    svg.text(176, 262, "or typed text", "xs m")
    svg.arrow([(402, 208), (402, 244)])
    svg.text(410, 231, "2 text", "xs m")
    svg.arrow([(526, 262), (652, 262)])
    svg.text(536, 254, "3 the sentence", "xs m")
    svg.arrow([(666, 374), (628, 374), (628, 450), (526, 450)])
    svg.text(548, 468, "4 commands,", "xs m")
    svg.text(548, 482, "then checks", "xs m")
    svg.arrow([(652, 286), (526, 286)])
    svg.text(536, 302, "5 the reply", "xs m")
    svg.arrow([(402, 296), (402, 332)])
    svg.arrow([(278, 358), (166, 358)])
    svg.text(176, 350, "6 spoken reply", "xs m")
    svg.arrow([(926, 156), (926, 72)], dashed=True, both=True)
    svg.text(916, 89, "if needed: the sentence and the catalog, as text", "xs m", "end")
    svg.save("overview.svg")


def six_ways() -> None:
    svg = Svg(
        1004,
        452,
        "Six ways to set Bartimaeus up",
        "Two choices make six configurations: Home Assistant on the same PC as "
        "Bartimaeus or on another computer, and talking through Ogion, through the "
        "Home Assistant app by voice, or typing in Assist. One computer with Ogion is "
        "the default.",
    )
    svg.headline(
        "Six ways to set it up",
        "Two choices: where Home Assistant runs, and how you talk to it.",
    )
    columns = (
        (262, "Ogion", ["always listening for “Bartimeus”"]),
        (510, "Home Assistant app", ["by voice: its mic or wake word"]),
        (758, "Text", ["typed in Assist, browser or app"]),
    )
    for x, title, lines in columns:
        svg.box(x, 80, 236, 58, "cl", title, lines)
    rows = (
        (152, "One computer", ["Home Assistant on the PC", "with Bartimaeus and speech"]),
        (286, "Two machines", ["Home Assistant on its own", "computer; the rest on the PC"]),
    )
    for y, title, lines in rows:
        svg.box(16, y, 232, 122, "ha", title, lines)
    cells = (
        ("The default", "Ogion hears its name and sends", "your voice; replies come aloud"),
        ("Voice from the app", "the PC transcribes the audio;", "Piper reads the reply"),
        ("No speech at all", "no Whisper or Piper needed:", "Bartimaeus answers in writing"),
        (
            "Like 1, across the network",
            "Home Assistant calls the PC",
            "for speech and for Bartimaeus",
        ),
        (
            "Like 2, across the network",
            "the app talks to Home Assistant,",
            "Home Assistant to the PC",
        ),
        ("Like 3, across the network", "only Bartimaeus on the PC;", "no graphics card needed"),
    )
    for i, (title, first, second) in enumerate(cells):
        row, column = divmod(i, 3)
        x, y = columns[column][0], rows[row][0]
        svg.rect(x, y, 236, 122, "nt def" if i == 0 else "nt")
        svg.number(x + 24, y + 26, i + 1)
        svg.text(x + 42, y + 31, title, "h")
        svg.text(x + 16, y + 66, first, "s")
        svg.text(x + 16, y + 85, second, "s")
    svg.text(
        20,
        436,
        "Each one can also use a phone away from home, if Home Assistant is reachable over "
        "HTTPS (planned: only harmless actions from outside).",
        "s m",
    )
    svg.save("six-ways.svg")


def one_computer() -> None:
    svg = Svg(
        1004,
        476,
        "One computer",
        "Home Assistant, bartimaeus serve, Whisper and Piper on the same PC. The phone "
        "or the browser talks to Home Assistant on port 8123; Home Assistant sends audio "
        "to Whisper on 10300, text to speak to Piper on 10200 and sentences to "
        "bartimaeus serve on 8765; bartimaeus serve reads and commands the house over "
        "Home Assistant's WebSocket and calls the Claude API over HTTPS.",
    )
    svg.headline(
        "One computer",
        "Home Assistant, Bartimaeus and speech on the same PC: configurations 1, 2 and 3.",
    )
    svg.rect(760, 16, 228, 52, "cloud")
    svg.text(874, 39, "Claude API", "h", "middle")
    svg.text(874, 57, "in the cloud", "s m", "middle")
    svg.rect(236, 84, 752, 374, "zone")
    svg.text(252, 108, "The PC", "h")
    svg.text(252, 126, "Linux with systemd and Podman; an NVIDIA card makes Whisper fast", "s m")
    svg.box(
        262,
        146,
        240,
        112,
        "ha",
        "Home Assistant",
        ["port 8123", "+ the Bartimaeus integration", "installed, or in a container"],
        muted_from=2,
    )
    svg.box(
        718,
        146,
        246,
        112,
        "bt",
        "bartimaeus serve",
        ["port 8765 · a user service", "fast lane, Claude, policy,", "execution, audit log"],
        muted_from=1,
    )
    svg.arrow([(502, 184), (718, 184)])
    svg.text(516, 176, "sentences · HTTP + secret", "xs m")
    svg.arrow([(718, 222), (502, 222)])
    svg.text(516, 238, "catalog, commands · WebSocket", "xs m")
    svg.box(262, 304, 150, 84, "sp", "Whisper", ["port 10300", "speech to text"], muted_from=1)
    svg.box(432, 304, 150, 84, "sp", "Piper", ["port 10200", "text to speech"], muted_from=1)
    svg.arrow([(320, 258), (320, 304)])
    svg.text(328, 285, "audio", "xs m")
    svg.arrow([(470, 258), (470, 304)])
    svg.text(478, 285, "reply", "xs m")
    svg.box(
        718,
        304,
        246,
        84,
        "nt",
        "On disk",
        ["~/.config/bartimaeus: settings", "~/.local/state/bartimaeus: log"],
    )
    svg.arrow([(841, 258), (841, 304)])
    svg.arrow([(900, 146), (900, 68)], dashed=True, both=True)
    svg.text(892, 100, "HTTPS", "xs m", "end")
    svg.text(
        262,
        420,
        "Everything listens on 127.0.0.1. Home Assistant in a container with a network of its "
        "own reaches the PC as",
        "xs m",
    )
    svg.text(
        262,
        436,
        "host.containers.internal: the setup notices, and moves the services to the PC's "
        "network address.",
        "xs m",
    )
    svg.box(
        16,
        146,
        190,
        96,
        "cl",
        "Phone",
        ["Ogion, or the HA app", "by voice, over Wi-Fi"],
        muted_from=1,
    )
    svg.box(16, 270, 190, 80, "cl", "Browser or app", ["text typed in Assist"])
    svg.arrow([(206, 184), (262, 184)], both=True)
    svg.arrow([(206, 310), (246, 310), (246, 238), (262, 238)], both=True)
    svg.save("one-computer.svg")


def two_machines() -> None:
    svg = Svg(
        1004,
        512,
        "Two machines",
        "Home Assistant on its own computer, with the Bartimaeus integration; "
        "bartimaeus serve, Whisper and Piper on a PC. Across the home network Home "
        "Assistant reaches the PC on ports 8765, 10300 and 10200, and bartimaeus serve "
        "reaches Home Assistant on 8123.",
    )
    svg.headline(
        "Two machines",
        "Home Assistant on its own computer; Bartimaeus and speech on the PC: "
        "configurations 4, 5 and 6.",
    )
    svg.rect(760, 16, 228, 52, "cloud")
    svg.text(874, 39, "Claude API", "h", "middle")
    svg.text(874, 57, "in the cloud", "s m", "middle")
    svg.rect(236, 84, 272, 330, "zone")
    svg.text(252, 108, "Home Assistant's computer", "h")
    svg.text(252, 126, "a mini PC, a Raspberry Pi, HA OS…", "s m")
    svg.box(
        258,
        146,
        228,
        246,
        "ha",
        "Home Assistant",
        [
            "port 8123",
            "+ the Bartimaeus integration",
            "",
            "installed by HACS,",
            "or copied by hand",
        ],
        muted_from=3,
    )
    svg.rect(628, 84, 360, 330, "zone")
    svg.text(644, 108, "The PC", "h")
    svg.text(644, 126, "Linux, systemd, Podman; an NVIDIA card", "s m")
    svg.box(
        650,
        146,
        316,
        64,
        "bt",
        "bartimaeus serve",
        ["port 8765 · fast lane, Claude, policy"],
    )
    svg.box(650, 238, 316, 56, "sp", "Whisper", ["port 10300 · speech to text"])
    svg.box(650, 322, 316, 56, "sp", "Piper", ["port 10200 · text to speech"])
    svg.arrow([(486, 166), (650, 166)])
    svg.text(567, 159, "sentences · 8765", "xs m", "middle")
    svg.arrow([(650, 192), (486, 192)])
    svg.text(567, 207, "WebSocket · 8123", "xs m", "middle")
    svg.arrow([(486, 266), (650, 266)])
    svg.text(567, 259, "audio · 10300", "xs m", "middle")
    svg.arrow([(486, 350), (650, 350)])
    svg.text(567, 343, "reply text · 10200", "xs m", "middle")
    svg.text(567, 400, "the home network", "xs m", "middle")
    svg.arrow([(900, 146), (900, 68)], dashed=True, both=True)
    svg.text(892, 100, "HTTPS", "xs m", "end")
    svg.box(16, 166, 190, 96, "cl", "Phone", ["Ogion, or the HA app", "by voice"], muted_from=1)
    svg.box(16, 290, 190, 80, "cl", "Browser or app", ["text typed in Assist"])
    svg.arrow([(206, 214), (258, 214)], both=True)
    svg.arrow([(206, 330), (258, 330)], both=True)
    svg.text(
        20,
        448,
        [
            ("Firewall:", "b"),
            " on the PC, let Home Assistant's computer reach ports 8765, 10300 and 10200.",
        ],
        "s",
    )
    svg.text(
        20,
        472,
        [
            ("Home network only:", "b"),
            " the secret and the audio travel unencrypted, so keep these ports closed "
            "to the internet.",
        ],
        "s",
    )
    svg.save("two-machines.svg")


def confirmation() -> None:
    you, ha, bartimaeus = 150, 490, 830
    svg = Svg(
        1004,
        652,
        "A command that asks first",
        "You ask to close the kitchen blind. Home Assistant turns the audio into text "
        "and passes it to Bartimaeus. The fast lane understands it; a blind is yellow "
        "for the policy, so Bartimaeus asks and tells Home Assistant to keep listening. "
        "You say yes; Bartimaeus recognizes it by fixed rules, closes the blind, sees it "
        "move and says it is done.",
    )
    svg.headline(
        "A command that asks first",
        "A blind is “yellow” for the policy: Bartimaeus asks, and the microphone stays open.",
    )
    for x, cls, title, sub in (
        (you, "cl", "You", "with Ogion or the HA app"),
        (ha, "ha", "Home Assistant", "with Whisper and Piper"),
        (bartimaeus, "bt", "Bartimaeus", "bartimaeus serve"),
    ):
        svg.box(x - 110, 80, 220, 52, cls, title, [sub], muted_from=0)
        svg.line(x, 132, x, 612, "life")

    def say(y: float, start: float, end: float, words: str) -> None:
        svg.arrow([(start, y), (end, y)])
        svg.text((start + end) / 2, y - 7, words, "s", "middle")

    def note(y: float, first: str, second: str) -> None:
        svg.rect(bartimaeus - 140, y, 280, 46, "bt2")
        svg.text(bartimaeus, y + 19, first, "s", "middle")
        svg.text(bartimaeus, y + 36, second, "s m", "middle")

    say(170, you, ha, "“Close the kitchen blind” (audio)")
    say(206, ha, bartimaeus, "“close the kitchen blind” (text)")
    note(220, "The fast lane understands it.", "A blind is yellow: ask first.")
    say(300, bartimaeus, ha, "“I'll close Kitchen blind. Shall I go ahead?”")
    svg.text((ha + bartimaeus) / 2, 316, "+ keep listening", "xs m", "middle")
    say(342, ha, you, "the question, spoken; the mic stays open")
    say(380, you, ha, "“Yes”")
    say(416, ha, bartimaeus, "“yes”")
    note(430, "An unequivocal yes, by fixed rules,", "without the LLM.")
    say(510, bartimaeus, ha, "close Kitchen blind; is it moving?")
    say(546, ha, bartimaeus, "Kitchen blind: closing")
    say(582, bartimaeus, ha, "“Done: I closed Kitchen blind.”")
    svg.arrow([(ha, 600), (you, 600)])
    svg.text((you + ha) / 2, 593, "spoken", "s", "middle")
    svg.text(
        20,
        638,
        "A doubt (“Pardon?”) runs nothing and asks again; with no answer, the question "
        "expires after 30 seconds.",
        "xs m",
    )
    svg.save("confirmation.svg")


def setup_steps() -> None:
    svg = Svg(
        1004,
        452,
        "The steps of bartimaeus setup",
        "Ten steps: find Home Assistant, sign in, the Claude key, speech, the service, "
        "the integration, the pipeline, roles, fixes and the warm-up. Each step that "
        "changes something asks first.",
    )
    svg.headline(
        "The steps of bartimaeus setup",
        "A conversation in a page on the PC. Each step that changes something asks first.",
    )
    kinds = {
        "ha": "Home Assistant",
        "sp": "this computer",
        "nt": "Claude",
        "bt": "Bartimaeus's own settings",
    }
    steps = (
        (
            "ha",
            "Home Assistant",
            ["found on the network or", "at the usual addresses;", "you pick the house"],
        ),
        (
            "ha",
            "Sign in",
            ["on Home Assistant's own", "page, as an administrator;", "the password stays there"],
        ),
        (
            "nt",
            "Claude key",
            ["in a hidden field, checked", "for free; a new language", "is prepared once"],
        ),
        (
            "sp",
            "Speech",
            ["HA's own, if it has it;", "else Whisper and Piper", "in Podman, after a yes"],
        ),
        (
            "sp",
            "The service",
            ["bartimaeus serve as a", "service of your user;", "at boot, after a yes"],
        ),
        (
            "ha",
            "The integration",
            ["copied, or from HACS;", "Home Assistant restarted", "after a yes"],
        ),
        (
            "ha",
            "The pipeline",
            ["“Bartimaeus”, preferred;", "from here questions", "are asked aloud too"],
        ),
        ("bt", "Roles", ["one for each person", "with a user: adult,", "teen or guest"]),
        ("ha", "Fixes", ["one at a time, each", "after a yes: aliases,", "Assist exposure, risks"]),
        ("bt", "Warm-up", ["say a few names, a yes", "and two noes; nothing", "is run"]),
    )
    width, gap, x0 = 180, 20, 12
    for i, (kind, title, lines) in enumerate(steps):
        row, column = divmod(i, 5)
        x, y = x0 + column * (width + gap), 92 + row * 160
        svg.rect(x, y, width, 118, "nt")
        svg.rect(x, y, width, 8, f"{kind}-k", r=4)
        svg.number(x + 22, y + 32, i + 1)
        svg.text(x + 40, y + 37, title, "h")
        for j, line in enumerate(lines):
            svg.text(x + 14, y + 64 + 17 * j, line, "s")
        if column < 4:
            svg.arrow([(x + width, y + 59), (x + width + gap, y + 59)])
    last = x0 + 4 * (width + gap) + width / 2
    svg.arrow([(last, 210), (last, 231), (x0 + width / 2, 231), (x0 + width / 2, 252)])
    x = 20
    for kind, label in kinds.items():
        svg.rect(x, 404, 14, 14, f"{kind}-k", r=3)
        svg.text(x + 22, 416, label, "s")
        x += 44 + len(label) * 7
    svg.text(
        20,
        440,
        "Run it again at any time: it asks only what is missing or has changed.",
        "s m",
    )
    svg.save("setup-steps.svg")


def main() -> None:
    overview()
    six_ways()
    one_computer()
    two_machines()
    confirmation()
    setup_steps()
    print(f"Written to {OUT}")


if __name__ == "__main__":
    main()
