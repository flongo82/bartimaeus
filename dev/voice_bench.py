"""Replay recorded voice turns through Home Assistant's Assist pipeline (sandbox only).

A voice client such as Ogion prepares a folder with the audio it would send
to Home Assistant and a manifest.json that says what each turn should do:

    [{"dialog": "undo after closing",
      "turns": [{"wav": "01.wav", "said": "Bartimeus, chiudi la tapparella", "expect": "confirm"},
                {"wav": "02.wav", "said": "sì", "expect": "executed"},
                {"wav": "03.wav", "said": "Bartimeus, annulla", "expect": "undo"}]}]

Each dialog is a new conversation, and its turns go in order with the same
conversation ID: "sì" answers the "Confermi?" before it. A turn passes if
Bartimaeus's outcome is the expected one: confirm, confirm_second_factor,
executed, partial, failed, cancelled, denied, reply, undo (the sentence was
taken as an undo) or false_wake (played only with --two-step, see below).
A turn may also give the plan, written as in the eval set, for example
"plan": ["cover.close_cover(cover.tapparella_soggiorno)"]: then the plan
Bartimaeus proposed or ran must do the same.

With --two-step the bench does what a client checking the wake word would do:
speech to text first; then, on a turn that starts with the wake word, the text
without the name goes to Bartimaeus, and a text without the name is a false
wake that goes no further. A turn starts with the wake word unless the reply
before it kept the microphone open ("wake" in the manifest overrides that).
If a turn also has "wav_named", the audio from just before the name, that is
the one played. Here the name is found by Bartimaeus's own `strip_name`; the
client's check may differ.

The outcome comes from the audit log of `bartimaeus serve` (BARTIMAEUS_AUDIT_LOG),
which must run with the same settings, in dry run:

    BARTIMAEUS_ENV=.env.sandbox .venv/bin/python dev/voice_bench.py BENCH_DIR [--two-step]

--stt-only only turns every audio file into text ("wav" and "wav_named"), to
see how speech recognition writes the name: nothing reaches Bartimaeus.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
import wave
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from bartimaeus.config import load_settings
from bartimaeus.dialog import strip_name
from bartimaeus.evals import format_plan, parse_action, plan_matches
from bartimaeus.plan import Action

RATE = 16_000
CHUNK = RATE * 2 // 10  # 100 ms of 16-bit mono audio


@dataclass
class TurnResult:
    dialog: str
    said: str
    expect: str
    wake: bool
    heard: str | None = None
    sent: str | None = None  # what reached Bartimaeus
    outcome: str | None = None
    kind: str | None = None
    speech: str | None = None
    expects: str | None = None
    plan: str | None = None
    expected_plan: str | None = None
    listen: bool = False
    error: str | None = None
    stt_s: float | None = None  # from the end of the audio to the text
    bartimaeus_s: float | None = None  # from the text to the reply
    passed: bool = False


@dataclass
class Run:
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    at: dict[str, float] = field(default_factory=dict)
    audio_end: float | None = None
    error: str | None = None


def read_pcm(path: Path) -> bytes:
    """16 kHz mono 16-bit audio; other formats are converted with ffmpeg."""
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (RATE, 1, 2):
            return wav.readframes(wav.getnframes())
    command = ["ffmpeg", "-loglevel", "error", "-i", str(path)]
    command += ["-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    return subprocess.run(command, check=True, capture_output=True).stdout


class Pipeline:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse, pipeline_id: str, realtime: bool):
        self._ws = ws
        self._pipeline = pipeline_id
        self._realtime = realtime
        self._next_id = 100

    async def run(
        self, start: str, end: str, conversation_id: str | None, *, pcm=b"", text=""
    ) -> Run:
        self._next_id += 1
        message_id = self._next_id
        request: dict[str, Any] = {
            "id": message_id,
            "type": "assist_pipeline/run",
            "start_stage": start,
            "end_stage": end,
            "pipeline": self._pipeline,
            "conversation_id": conversation_id,
            "input": {"sample_rate": RATE} if start == "stt" else {"text": text},
        }
        await self._ws.send_json(request)
        run = Run()
        while True:
            msg = await self._ws.receive_json()
            if msg.get("id") != message_id:
                continue
            if msg["type"] == "result":
                if not msg["success"]:
                    run.error = str(msg["error"])
                    return run
                continue
            event = msg["event"]
            kind, data = event["type"], event.get("data") or {}
            run.events.setdefault(kind, data)
            run.at.setdefault(kind, time.monotonic())
            if kind == "run-start" and start == "stt":
                await self._send_audio(data["runner_data"]["stt_binary_handler_id"], pcm)
                run.audio_end = time.monotonic()
            elif kind == "error":
                run.error = f"{data.get('code')}: {data.get('message')}"
            elif kind == "run-end":
                return run

    async def _send_audio(self, handler: int, pcm: bytes) -> None:
        for i in range(0, len(pcm), CHUNK):
            await self._ws.send_bytes(bytes([handler]) + pcm[i : i + CHUNK])
            if self._realtime:
                await asyncio.sleep(0.1)
        await self._ws.send_bytes(bytes([handler]))  # end of the audio


class Audit:
    """The lines `bartimaeus serve` adds to its audit log during a turn."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = 0

    def mark(self) -> None:
        self._offset = self._path.stat().st_size if self._path.exists() else 0

    def last_entry(self) -> dict[str, Any] | None:
        if not self._path.exists():
            return None
        with self._path.open("rb") as file:
            file.seek(self._offset)
            lines = file.read().decode().splitlines()
        return json.loads(lines[-1]) if lines else None


