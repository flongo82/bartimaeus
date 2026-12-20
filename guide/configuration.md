# Configuration and daily use

After the setup, Bartimaeus needs no care: it runs as a service, reconnects by itself and learns from use. This page explains what you can change, how to see what it does, and what to do when something goes wrong.

- [Roles and permissions](#roles-and-permissions)
- [What Bartimaeus sees](#what-bartimaeus-sees)
- [Language](#language)
- [Model and costs](#model-and-costs)
- [The services](#the-services)
- [Useful commands](#useful-commands)
- [Where things are](#where-things-are)
- [Advanced: settings of the service](#advanced-settings-of-the-service)
- [When something goes wrong](#when-something-goes-wrong)
- [Removing Bartimaeus](#removing-bartimaeus)

The commands on this page are run from the folder where you cloned Bartimaeus.

## Roles and permissions

Every action has a risk color, and every person a role that says up to which color they may go.

| Role | May do | Never |
|---|---|---|
| **adult** | everything, up to red | |
| **teen** | green and yellow | locks and alarms |
| **guest** | green only | |

The setup asks the role of each person in Home Assistant who has a user. Anyone else gets the guest role, and so do voice satellites, which speak for no user.

The colors, by default:

| Color | What happens | Actions |
|---|---|---|
| **green** | runs it and tells you | lights, switches and plugs, fans, media players, toggles |
| **yellow** | says what it will do and asks | blinds and covers, heating and cooling, water heaters, humidifiers, vacuums, scenes; locking a lock, arming an alarm, closing a valve |
| **red** | asks, then wants a second factor | unlocking or opening a lock, disarming an alarm, opening a valve, garage doors, gates and doors, scripts and automations, deleting a scene, and anything not listed |

On top of the colors:

- **Stopping runs at once:** stopping a blind, stopping or pausing music or a vacuum never asks, not even at night, on many devices or on a guess. A garage door or a gate keeps its red: stopping it is not a green action.
- **Red actions are refused for now.** The second factor, a confirmation on an adult's phone, does not exist yet.
- **Several devices at once:** a command for more than 3 devices asks first, and one for more than 30 is refused.
- **Unusual values ask first:** a thermostat outside 16–26 °C, a water heater outside 35–60 °C.
- **Quiet hours:** from 22:30 to 07:00, media players, vacuums and sirens ask first.
- **A scene** is as risky as the riskiest device it controls, and never less than yellow.
- **No guesses on red:** if Bartimaeus had to assume something, it does not run a red action on it.

The setup can also raise the color of a device whose name says more than its type, such as a heater's plug registered as a switch (step 9 of the setup).

To change a role you have already given, run `bartimaeus setup` again: it asks whether you want to change anyone's role, one person at a time. A custom policy's `[users]` table, if you have one, wins over the roles saved by the setup (see [Advanced](#advanced-settings-of-the-service)).

## What Bartimaeus sees

Bartimaeus sees the devices that are exposed to Assist, the same ones Assist itself can control. To add or remove one: Settings → Voice assistants → Expose, in Home Assistant. It follows changes as they happen: a new device, a renamed room, a new alias.

It understands the house as well as Home Assistant describes it. Clear names, devices in their rooms and the right type ("garage door", not just "cover") make it both more accurate and safer. `bartimaeus verify` lists what is worth fixing, and running `bartimaeus setup` again offers the fixes it can make itself.

## Language

Bartimaeus speaks the language set in Home Assistant (Settings → System → General). It comes with Italian and English. For any other language, it prepares its words with Claude the first time, in about a minute, and keeps them. Nobody has to write or correct them.

## Model and costs

Sentences that the fast lane cannot handle go to Claude. The default model is Claude Opus 5.5. With it, a sentence costs roughly a cent; with Claude Haiku 5.5 it costs much less, and Haiku understands less. Yes, no, undo, "thanks" and the fast lane cost nothing.

To see what you actually spend:

```bash
.venv/bin/bartimaeus report --days 30
```

It shows how many commands the fast lane took and how fast, the agent's times and cost, why sentences went to the agent, how many confirmations were refused, and which misheard names were put right.

To change the model, see [Advanced](#advanced-settings-of-the-service).

## The services

The setup installs up to three services of your user:

| Service | What it is |
|---|---|
| `bartimaeus` | `bartimaeus serve`, Bartimaeus itself. It really runs confirmed actions. |
| `bartimaeus-whisper` | Speech to text, in a Podman container. |
| `bartimaeus-piper` | Text to speech, in a Podman container. |

To see whether one is running, and its last messages:

```bash
systemctl --user status bartimaeus
```

To follow its log:

```bash
journalctl --user -u bartimaeus -f
```

To restart it:

```bash
systemctl --user restart bartimaeus
```

Bartimaeus's own log never contains what was said: that is in the audit log, below, with codes masked.

## Useful commands

| Command | What it does |
|---|---|
| `.venv/bin/bartimaeus verify` | What to fix in Home Assistant so that Bartimaeus understands well and the policy sees sensitive devices. It changes nothing. |
| `.venv/bin/bartimaeus log -n 20` | The last 20 sentences: who, what, the plan, the decision, the outcome. |
| `.venv/bin/bartimaeus report --days 7` | The last week, summed up. |
| `.venv/bin/bartimaeus lane` | Makes commands from your devices' names, also misheard, and tries them on the fast lane. It costs nothing and runs nothing. |
| `.venv/bin/bartimaeus chat` | Talk to Bartimaeus in the terminal. It runs nothing unless you add `--execute`, and then it asks first. |
| `.venv/bin/bartimaeus catalog` | Your house as the agent sees it. |

## Where things are

| What | Where |
|---|---|
| Settings saved by the setup | `~/.config/bartimaeus/settings.json` |
| Secrets: Home Assistant's permission, the Claude key, the secret | `~/.config/bartimaeus/secrets.json`, readable only by your user |
| Audit log | `~/.local/state/bartimaeus/audit.jsonl`, readable only by your user |
| What the house taught (misheard names, yes and no) | `~/.local/state/bartimaeus/`, one file for each Home Assistant |
| Languages prepared with Claude | `~/.local/state/bartimaeus/languages/` |
| Whisper's and Piper's models and voices | `~/.local/share/bartimaeus/whisper` and `.../piper` |
| The service | `~/.config/systemd/user/bartimaeus.service` |
| Whisper and Piper | `~/.config/containers/systemd/bartimaeus-whisper.container` and `bartimaeus-piper.container` |

## Advanced: settings of the service

Everything above works without touching a file. For the rare change the setup does not offer, the service reads these variables:

| Variable | What it changes |
|---|---|
| `BARTIMAEUS_MODEL` | The Claude model, for example `claude-haiku-5-5`. Default: `claude-opus-5-5`. |
| `BARTIMAEUS_EFFORT` | How hard the model thinks: `low` (default), `medium`, `high`, `xhigh`, `max`. |
| `BARTIMAEUS_LANGUAGE` | The language, instead of Home Assistant's, for example `it`. |
| `BARTIMAEUS_EXPOSURE` | `all` to see every device, not only those exposed to Assist. |
| `BARTIMAEUS_POLICY` | The path of a copy of [`policy.toml`](../src/bartimaeus/data/policy.toml), changed as you like. |
| `BARTIMAEUS_AUDIT_LOG` | Another path for the audit log, or `no` to turn it off. |

To set one, run `systemctl --user edit bartimaeus` and add, in the editor that opens:

```ini
[Service]
Environment=BARTIMAEUS_MODEL=claude-haiku-5-5
```

Then restart the service. The setup rewrites the service's own file when it runs again, but not this addition.

## When something goes wrong

**Assist answers, but it is not Bartimaeus** (another voice, another language, replies that do not sound like it). Assist opens the last assistant you used, not the preferred one: choose "Bartimaeus" in its list, once.

**Assist says Bartimaeus does not answer.** The service is not running, or Home Assistant cannot reach it. Check `systemctl --user status bartimaeus`. With two machines, check that the PC is on and that its firewall lets Home Assistant through on port 8765.

**Bartimaeus says it cannot answer right now.** It has lost Home Assistant: Home Assistant is restarting, or the network dropped. Bartimaeus reconnects by itself and answers again. A question waiting for your yes keeps waiting until it expires.

**Speech stopped working after the computer was suspended** (NVIDIA cards). The container can lose the card after a suspend, and Whisper fails at the first sentence. Restarting the computer fixes it. So does reloading the driver's module: `sudo modprobe -r nvidia_uvm && sudo modprobe nvidia_uvm`, then `systemctl --user restart bartimaeus-whisper`.

**A device is not understood, or a name keeps coming out wrong.**
- Run `bartimaeus verify`, and the setup again for its fixes: a missing alias or a hard name is the usual cause.
- Repeat the warm-up from the setup, which teaches Bartimaeus how speech recognition writes your names.
- Bartimaeus also learns by itself: after two yeses to the same correction, it stops asking.

**A red action is always refused.** That is expected for now: red actions need a second factor, which does not exist yet.

**The setup page does not open.** Use the link the command printed, with its key, in a browser on the same computer. The page is not reachable from other computers.

## Removing Bartimaeus

In Home Assistant:

1. Settings → Voice assistants: make another assistant the preferred one, then delete "Bartimaeus".
2. Settings → Devices & services: delete the Bartimaeus integration, and the Wyoming entries for Whisper and Piper if the setup added them. If you installed it with HACS, remove it there too.
3. Your profile → Security: remove the sign-in named after the setup's page, `http://127.0.0.1:8766/`.

The aliases and Assist exposure set by the setup's fixes stay. They are ordinary Home Assistant settings, and you can change them there.

On the PC, stop and remove the services:

```bash
systemctl --user disable --now bartimaeus
```

```bash
systemctl --user stop bartimaeus-whisper bartimaeus-piper
```

```bash
rm ~/.config/systemd/user/bartimaeus.service ~/.config/containers/systemd/bartimaeus-whisper.container ~/.config/containers/systemd/bartimaeus-piper.container
```

```bash
systemctl --user daemon-reload
```

Then, if you want nothing left, delete its settings, its log and what it learned, the speech models, and the container images:

```bash
rm -r ~/.config/bartimaeus ~/.local/state/bartimaeus ~/.local/share/bartimaeus
```

```bash
podman rmi docker.io/rhasspy/wyoming-whisper:3.11.1 docker.io/rhasspy/wyoming-piper:2.5.7
```

If the setup let your services start at boot and nothing else of yours needs it, `loginctl disable-linger` turns that off.
