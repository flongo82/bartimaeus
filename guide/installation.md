# Installation

The installation is a conversation in a page of your browser: `bartimaeus setup` finds Home Assistant, asks what it needs, explains what it is about to change and waits for your yes. Nobody writes or edits a file.

- [What you need](#what-you-need)
- [Get Bartimaeus](#get-bartimaeus)
- [Run the setup](#run-the-setup)
- [The steps](#the-steps)
- [What the setup may change in Home Assistant](#what-the-setup-may-change-in-home-assistant)
- [Notes for your architecture](#notes-for-your-architecture)
- [Connect your voice client](#connect-your-voice-client)
- [Running it again, and updates](#running-it-again-and-updates)
- [What has been tried](#what-has-been-tried)

## What you need

- **A Linux PC that stays on,** with systemd: Bartimaeus runs as a service of your user. It has been developed and tried on Ubuntu.
- **Python 3.12 or newer, with its `venv` module, and git.** On Ubuntu and Debian the module is a package of its own: `sudo apt install python3-venv git`.
- **Podman 4.4 or newer,** if the setup is to install Whisper and Piper (on Ubuntu: `sudo apt install podman`). You do not need it if Home Assistant already has speech for its language, or if you only type.
- **An NVIDIA card is best** for speech recognition. Podman reaches it through the NVIDIA Container Toolkit, after this command: `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`. Without a card, Whisper runs on the processor with a smaller model, and is slower.
- **Disk and download:** speech takes about 4 GB to download with the card, 2 GB without.
- **Home Assistant,** installed in any way, and a user who is an administrator. Bartimaeus has been tried with Home Assistant 2026.11.
- **A Claude API key,** from [console.anthropic.com](https://console.anthropic.com/). Each sentence the agent handles costs roughly a cent with the default model, Claude Opus 5.5, and much less with Claude Haiku (see [Model and costs](configuration.md#model-and-costs)). The fast lane, yes and no cost nothing.
- **A voice client,** if you want to speak: Ogion, or the Home Assistant app on your phone. See [How you talk to it](architectures.md#how-you-talk-to-it).

## Get Bartimaeus

On the PC:

```bash
git clone https://github.com/flongo82/bartimaeus.git
```

```bash
cd bartimaeus
```

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -e .
```

Keep the folder: the service runs from it.

## Run the setup

```bash
.venv/bin/bartimaeus setup
```

It opens a page in your browser and talks to you there, in the browser's language. The page is only on this computer (`127.0.0.1`, port 8766). It opens only through the link the command prints, which carries a key made for this run.

- `--no-browser` prints the link without opening it.
- `--port` changes the page's port.
- `--serve-port` changes the port Bartimaeus will listen on for Home Assistant (default 8765).

You can stop at any question and run it again later: it starts again from where it stopped.

## The steps

![The ten steps of bartimaeus setup, colored by what they touch: Home Assistant, this computer, Claude, or Bartimaeus's own settings.](images/setup-steps.svg)

1. **Home Assistant.** The setup looks for Home Assistant on the network and at the usual addresses. It asks you which one is your house, or asks you the address if it finds none.
2. **Sign in.** "Sign in with Home Assistant" opens Home Assistant's own sign-in page, where you sign in as an administrator. Bartimaeus never sees your password. It keeps the permission Home Assistant gives it, and renews it by itself.
3. **The Claude key.** You paste it in a hidden field, and the setup checks it with a request that costs nothing. If your house speaks a language Bartimaeus does not have yet, it prepares it now, with Claude, once: its words, and the setup's own sentences. From then on the page speaks your house's language.
4. **Speech.** If Home Assistant already has speech to text and text to speech for its language, they are used. Otherwise, after your yes, the setup installs Whisper and Piper on this computer, as Podman containers that start by themselves, and adds them to Home Assistant. With a graphics card, Whisper is also told the names of your rooms and devices, so it writes them better. Piper gets a voice for your language.
5. **The service.** The setup makes a new secret and installs `bartimaeus serve` as a service of your user, started at once. After your yes, it also starts when the computer does, before anyone signs in.
6. **The integration.** If Home Assistant runs on this computer, the setup copies the integration into its configuration and restarts it. Otherwise, if Home Assistant has HACS, the setup offers to add Bartimaeus to it and download it; without HACS, the files come from you (see [below](#the-integration-on-another-computer)). Then it restarts Home Assistant, after your yes. Then it adds the integration, with Bartimaeus's address and the secret.
7. **The pipeline.** The setup creates an Assist pipeline called "Bartimaeus", with the speech of step 4, and makes it the preferred one. It leaves "Prefer handling commands locally" off: with it on, Home Assistant would run simple commands itself, without Bartimaeus's policy and confirmations. **From here on, the questions are asked aloud too.** Say anything to Bartimaeus and it reads you the setup's question; answer aloud or on the page, as you like.
8. **Roles.** For each person in Home Assistant with a user, you choose a role: adult, teen or guest. When you run the setup again, it asks whether you want to change anyone's role. See [Roles and permissions](configuration.md#roles-and-permissions).
9. **Fixes.** The setup checks how your house is described in Home Assistant and proposes fixes, one at a time. Each one is applied only after your yes, and a no is remembered and never asked again.
   - A pipeline that uses Bartimaeus with "Prefer handling commands locally" on: turned off.
   - A device whose name says more than its type ("Boiler plug" is a switch, so green): taken as the color its name suggests.
   - Blinds without a type, if one of them is a garage door, a gate or a door: given the risk of that kind.
   - The same name for two devices in a room: you pick the one you mean by voice, and the others are hidden from Assist.
   - Devices Assist does not recognize by name: the name is added back among their aliases.
   - Names hard to say (a brand, a code, words in another language): an alias, proposed by Claude or written by you, checked before it is saved.
10. **Warm-up** (optional, a couple of minutes). The page shows a few names of your house, then a yes and two noes. You say them one at a time to Assist, with the "Bartimaeus" pipeline. Where speech recognition writes a name differently ("tapparela" for "tapparella"), Bartimaeus learns it. Nothing is run during the warm-up.

## What the setup may change in Home Assistant

The setup changes Home Assistant only where Bartimaeus needs it, and only after a yes:

- the speech services (Whisper and Piper) and their Wyoming entries;
- the Bartimaeus integration, and its files when Home Assistant is on the same computer;
- in HACS, after your yes: Bartimaeus's repository, added and downloaded;
- the "Bartimaeus" pipeline, and which pipeline is preferred;
- "Prefer handling commands locally" in pipelines that use Bartimaeus;
- device aliases, and which devices are exposed to Assist.

It never touches automations, scripts, users and people, the network, updates, or any other integration: in HACS it adds and downloads Bartimaeus alone. Rooms, names and "Show as" stay as you set them. Bartimaeus's own choices, such as roles and the colors from step 9, are saved in Bartimaeus's settings, not in Home Assistant.

## Notes for your architecture

### Home Assistant on the same computer

Nothing to do: the setup copies the integration and restarts Home Assistant itself. If Home Assistant runs in a container with a network of its own, the setup finds it out and moves the services to the PC's network address (see [One computer](architectures.md#one-computer)).

### The integration on another computer

The integration must reach Home Assistant's configuration.

- **With HACS:** the setup asks whether it may add Bartimaeus (`https://github.com/flongo82/bartimaeus`) to HACS's custom repositories and download it. After your yes it does both, then restarts Home Assistant after a second yes. In HACS nothing else changes. If you say no, or HACS fails, the setup tells you how to do it in HACS yourself, and waits until it sees the download.
- **Without HACS:** copy the `custom_components/bartimaeus` folder of this repository into the `custom_components` folder of Home Assistant's configuration. For example, use the Samba or SSH add-on on Home Assistant OS. Then tell the setup, and it restarts Home Assistant. Or install HACS (see hacs.xyz), and the setup offers to do the rest.

The services on the PC listen on its network address towards Home Assistant. If a firewall stops Home Assistant, the setup says which port to let through: 8765, 10300 or 10200.

### Text only

Say no when the setup offers to install speech. The pipeline is created without it, and you talk to Bartimaeus by typing in Assist.

## Connect your voice client

- **Text, in the browser or the app:** open Assist in Home Assistant and choose "Bartimaeus" from the list of assistants. Home Assistant remembers the last one you used.
- **The Home Assistant app, by voice:** the same, then tap the microphone. For the app's own wake word, see [the Home Assistant app](architectures.md#the-home-assistant-app-by-voice).
- **Ogion:** see [its repository](https://github.com/flongo82/ogion). It is still a personal app, configured when it is built.

Try a harmless sentence first, such as "turn on the kitchen light": a light runs at once. Then try a blind: Bartimaeus asks "Shall I go ahead?", and runs it after your yes.

## Running it again, and updates

Run `bartimaeus setup` again whenever something changes: a new device, a new person, a new language. It asks only what is missing or has changed, and, with a graphics card, refreshes the names Whisper is told to expect.

To update Bartimaeus:

```bash
git pull
```

```bash
.venv/bin/pip install -e .
```

```bash
systemctl --user restart bartimaeus
```

Then run `bartimaeus setup` again: it also brings the integration in Home Assistant up to date, after your yes, the way it came.

- **Copied by the setup, on the same computer:** it copies the new files and restarts Home Assistant.
- **With HACS:** when HACS has a new version, it downloads it and restarts Home Assistant.
- **Copied by you:** when the version in Home Assistant is older, it asks you to copy the folder again, then restarts Home Assistant and checks the version.

## What has been tried

The setup is new. Each step is covered by automated tests, with a fake Home Assistant and a fake computer. On a real Home Assistant it has been tried as far as the service: sign-in, the Claude key, reusing the house's own speech, and the saved settings.

On a clean computer (a new Ubuntu 26.04 virtual machine, without a graphics card, with Home Assistant in a container) it has been tried as far as the roles. It installed Whisper on the processor, Piper and the service. It copied the integration, reached Home Assistant from its container, and made the "Bartimaeus" pipeline. Then a command ran through all of them. Still to be tried:

- installing speech with a graphics card;
- the integration through HACS, added and downloaded by the setup (possible once this version is on the main branch, which HACS downloads);
- updating the integration;
- the questions asked aloud, and the warm-up by voice;
- discovery on the network (mDNS).

If something goes wrong, see [When something goes wrong](configuration.md#when-something-goes-wrong).

To set Bartimaeus up by hand instead, see [Home Assistant integration](../README.md#home-assistant-integration) in the main README.