async def play_turn(
    pipeline: Pipeline,
    audit: Audit,
    result: TurnResult,
    pcm: bytes,
    conversation_id: str | None,
    two_step: bool,
) -> str | None:
    """Plays one turn into `result`; returns the conversation ID to go on with."""
    audit.mark()
    if two_step:
        stt = await pipeline.run("stt", "stt", conversation_id, pcm=pcm)
        result.heard = (stt.events.get("stt-end") or {}).get("stt_output", {}).get("text")
        result.stt_s = _between(stt.audio_end, stt.at.get("stt-end"))
        if stt.error or result.heard is None:
            result.error = stt.error or "no text"
            return conversation_id
        text = result.heard
        if result.wake:
            stripped = strip_name(text)
            if stripped == text:
                result.outcome = "false_wake"
                return conversation_id
            if result.expect == "false_wake":
                # Someone else's conversation, recorded by mistake: it stops here
                # even if the check lets it through, so it never reaches Claude.
                result.outcome = "name_found"
                return conversation_id
            # The name alone still goes, for "Dimmi.".
            text = stripped or text
        result.sent = text
        run = await pipeline.run("intent", "intent", conversation_id, text=text)
        started = run.at.get("intent-start")
    else:
        run = await pipeline.run("stt", "intent", conversation_id, pcm=pcm)
        result.heard = (run.events.get("stt-end") or {}).get("stt_output", {}).get("text")
        result.sent = result.heard
        result.stt_s = _between(run.audio_end, run.at.get("stt-end"))
        started = run.at.get("stt-end")
    result.bartimaeus_s = _between(started, run.at.get("intent-end"))
    if run.error:
        result.error = run.error
    output = (run.events.get("intent-end") or {}).get("intent_output") or {}
    plain = output.get("response", {}).get("speech", {}).get("plain", {})
    result.speech = plain.get("speech")
    result.expects = _extra_data(plain).get("expects")
    result.listen = output.get("continue_conversation") is True
    if entry := audit.last_entry():
        result.outcome, result.kind = entry.get("outcome"), entry.get("kind")
        actions = (entry.get("plan") or {}).get("actions") or []
        if actions:
            result.plan = format_plan(_action(a) for a in actions)
    return output.get("conversation_id") or conversation_id


def _action(entry: dict[str, Any]) -> Action:
    return Action(
        entry["domain"], entry["service"], tuple(entry["entity_ids"]), entry.get("data") or {}
    )


