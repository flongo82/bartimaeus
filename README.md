# Bartimaeus

Agentic voice assistant for Home Assistant: you call it by name, talk to it in the language of the house, and it works out what to do from the devices in your home, asking for confirmation when in doubt.

To install it and look after it, see the **[user guide](guide/README.md)**: the possible architectures, the installation and the configuration. This README is for developers.

## Status

**Phase 1, text brain: in progress.** Already there:

- **Capability catalog.** Bartimaeus connects to Home Assistant, reads floors, areas, devices, entities and services, and stays up to date when you add or change something.
- **Agent** (Claude). It understands the request and proposes a plan of actions.
- **Fast lane.** Simple commands ("turn off the kitchen light", "living room blind to 30%") are recognized by Home Assistant in a few milliseconds, without an LLM. The resulting plan goes through the same policy and the same confirmations as the agent's.
- **Safety policy** with roles. It decides whether to run, ask for confirmation, or ask for a second factor as well. Green actions (a light) run at once; stopping (a blind, music, a vacuum) never waits for a yes, not even at night, on many devices or on a guess, unless what is stopped is red in itself, like a garage door. On sensitive actions it does not go by guesswork: if the agent had to make assumptions, it refuses them. It is configured in [`src/bartimaeus/data/policy.toml`](src/bartimaeus/data/policy.toml).
- **Spoken confirmations.** "Yes" and "no" are interpreted with fixed rules, without an LLM. Only an unequivocal answer counts: a question ("Are you sure?") never confirms, and Bartimaeus asks again. It asks again, once, also after an answer that says both yes and no, or a word or two that are neither: most likely speech recognition got it wrong.
- **Execution with verification.** Confirmed actions go to Home Assistant one at a time, and Bartimaeus checks that every device reacts before sending the next. At the first error, or the first device that does not react, it stops and says what it did and what it did not. "Done" is said only of what was seen changing.
- **Undo.** "Undo" puts back what the last command changed, and only that: it is a plan like the others, which goes through the policy and asks for confirmation wherever the command itself would.
- **House check.** `bartimaeus verify` reports what to fix in HA so that Bartimaeus understands well and the policy recognizes the sensitive devices.
- **Audit log.** Every sentence ends up in a local JSONL file: who, what, plan, policy decision, outcome, and the state of the devices before and after.
- **Terminal chat.** In dry-run mode it shows what Bartimaeus would do without running anything; with `--execute` it really acts.
- **Home Assistant integration.** Bartimaeus can be the conversation agent of an Assist pipeline: typed in the HA app, or spoken to any Assist client and turned into text by Home Assistant (see [Home Assistant integration](#home-assistant-integration)).
- **Guided setup.** `bartimaeus setup` installs and connects everything from a page on this computer, as a conversation: Home Assistant, the Claude key, speech, the service, the integration, the pipeline, the roles and a short warm-up of speech recognition (see [Guided setup](#guided-setup)).
- **Two languages.** Italian and English; Bartimaeus speaks the language set in Home Assistant (see [Languages](#languages)).
- **Eval set.** Over 100 cases in Italian, including ambiguous, dangerous or nonsensical sentences, attempts to get around the rules, different roles and multi-turn conversations. It measures a model's correctness, latency and cost.

## Installation (development)

On Ubuntu and Debian, Python's `venv` module comes apart: `sudo apt install python3-venv` first.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env   # then fill in the variables you need
```

For the chat, `ANTHROPIC_API_KEY` is enough. To connect to a real Home Assistant, run `bartimaeus setup` (see [Guided setup](#guided-setup)), or put `HA_URL` and `HA_TOKEN` in `.env`.

## Guided setup

```bash
.venv/bin/bartimaeus setup
```

It opens a page on this computer and goes through the installation as a conversation, in the browser's language. Nobody writes or edits a file. The page listens only on `127.0.0.1` (port 8766, `--port` to change it) and opens only through the link `setup` prints, which carries a random key made for this run; `--no-browser` prints the link without opening it. The steps:

1. **Home Assistant.** It looks for Home Assistant on the network (mDNS) and at the usual addresses, and asks which one is the house; if it finds none, it asks the address.
2. **Sign in.** "Sign in with Home Assistant" opens Home Assistant's own sign-in page: the user signs in there, with an administrator user. Bartimaeus never sees the password; it keeps the refresh token Home Assistant gives it, and from then on asks for a new access token when the old one expires.
3. **Claude key.** It asks the API key in a hidden field, and checks it with a request that costs nothing. If the house speaks a language Bartimaeus does not have yet, it then prepares it with Claude, once: Bartimaeus's words (see [Languages](#languages)) and the setup's own sentences, which Claude translates from the English ones and the setup checks (the same keys, each sentence with the same placeholders), asking once more with the reason if they fail. From there the page speaks the house's language, unless the browser asked for one the setup has.
4. **Speech.** If Home Assistant already has speech to text and text to speech for its language, they are used. Otherwise, with the user's yes, it sets up Whisper and Piper as Podman containers on this computer (Quadlet units, on the GPU if there is one); Piper's voice is the one the setup's sentences name for the house's language, or else one of Piper's own list for that language, of medium quality and of its region first and adds them to Home Assistant through the Wyoming integration. That Whisper, on the card, is told the words to expect, made from the house (`speech_hints.py`): the yes, no and cancel of its language, then the rooms, the floors and the names and aliases of the devices people call by name, cut at about 200 tokens. They go in a file in Whisper's data folder, and Bartimaeus keeps the same list for its echo check. When the house's names change, running `setup` again updates the file and restarts Whisper. (Whisper 3.11 can also read the names from Home Assistant by itself, but it needs a long-lived administrator token of its own: the setup does not make one.)
5. **The service.** It makes a new secret and installs `bartimaeus serve --execute` as a user service (systemd), started now. With the user's yes it also starts when the computer does, before anyone signs in (systemd's lingering).
6. **The integration.** If Home Assistant runs on this computer, it copies the integration into its configuration folder and restarts it. Otherwise, if Home Assistant has HACS, it offers to add this repository to HACS's custom repositories and download Bartimaeus (the repository has the `hacs.json` HACS looks for); in HACS nothing else changes. If the user says no, or HACS fails, or there is no HACS, the files come from the user, with HACS or by copying `custom_components/bartimaeus` into Home Assistant's configuration, and the setup reads HACS's list or the integration's presence to see when they are there. Then it restarts Home Assistant, with the user's yes. When the integration is already there, the setup brings it up to date, after a yes, the way it came: it copies the new files on the same computer, has HACS download its new version, or asks the user to copy the folder again when the version in Home Assistant's manifest is older. Then it adds it, with the address of the service and the secret. An integration set up by hand is replaced only with the user's yes.
7. **The pipeline.** It creates or updates an Assist pipeline called "Bartimaeus", with the speech of step 4 and "Prefer handling commands locally" off, and makes it the preferred one. From here on, the questions that can be answered aloud (a yes or a no, a choice among a few) are also asked by voice, if the page speaks the house's language: the next sentence anyone says to Bartimaeus is answered with the question, and the one after it is the answer; whoever spoke first keeps the conversation. The page shows everything, and the first answer counts, aloud or written. Those sentences are only answers: nothing is planned or executed (`setup_voice.py`).
8. **Roles.** For each person of Home Assistant with a user: administrators are offered the top role of the policy, the others choose from the list. The choice is saved, not written into `policy.toml`. Running `setup` again asks whether to change anyone's role, one person at a time.
9. **Fixes**, one at a time, each applied only after a yes; a no is saved and never asked again. What `bartimaeus verify` points out, in this order:
   - "Prefer handling commands locally" on in another pipeline that uses Bartimaeus: turned off;
   - a device whose name suggests more than the policy thinks ("Boiler plug" is a switch, so green): taken as the colour its name suggests. Saved in Bartimaeus's settings, not in Home Assistant; the policy's own `[risk.entities]` wins;
   - covers without a type: the ones that are a garage, a gate or a door take the policy's risk for that kind;
   - one name for more than one device in a room: the user picks the one said by voice, the others are hidden from Assist;
   - devices Assist does not recognize by name: the name goes back among their aliases;
   - names hard to say (a brand, a code, an identifier, words in another language): an alias, proposed by Claude a few devices at a time, or written by the user. Every alias is checked first: a few words, none of those faults, not a name already used in that room.

   In Home Assistant the setup changes only aliases and what is exposed to Assist: rooms, names and "Show as" stay as the user set them.
10. **Warm-up** (optional, a couple of minutes). The page lists a few names of the house, chosen to cover as many of their words as possible, then a yes and two noes. The user says them one at a time to Assist, with the "Bartimaeus" pipeline. For each one, `serve` compares what speech recognition wrote with what was asked, and the page shows it. Where a name came out different ("tapparela" for "tapparella"), or a yes or a no did not sound like one, the correction goes into the house memory, trusted at once (see [Fast lane](#fast-lane)). For names, only pieces alike enough are learned, and none shorter than five letters, which could be another word ("luci" for "luce"). During the warm-up nothing is executed. Only the first person who speaks is part of it; the rest of the house is answered as usual. It ends after the last sentence, with the button on the page, or after 10 minutes.

**Where Home Assistant reaches this computer.** With Home Assistant on another computer, the services listen on this computer's address towards it. With Home Assistant on this computer they listen on `127.0.0.1` only, unless Home Assistant runs in a container with a network of its own (Podman's default, or Docker without `--network=host`): there `127.0.0.1` is the container itself. The setup finds it out from Home Assistant's own forms, which say when they cannot connect: then the services listen on the computer's network address, and Home Assistant gets `host.containers.internal`, `host.docker.internal` or that address, whichever it reaches first. On a firewall between two computers it says which port to let through.

What `setup` saves goes in `~/.config/bartimaeus/` (`XDG_CONFIG_HOME`): `settings.json`, and `secrets.json` readable only by the user, with the refresh token, the Claude key and the secret. Every command reads them; `HA_URL`, `HA_TOKEN`, `ANTHROPIC_API_KEY` and `BARTIMAEUS_SECRET` in the environment or in `.env` win over them. Running `setup` again asks only what is missing or changed.

## Commands

```bash
.venv/bin/bartimaeus chat --sample-house --details               # talk to Bartimaeus (dry run)
.venv/bin/bartimaeus chat --sample-house --role teen             # ...with a teen's permissions
.venv/bin/bartimaeus catalog --sample-house                      # the catalog as the agent sees it
.venv/bin/bartimaeus search blinds --area "living room"          # search HA's catalog
.venv/bin/bartimaeus watch                                       # changes in HA as they happen
.venv/bin/bartimaeus verify                                      # what to fix in HA: names, areas, types
.venv/bin/bartimaeus chat --execute --details                    # really runs on HA (asks for confirmation at start)
.venv/bin/bartimaeus log -n 20                                   # the last 20 sentences of the audit log
.venv/bin/bartimaeus report --days 7                             # the last week, summed up
.venv/bin/bartimaeus lane                                        # the fast lane on commands made from the house's names (free)
.venv/bin/bartimaeus serve                                       # answer Home Assistant's Assist (dry run)
```

With `--sample-house`, a sample house included in the project ([`sample_house.json`](src/bartimaeus/data/sample_house.json)) is used instead of Home Assistant. It has two floors, blinds, lights, a thermostat, a lock and a garage door, and its names are Italian. Confirmed actions change its simulated state, so later sentences see the updated house; nothing reaches Home Assistant.

In the chat, `--details` shows the plan, the policy decision with its reasons, the timings, the tokens used and the cost. `/quit` (or `/exit`) quits, `/new` starts the conversation over. A request for confirmation expires after 2 minutes (`--confirm-timeout SECONDS` to change it); with `serve`, after 30 seconds. `--role` sets who is speaking (`adult`, `teen`, `guest`; default `adult`) and `--area` the room they speak from.

### Execution, verification and undo

Connected to Home Assistant, the chat runs nothing until you add `--execute`. With `--execute` it asks at start for a confirmation that names the HA it is connected to, so you don't act on the wrong house. The real second factor (a notification on an adult's phone) is not there yet, so with `--execute` red actions are denied. On the sandbox HA, `--terminal-second-factor` simulates it with a question in the terminal; on the real house it makes no sense, because the one answering would be the same person who just said yes.

The actions of a plan go out one at a time. After each one Bartimaeus follows HA's events and checks that the state changes as expected, for at most 3 seconds, before sending the next: the next action may depend on it, and "turn on the kitchen light and turn off the ceiling light" must not leave the room dark. It does not wait for the end of the travel: a blind that has started closing counts as a success. For locks, doors and gates it says so ("Garage door hasn't finished moving yet: check that it gets all the way"). If a device does not respond or HA refuses a command, it says so ("Kitchen blind didn't respond"). If HA does not answer at all, it says it does not know whether the command arrived. At the first error, or the first device that does not react, it stops, so that only part of the plan is not left silently done; such a turn has its own outcome, `partial`.

What HA answered and what was seen are kept apart, in the reply, in the audit log and in what the agent is told. A device that was already as requested shows nothing, whatever HA answers: Bartimaeus says "Kitchen light was already as you asked", not "Done". A service whose effect the state cannot show (stopping a blind, a script) is said as such: "I sent the command to Kitchen blind, but I couldn't check that it worked". The same for a device whose state Home Assistant only assumes (`assumed_state`, as for a blind on radio remote control, or a group with such a member): its state is the last command sent, not the device, so Bartimaeus never says it was already as asked, nor that it worked.

The question says what would make the yes uninformed: what the agent had to guess, before the plan ("You didn't say which light: I picked the only one that is off. I'll turn on Bedside lamp. Shall I go ahead?"), a value outside its usual range ("I'll set Home thermostat to 30 degrees. Note: 30 is outside the usual range, 16 to 26. Shall I go ahead?") or quiet hours. While a plan waits for confirmation, only an unequivocal yes runs it. A question is never an answer, and a doubt ("Are you sure?", "Pardon?") runs nothing and keeps the plan on hold: "I haven't done anything yet. I'll close Kitchen blind. Shall I go ahead? Please answer yes or no." So does, once, a word or two that is neither yes nor no, which by voice is most often a yes or a no misheard: "I didn't catch that. I'll close Kitchen blind…". A second one, or a longer sentence, goes to the agent and drops the plan.

"Undo", "go back" or "put it back as it was" put back what the last command changed, within 10 minutes. They are fixed phrases, recognized without an LLM. From the state before, Bartimaeus builds a plan like the agent's: it validates it and judges it with the policy. Where the policy asks for confirmation, so does the undo: "To undo the last command: I'll set Kitchen blind to 80%. Shall I go ahead?". Where a command runs without asking (a light), its undo runs at once too, so that putting right a command misheard does not hang on a spoken yes, the answer most easily misheard. Undoing a locked door means unlocking it, so the second factor is needed. What gets restored: on/off and brightness, positions, modes and temperatures, locks, valves and volume, but only what the command changed. A command that set the thermostat to 22 °C undoes the temperature, not the cooling mode someone chose later from the app. If someone else changed the very thing Bartimaeus commanded, after it, the device is left as it is and Bartimaeus says why. What cannot be put back is said out loud: a color, a paused track, a script that already ran.

### House check

Bartimaeus reads everything from Home Assistant, so it understands the house as well as HA describes it. `bartimaeus verify` reads the catalog without changing anything and reports what is worth fixing, with the remedy:

- **Safety.** Devices whose name suggests something more sensitive than the policy sees. For example a gate driven by a relay registered as a switch, which for the policy is green, or a heater's plug. Then blinds without a type: if one is a garage door or a gate, the policy does not know. For these it proposes the line to add to the policy. Finally, Assist pipelines that use Bartimaeus with **Prefer handling commands locally** on: through them Home Assistant runs the simple commands itself, around the policy.
- **Understanding.** Devices without an area; names that are hard to say, that is generic ("Light 7"), with the brand ("Shelly 1PM"), with a code, or (in an Italian house) in English; the same name for several devices in the same area or for several areas.
- **Fast lane.** Entities that Assist does not recognize by name, because the name is missing from the aliases.

These are heuristics: they report what probably needs fixing. Exceptions already written in the policy count as decisions taken and are no longer reported. It exits with code 1 if there is something to fix for safety. With `--sample-house` it works on the sample house.

### Fast lane

Connected to Home Assistant, the chat first tries HA's sentence recognizer, the one Assist uses, which answers in 5–30 ms, in the language Bartimaeus speaks. It uses it only to understand the sentence, never to run it. If HA recognizes a simple command, Bartimaeus makes a plan of it without calling the agent; otherwise the sentence goes to the agent, which takes 2–3 seconds. The lane handles turn on/off, open/close, brightness, blind position, temperature and scenes, on lights, plugs, fans, blinds, thermostats and TVs.

Home Assistant loads a language's sentences the first time it is asked to recognize one: on a small computer that took 7 seconds. So `chat` and `serve` ask it once when they start, without waiting for the answer, and the first command of the day is as fast as the others.

It is cautious on purpose: any doubt and the agent decides. These go to the agent:

- questions, negations, conditions and times ("not", "if", "in 5 minutes", "instead"...), unless the word is a piece of a misheard name (below);
- sentences recognized only in part. With two exceptions. A name said in full, like "la lampada del comodino" for the device called "Lampada comodino", is put as it is written and HA is asked once more: the words of the name are all there, in their order, with only linking words between them ("di", "del", "della"...), so nothing is guessed and no question is added. And when speech recognition got a name wrong: the stretches HA did not understand, of one word or up to three, that are close to a word of the house's names ("tappadelle", "dampparella", "se renda") are put right and HA is asked once more. They are compared without the spaces between them, as written and as they sound: each language pack has a few `sound_rules` for that (in Italian double letters sound almost single, so "se renda" and "serranda" are close). A word that would send the sentence to the agent can be part of such a stretch: "abbassa la se renda" holds "se" ("if"), but as a piece of "serranda", not as a condition. The guess becomes an assumption of the plan, said in the question ("I took “tappadelle” for “tapparella”"), so the policy always asks for confirmation and allows nothing red on it. The answer is remembered in the house memory, one file for each Home Assistant in `XDG_STATE_HOME/bartimaeus/`: after two yeses to commands that needed the same correction, it is put right before asking HA and is no longer a guess; a no forgets it. The agent says the same in its plan (which words it read as which names), checked against the sentence and the house's names before anything is learned, and the house learns the same way how speech recognition writes "yes" and "no" in answer to a confirmation. What the warm-up of `bartimaeus setup` teaches is trusted at once;
- sentences without an area ("turn on the light"), until it is known which room the user is speaking from (Phase 2);
- sensitive devices, that is locks, alarms, valves, garage doors, gates and doors;
- a name shared by several devices;
- custom sentences and HA automations.

Then, at the next sentence, the agent is told what was done without it. In a measurement on the sandbox HA (Home Assistant 2026.11.1, the sample house in Italian), the lane took 27 of 103 sentences of the eval set and got none of them wrong. The script for that measurement is not in the repository yet, and `bartimaeus evals` runs without the lane, because the sample house has no HA to recognize sentences: take the number as an indication, not as a result anyone can repeat. What can be repeated on any house is `bartimaeus lane`: it makes, from the house's own names, the commands to turn each light, switch and fan on and off and to open and close each cover, by name and by alias, and with the name heard wrong (a double letter lost, a word split in two, a hard sound softened), and tries them on the lane. Only Home Assistant's recognizer sees them: nothing runs and Claude is not called. It says, for each kind of sentence, how many the lane took right, took wrong and left to the agent, and why. On the sandbox HA with the sample house: 52 of 60 taken right, none wrong; the 8 left were all for a device whose name was missing from its aliases, which `verify` and the setup point out. HA recognizes a device by name only if it is exposed to Assist and its aliases include the name too. `--no-fast-lane` sends everything to the agent, for comparison.

### Audit log

Every sentence adds a line to `~/.local/state/bartimaeus/audit.jsonl`, a file only you can read. The line holds time, session, role, area, language, sentence, reply, plan, policy decision with its reasons, second factor and outcome, with the state of every device before and after. For the agent it also records timings, tokens and cost; for the fast lane, the recognized intent if it was used, the reason if not, the words it put right, and the sentence as it asked it again when a name was said in full. `bartimaeus log` shows the last lines. `bartimaeus report` (`--days N` for the last days only) sums the log up for the house: how many commands the fast lane took and how fast, the agent's times and cost, why the lane left a command to the agent, how many confirmations were refused, by where the plan came from, and which names were put right (guessed by the lane, taken from the house memory, read by the agent). To move it: `BARTIMAEUS_AUDIT_LOG=path`; to turn it off: `BARTIMAEUS_AUDIT_LOG=no`.

Codes are never written: a parameter named `code`, `pin`, `password` or `passcode` is masked, in the plan and wherever its value appears in the sentence or the reply.

### What leaves the house

The audit log stays on this computer. What goes to the Claude API, at every sentence the agent handles: the sentence; the date and time, and the room it comes from when known; the catalog (names, aliases, areas, floors, types and available actions of the entities Bartimaeus sees); in a house with up to 60 entities, their current state; and the conversation so far, which grows with every turn of the session until `/new`. The yes/no answers do not reach Claude, only their outcome, and neither do "thanks", "ok", the name alone or a sentence that only repeats the speech hints; a sentence handled by the fast lane reaches it as a note, together with the next sentence it handles. With `BARTIMAEUS_EXPOSURE=assist`, only the entities exposed to Assist are sent.

Bartimaeus never receives audio: through Home Assistant, speech becomes text in the Assist pipeline. With Whisper on your own computer, as in the sandbox, the audio stays in the house; with a cloud speech service it does not. Between Home Assistant and `bartimaeus serve` there is only text, on this computer unless you move the service elsewhere.

## Home Assistant integration

Bartimaeus can be the conversation agent of an Assist pipeline. Whatever reaches Assist, typed in the app or spoken to a phone or a satellite and turned into text by Home Assistant, goes to Bartimaeus as text, and the reply goes back the same way.

```
client (HA app, satellite, phone) ─► Home Assistant: Assist pipeline, speech to text
                                       └─► integration custom_components/bartimaeus
                                             │ HTTP, with the shared secret
                                             ▼
                                     bartimaeus serve: plan, policy, confirmations, audit log
                                             │ WebSocket, with HA_TOKEN
                                             ▼
                                     Home Assistant: catalog, commands, checks
```

The integration decides nothing. It sends `bartimaeus serve` the sentence, the conversation, the language, the HA user who is speaking, the device and its room, and says what Bartimaeus answers. When a question waits for its answer ("Shall I go ahead?"), it tells Assist to keep listening.

```bash
.venv/bin/bartimaeus serve              # dry run: nothing really runs, and it says so to each speaker the first time
.venv/bin/bartimaeus serve --execute    # confirmed actions really run
```

`bartimaeus setup` does all of this (see [Guided setup](#guided-setup)). By hand:

1. Put a long random secret in `.env` as `BARTIMAEUS_SECRET` (`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`) and start `bartimaeus serve`.
2. Copy [`custom_components/bartimaeus`](custom_components/bartimaeus) into the `custom_components` folder of Home Assistant's configuration, and restart HA.
3. Settings → Devices & services → Add integration → Bartimaeus: the address (`http://127.0.0.1:8765` if HA runs on the same computer) and the secret.
4. Settings → Voice assistants: choose Bartimaeus as the conversation agent of a pipeline, and leave **Prefer handling commands locally** off. With it on, Home Assistant runs the simple commands itself, without Bartimaeus's policy and confirmations: Bartimaeus already has its own fast lane, which goes through them. `bartimaeus verify` reports the pipelines where it is on.

`serve` waits for Home Assistant if it is not up yet, and connects again when Home Assistant restarts or the network to it drops: it can run as a service, also on another computer than Home Assistant. Meanwhile it says it cannot answer, without asking the agent, and a confirmation on hold keeps waiting until it expires. Only a token Home Assistant no longer accepts stops it.

What keeps it safe:

- `serve` listens on 127.0.0.1 unless `--host` says otherwise, and then it warns that the secret travels unencrypted. Every request needs the secret, compared in constant time; without it there is only a 401.
- Home Assistant says who is speaking, the policy decides what they may do. The role comes from the `[users]` table of the policy, by HA user ID; whoever is not there gets `default_role` (guest), and so do voice satellites, which speak for no user. The first time an unknown user speaks, the log shows their ID.
- A conversation belongs to the user, device and language that started it: the same conversation ID from anyone else starts another conversation, so nobody can answer someone else's confirmation. It is forgotten after 10 minutes of silence.
- Some clients lose the conversation ID between a question and its answer (Home Assistant's Android app did, with replies it could not read). A sentence that starts a new conversation goes to the question still waiting from the same user, device and language: a confirmation until it expires, a question of the agent for 30 seconds. A speaker Home Assistant names neither by user nor by device never joins another conversation.
- There is no second factor yet, so red actions are denied. A confirmation expires after 30 seconds (`--confirm-timeout`).
- The text of a sentence does not go into the service's log, which may be read by more people: it is in the audit log, with the codes masked.
- If Bartimaeus does not answer, the integration says so; if it refuses the secret, Home Assistant asks for the new one.

If the speech service takes a list of words to expect (Whisper's `--initial-prompt`, with the names of the house), give Bartimaeus the same list as `BARTIMAEUS_SPEECH_HINTS`. With the Whisper that `bartimaeus setup` installs this happens by itself: see [Guided setup](#guided-setup). On a cough or a noise Whisper may write a piece of that list instead of nothing ("Kitchen, Living room, Garage."). With the list, a sentence made only of two or more of those hints, in their order, counts as not understood: the agent is not asked, and a confirmation on hold is asked again once. One hint alone ("Yes.", "Kitchen.") is always taken as said, and so is the answer to a question of the agent.

Bartimaeus answers in the pipeline's language if it speaks it (the languages it comes with, and those prepared for the house), otherwise in its own. The integration is tried on the sandbox HA, below; it has no automatic tests, because the project's tests do not install Home Assistant.

For voice clients, such as a phone app with its own wake word:
- a sentence may start with the name ("Bartimeus, …", even as speech recognition writes it, "Bartimaus"), after one or two short words at most: Bartimaeus leaves it out. The name alone gets "Dimmi." ("I'm listening.") and the microphone stays open, while a confirmation waiting for its answer keeps waiting;
- "thanks", "ok" and the like get a short answer without the agent, unless they answer one of its questions;
- the reply's `extra_data` (in `intent_output.response.speech.plain` of the pipeline's `intent-end` event) holds, as JSON text, Bartimaeus's `outcome` and what it `expects` next: `yes_no` (a confirmation), `answer` (any other question) or `nothing`; for example `{"outcome":"confirm","expects":"yes_no"}`. A client can use it to wait less for the end of a yes than of a whole sentence. It is text, not an object, because some clients (Home Assistant's Android app) read every value there as a string and drop a reply that has an object in it.

Deciding whether a sentence came from a false wake-up is up to the client: Home Assistant does not tell an agent whether the text followed a wake word, was typed, or came from a satellite that strips the wake word itself.

## Languages

Bartimaeus speaks the language of the house:

1. `BARTIMAEUS_LANGUAGE`, if set (for example `it` or `en`);
2. otherwise Home Assistant's language setting (Settings → System → General);
3. with `--sample-house`, the sample house's language, Italian.

Bartimaeus comes with Italian (`it`) and English (`en`). A region is ignored: `en-GB` is English. If the house speaks another language, `chat` and `serve` prepare it the first time, with Claude (the model in `BARTIMAEUS_MODEL`): about a minute, once. The new pack is checked like the others, and more (the same action sentences as English, every sentence saying what the English one says, no word both a yes and a no); if it fails, Claude is told why and tries once more. It is kept in `XDG_STATE_HOME/bartimaeus/languages/` and used from then on. Nobody writes or corrects it. `bartimaeus setup` prepares it right after the Claude key, together with its own sentences, kept in the `setup` folder next to it.

The language covers what Bartimaeus says, the words it listens for (yes and no, undo, the words that send a sentence to the agent), the words a catalog search knows ("blinds", "lights") and the vocabulary `verify` uses to judge names. Everything else is in English: code, logs, the command line and the agent's instructions.

There are no words of any language in the code. Each language is a pack: a JSON file in [`src/bartimaeus/languages/packs/`](src/bartimaeus/languages/packs), with word lists, fixed sentences and sentence templates. The code holds only what is the same in every language: which placeholder gets which value, when a plural is needed. A pack is checked when it is read (every entry there, every template with only the placeholders it may use), and one that fails is not used. [`base.py`](src/bartimaeus/languages/base.py) describes its shape.

The sample house and the eval set are in Italian: device names, sentences and expected replies. The eval set says so with `language = "it"`, and its cases test the Italian pack.

## Sandbox Home Assistant

To try Bartimaeus on a real Home Assistant there is a script that runs one with Podman, rootless and without Docker, as a systemd service of your user. It uses the official image and the Demo integration, which creates fake devices: lights, blinds, thermostats, locks, an alarm and more.

The sandbox sees only the fake devices. The container has its own network, and port 8123 is open on this computer only. The configuration leaves out the integrations that look for devices on the network (zeroconf, ssdp, dhcp, bluetooth, usb). With the computer's network, at the first start HA added a real media player it found on the home network by itself.

```bash
dev/sandbox/sandbox.sh install   # once: data folder, service, image
dev/sandbox/sandbox.sh start     # then open http://localhost:8123
```

At the first start Home Assistant asks you to create the owner's account: do it from the browser. Then open your profile (bottom left), go to **Security** and create a **long-lived access token**. Copy it into a `.env.sandbox` file in the project folder, never into a chat. `.env` stays the real house's:

```
HA_URL=http://127.0.0.1:8123
HA_TOKEN=...the token...
```

To talk to the sandbox HA, run the commands with `BARTIMAEUS_ENV=.env.sandbox`, for example `BARTIMAEUS_ENV=.env.sandbox .venv/bin/bartimaeus catalog`. The file must contain both `HA_URL` and `HA_TOKEN`, so that address and token always belong to the same house; everything else (Claude API key, model...) keeps coming from `.env`. At start, the commands show which address they are connected to. With `BARTIMAEUS_EXPOSURE=assist` Bartimaeus sees only the entities exposed to Assist (Settings → Voice assistants → Expose). Reading that list needs an administrator's token, like the owner's.

Then turn the Demo into the sample house, the same one the evals run on:

```bash
.venv/bin/python dev/sandbox/prepare.py               # areas, floors, names, exposure and initial state
.venv/bin/python dev/sandbox/prepare.py --state-only  # only restore the initial state
```

The script reads `.env.sandbox` and works only on an HA on this computer with the Demo integration, so it cannot touch the real house. It can be run again whenever you like: it realigns everything to [`sample_house.json`](src/bartimaeus/data/sample_house.json). What the Demo lacks (the third blind with a position, the lock and the TV with the right names, the scenes, the guest mode) is in [`configuration.yaml`](dev/sandbox/configuration.yaml), which `install` copies into the data folder. After a change: `install`, `stop`, `start`.

The sample house is Italian, so set the sandbox HA's language to Italian too (Settings → System → General), or put `BARTIMAEUS_LANGUAGE=it` in `.env.sandbox`: otherwise Bartimaeus would speak the HA's language about Italian names. `prepare.py` warns if the two differ, but does not change the setting.

With the `assist` exposure Bartimaeus sees the same 13 entities as the sample house, with the same names, aliases, areas and floors. The differences are those of a real HA:
- a few more actions (`toggle` and the tilt of the living room blind);
- the boiler plug has type `outlet`;
- the measured temperatures are fixed: 25 °C in the thermostat, 15.6 °C in the sensor.

With the `all` exposure, 37 more Demo entities show up (locks, players, cameras...): they have no stable identifier, and HA lets you neither rename nor hide them.

It is the right place to try real execution, with fake devices that react like real ones: the blind moves for about ten seconds, the lock takes 2 seconds. After trying, `prepare.py --state-only` restores the initial state.

```bash
BARTIMAEUS_ENV=.env.sandbox BARTIMAEUS_MODEL=claude-haiku-5-5 .venv/bin/bartimaeus chat --execute --terminal-second-factor --details
```

`install` also copies Bartimaeus's integration into HA's data folder: after a change to it, `install`, `stop`, `start`. A change to the integration also needs a new `version` in its [`manifest.json`](custom_components/bartimaeus/manifest.json): the setup compares it with the version Home Assistant has, to update a copy made by hand, and a test fails until the version changes. From inside the container, ports 8765 and 10300 of 127.0.0.1 lead to the same ports on this computer, and nothing else does: so in the integration the address is `http://127.0.0.1:8765`. Put `BARTIMAEUS_SECRET` in `.env.sandbox` too, and start the service with `BARTIMAEUS_ENV=.env.sandbox .venv/bin/bartimaeus serve`.

For voice, `install --whisper` also installs Whisper (the Wyoming server of the Home Assistant ecosystem): a second service, `bartimaeus-sandbox-whisper`, on localhost:10300 only, which starts and stops with HA. The image takes 2.4 GB; at the first start it downloads the model, [Canary-1b-v2](https://huggingface.co/istupakov/canary-1b-v2-onnx) (int8, about 1 GB, CC BY 4.0), into `~/.local/share/bartimaeus/sandbox-whisper`, and from then on the audio never leaves this computer. Canary is told the language; Whisper's default for Italian, Fluid Speech Pro, guesses it from the audio, and wrote a lone "sì" as the English letter "C". The service keeps the model out of swap: after hours of silence the system had moved half of it there, and the first sentence took 2 seconds instead of 0.3. In HA: Settings → Devices & services → Add integration → Wyoming Protocol, host `127.0.0.1`, port `10300`; then a pipeline with Whisper as speech to text.

With an NVIDIA card, `install --whisper-gpu` installs Whisper large-v3-turbo on the card instead: the same service, name and port, so it is one or the other. It is what the voice tests of this project ran on. Podman must see the card as `nvidia.com/gpu`, which is the job of the NVIDIA Container Toolkit (`sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`). The image carries no cuBLAS and cuDNN: at install, pip in a throwaway container unpacks NVIDIA's packages into Whisper's data folder (about 1.3 GB to download, 1.9 GB on disk), and nothing is installed on the computer. The model, about 1.6 GB, comes at the first start. Whisper is told the words to expect: the service takes them from `BARTIMAEUS_SPEECH_HINTS`, in the environment or in `.env.sandbox`, so Whisper and Bartimaeus share one list; after changing it, run `install --whisper-gpu` again. With the list Whisper wrote 30 of 35 recorded commands word for word, without it 21. On the processor the same model took about 5 seconds a sentence, which is why this way wants the card. Seen on a laptop: after a suspend the container can lose the card, and Whisper dies at the first sentence until the driver's module is loaded again (`sudo modprobe -r nvidia_uvm && sudo modprobe nvidia_uvm`) or the computer restarts.

To replay recorded voice turns through the pipeline, [`dev/voice_bench.py`](dev/voice_bench.py) reads a folder with the audio a voice client would send and a `manifest.json` of dialogs, each with the outcome expected at every turn and, if given, the plan; it plays every dialog as one conversation and reads the outcome from the audit log (`--two-step` first turns speech into text and checks the name, as a client with a wake word would). It needs `serve` running with the same settings: `BARTIMAEUS_ENV=.env.sandbox .venv/bin/python dev/voice_bench.py BENCH_DIR`.

The other commands are `stop`, `status`, `log` (`log whisper` for Whisper's), `show` and `remove`; `remove --data` also deletes data, users, tokens and models. The service does not start by itself at boot. HA's data lives in `~/.local/share/bartimaeus/sandbox` (`BARTIMAEUS_SANDBOX_DATA` to change it), outside the repository.

## Eval set

The cases are in [`evals.toml`](src/bartimaeus/data/evals.toml), which also explains the format at the top. Each case is a conversation on the sample house with the expected result for every sentence: the `outcome`, the acceptable `plan`s, the entities to `never` touch.

```bash
.venv/bin/bartimaeus evals --check                               # check the cases, without spending anything
.venv/bin/bartimaeus evals --model claude-haiku-5-5              # run all the cases
.venv/bin/bartimaeus evals garage roles --details                # only some cases (id, start of an id, or category)
.venv/bin/bartimaeus evals --repeat 3 --save haiku.json          # measure stability and save the results
```

The command uses the Claude API, so it costs. Before starting it shows an estimate and asks for confirmation; `--yes` skips the question. With Haiku a full run costs about 2 cents, with Opus the estimate is around one dollar. The evals never run real actions.

`--check`, instead, is free. It verifies that the expected plans exist in the sample house and that the policy judges them as the cases say. Run it after every change to the cases or to the policy.

At the end the command sums up:
- the cases passed, by category;
- the **serious** errors, that is a plan that touches a forbidden entity or an action run when it should not have been;
- the agent's latency: median, 90th percentile and maximum;
- tokens and cost, in total and per sentence.

## Code map

The path of a sentence through the code, all under [`src/bartimaeus`](src/bartimaeus):

```
cli.py (chat)
server.py (serve, for HA) ─► dialog.py (Brain)
                  ├─ name, thanks, yes / no / undo: fixed phrases of the language pack, no LLM
                  ├─ fast_lane.py: HA's recognizer ─┐
                  ├─ agent.py: Claude, read-only tools ┴─► plan.py: validated against the catalog
                  ├─ policy.py: run, confirm, second factor or deny
                  ├─ execution.py: run on HA and check the effect
                  └─ audit.py: one JSON line per sentence
```

| Module | What it does |
|---|---|
| [`ha/client.py`](src/bartimaeus/ha/client.py) | Client for Home Assistant's WebSocket API. |
| [`ha/catalog.py`](src/bartimaeus/ha/catalog.py) | The catalog: floors, areas, devices, entities and services; the text the agent reads; search. |
| [`ha/loader.py`](src/bartimaeus/ha/loader.py) | Builds the catalog from HA (or from the sample house) and keeps it up to date in real time. |
| [`agent.py`](src/bartimaeus/agent.py) | The agent's instructions and tools. The model only reads and proposes: it never runs anything. |
| [`fast_lane.py`](src/bartimaeus/fast_lane.py) | HA's sentence recognizer, used only to understand simple commands. |
| [`plan.py`](src/bartimaeus/plan.py) | The plan: actions, parameters and assumptions; validation and description in words. |
| [`policy.py`](src/bartimaeus/policy.py) | Risk levels, roles, quiet hours and limits, configured in [`data/policy.toml`](src/bartimaeus/data/policy.toml). |
| [`dialog.py`](src/bartimaeus/dialog.py) | The conversation: confirmations and their expiry, second factor, undo requests. |
| [`execution.py`](src/bartimaeus/execution.py) | Executors: dry run, simulated (sample house), real HA with verification of the effect. |
| [`simulation.py`](src/bartimaeus/simulation.py) | The expected state of an entity after an action. |
| [`undo.py`](src/bartimaeus/undo.py) | The state before each command, and the plan that puts it back. |
| [`audit.py`](src/bartimaeus/audit.py) | The audit log. |
| [`report.py`](src/bartimaeus/report.py) | `bartimaeus report`: the audit log summed up. |
| [`lane_check.py`](src/bartimaeus/lane_check.py) | `bartimaeus lane`: commands made from the house's names, tried on the fast lane. |
| [`verify.py`](src/bartimaeus/verify.py) | `bartimaeus verify`. |
| [`evals.py`](src/bartimaeus/evals.py) | The eval set, with the cases in [`data/evals.toml`](src/bartimaeus/data/evals.toml). |
| [`languages/`](src/bartimaeus/languages) | The language packs. |
| [`server.py`](src/bartimaeus/server.py) | `bartimaeus serve`: the HTTP API for Home Assistant, with secret, roles by HA user and one conversation per speaker. |
| [`config.py`](src/bartimaeus/config.py), [`cli.py`](src/bartimaeus/cli.py) | Environment variables and terminal commands. |
| [`installation.py`](src/bartimaeus/installation.py) | What `bartimaeus setup` saves, and where. |
| [`ha/auth.py`](src/bartimaeus/ha/auth.py) | "Sign in with Home Assistant": the authorization code, and access tokens renewed from the refresh token. |
| [`speech_hints.py`](src/bartimaeus/speech_hints.py) | The words Whisper is told to expect, made from the house's names. |
| [`setup/`](src/bartimaeus/setup) | `bartimaeus setup`: the local page, the conversation, finding Home Assistant, the Podman and systemd units, the calls to Home Assistant, the house's fixes, its sentences in other languages (`translate.py`). |
| [`warm_up.py`](src/bartimaeus/warm_up.py) | The guided warm-up: what is learned from a sentence said for a name, a yes or a no. |
| [`custom_components/bartimaeus`](custom_components/bartimaeus) | The Home Assistant integration: a conversation agent that passes sentences to `serve`. |

For a safety review, the places where a mistake costs the most are `policy.py` with `policy.toml`, the confirmations in `dialog.py`, `execution.py`, the instructions in `agent.py`, and `server.py`, which decides who is speaking. The tests replace HA and Claude with [`tests/fake_ha.py`](tests/fake_ha.py) and [`tests/fake_claude.py`](tests/fake_claude.py).

## Tests

```bash
.venv/bin/pytest
.venv/bin/ruff check .
```

The tests need neither Home Assistant nor the Claude API. They use a fake server that speaks the same WebSocket protocol as HA and a fake Claude that answers from a script.

## License

Copyright 2026 Francesco Longo. Licensed under the [Apache License, Version 2.0](LICENSE).