async def transcribe(
    pipeline: Pipeline, bench: Path, dialogs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """What speech recognition writes for every audio file of the bench."""
    texts = []
    for dialog in dialogs:
        print(dialog["dialog"])
        for turn in dialog["turns"]:
            print(f"  «{turn['said']}»")
            entry = {"dialog": dialog["dialog"], "said": turn["said"]}
            for key in ("wav", "wav_named"):
                if key in turn:
                    run = await pipeline.run("stt", "stt", None, pcm=read_pcm(bench / turn[key]))
                    output = (run.events.get("stt-end") or {}).get("stt_output", {})
                    entry[key] = {"file": turn[key], "text": output.get("text"), "error": run.error}
                    print(
                        f"      {key}: «{output.get('text')}»"
                        + (f" {run.error}" if run.error else "")
                    )
            texts.append(entry)
    return texts


def _extra_data(plain: dict[str, Any]) -> dict[str, Any]:
    """Bartimaeus's extra data: JSON text now, an object in older versions."""
    extra = plain.get("extra_data")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            return {}
    return extra if isinstance(extra, dict) else {}


def _between(start: float | None, end: float | None) -> float | None:
    return round(end - start, 2) if start is not None and end is not None else None


def _passed(result: TurnResult) -> bool:
    if result.expected_plan is not None:
        expected = [parse_action(a) for a in result.expected_plan.split(" + ")]
        actual = [parse_action(a) for a in result.plan.split(" + ")] if result.plan else []
        if not plan_matches(actual, expected):
            return False
    if result.expect == "undo":
        return result.kind == "undo"
    return result.outcome == result.expect


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("bench", type=Path, help="folder with manifest.json and the audio")
    parser.add_argument("--two-step", action="store_true", help="check the name, then the text")
    parser.add_argument("--pipeline", default="Bartimaeus", help="Assist pipeline name")
    parser.add_argument("--realtime", action="store_true", help="send audio at its own pace")
    parser.add_argument("--save", type=Path, help="save the results as JSON")
    parser.add_argument("--stt-only", action="store_true", help="only speech to text, every wav")
    args = parser.parse_args(argv)

    settings = load_settings()
    url, token = settings.require_ha()
    if settings.audit_path is None:
        sys.exit("The audit log is off: the bench needs it to see Bartimaeus's outcome.")
    dialogs = json.loads((args.bench / "manifest.json").read_text())
    audit = Audit(settings.audit_path)
    results: list[TurnResult] = []
    async with aiohttp.ClientSession() as http, http.ws_connect(settings.ha_websocket_url) as ws:
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": token})
        if (await ws.receive_json()).get("type") != "auth_ok":
            sys.exit(f"Home Assistant at {url} refused the token.")
        await ws.send_json({"id": 1, "type": "assist_pipeline/pipeline/list"})
        pipelines = (await ws.receive_json())["result"]["pipelines"]
        found = [p["id"] for p in pipelines if p["name"] == args.pipeline]
        if not found:
            sys.exit(f"No Assist pipeline called {args.pipeline!r}.")
        pipeline = Pipeline(ws, found[0], args.realtime)
        if args.stt_only:
            texts = await transcribe(pipeline, args.bench, dialogs)
            if args.save:
                args.save.write_text(json.dumps(texts, ensure_ascii=False, indent=1))
            return 0
        for dialog in dialogs:
            conversation_id, listen = None, False
            print(dialog["dialog"])
            for turn in dialog["turns"]:
                if turn["expect"] == "false_wake" and not args.two_step:
                    # Without the name check it would reach the agent: nothing to learn.
                    print(f"  - «{turn['said']}»: false wake, only with --two-step")
                    continue
                result = TurnResult(
                    dialog["dialog"], turn["said"], turn["expect"], turn.get("wake", not listen)
                )
                if "plan" in turn:
                    result.expected_plan = " + ".join(turn["plan"])
                wav = turn.get("wav_named", turn["wav"]) if args.two_step else turn["wav"]
                pcm = read_pcm(args.bench / wav)
                conversation_id = await play_turn(
                    pipeline, audit, result, pcm, conversation_id, args.two_step
                )
                listen = result.listen
                result.passed = _passed(result)
                results.append(result)
                _print(result)
    passed = sum(r.passed for r in results)
    print(f"\n{passed}/{len(results)} turns as expected.")
    if args.save:
        args.save.write_text(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=1))
    return 0 if passed == len(results) else 1


def _print(r: TurnResult) -> None:
    mark = "✓" if r.passed else "✗"
    timing = f"stt {r.stt_s} s, Bartimaeus {r.bartimaeus_s} s"
    got = r.kind if r.expect == "undo" else r.outcome
    print(f"  {mark} «{r.said}» → heard «{r.heard}»" + (" (wake)" if r.wake else ""))
    print(f"      {got} (expected {r.expect}) · {timing}")
    if r.expected_plan is not None:
        print(f"      plan {r.plan} (expected {r.expected_plan})")
    if r.speech:
        print(f"      «{r.speech}»" + (f" · expects {r.expects}" if r.expects else ""))
    if r.error:
        print(f"      error: {r.error}")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
