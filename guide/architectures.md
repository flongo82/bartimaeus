# Architectures

Bartimaeus is made of a few pieces, which can sit on one computer or on two. This page describes them, shows the six ways to put them together, and helps you choose.

- [The pieces](#the-pieces)
- [Six ways to set it up](#six-ways-to-set-it-up)
- [Where Home Assistant runs](#where-home-assistant-runs): [one computer](#one-computer) or [two machines](#two-machines)
- [How you talk to it](#how-you-talk-to-it): [Ogion](#ogion), [the Home Assistant app](#the-home-assistant-app-by-voice), [text](#text)
- [A command that asks first](#a-command-that-asks-first)
- [What leaves the house](#what-leaves-the-house)
- [How far each one has been tried](#how-far-each-one-has-been-tried)

## The pieces

| Piece | What it does | Where it runs |
|---|---|---|
| **Home Assistant** | Your house: devices, rooms, people and their users, and Assist, its voice and text assistant. | Wherever it runs today. Bartimaeus does not move it. |
| **The "Bartimaeus" Assist pipeline** | The chain Assist runs for each sentence: speech to text, a conversation agent, text to speech. | Inside Home Assistant. The setup creates it and makes it the preferred one. |
| **Whisper** | Speech to text, through the Wyoming protocol. | On the PC, in a Podman container, port 10300. With an NVIDIA card it uses the large-v3-turbo model on the card; without one, Canary-1b-v2 on the processor. |
| **Piper** | Text to speech, through the Wyoming protocol. | On the PC, in a Podman container, port 10200. It runs well without a graphics card. |
| **The Bartimaeus integration** | The conversation agent of the pipeline: it passes each sentence to `bartimaeus serve` and gives back its reply. It decides nothing. | Inside Home Assistant (`custom_components/bartimaeus`). |
| **`bartimaeus serve`** | Bartimaeus itself: it understands the sentence, makes a plan, judges it with the policy, runs it, checks the effect and writes the audit log. | On the PC, as a systemd service of your user, port 8765. |
| **The Claude API** | The agent, for the sentences the fast lane cannot handle. | Anthropic's cloud. You need an API key. |
| **A voice client** | Where you speak or type. | Your phone, a satellite, or any browser. |

If Home Assistant already has speech to text and text to speech for its language, the setup uses them and installs neither Whisper nor Piper.

## Six ways to set it up

![A grid of six configurations: rows for one computer and two machines, columns for Ogion, the Home Assistant app by voice, and text. One computer with Ogion is the default.](images/six-ways.svg)

There are two choices to make.

- **Where Home Assistant runs:** on the same PC as Bartimaeus and speech, or on another computer of its own.
- **How you talk to it:** with Ogion, with the Home Assistant app by voice, or by typing in Assist.

**The default is configuration 1:** one PC with a graphics card, which runs everything, and Ogion on the phone. Speech recognition always runs on the PC, never on the phone. The phone only sends the audio.

## Where Home Assistant runs

### One computer

![One computer: Home Assistant, bartimaeus serve, Whisper and Piper on the same PC; the phone and the browser talk to Home Assistant on port 8123.](images/one-computer.svg)

Everything runs on one Linux PC, and the pieces talk to each other on `127.0.0.1`: nothing but Home Assistant's own port is reachable from the network.

Choose it if Home Assistant already runs on a PC that stays on, or if you are starting from scratch. A graphics card makes speech recognition fast. A sentence of a few seconds is written down in a fraction of a second.

Home Assistant can be installed directly or run in a container. If its container has a network of its own (Podman's default, or Docker without `--network=host`), then `127.0.0.1` inside it is the container itself, not the PC. The setup notices this from Home Assistant's own answers: it moves Whisper, Piper and Bartimaeus to the PC's network address, and gives Home Assistant the name a container uses for its host (`host.containers.internal` or `host.docker.internal`).

### Two machines

![Two machines: Home Assistant with the integration on its own computer; bartimaeus serve, Whisper and Piper on the PC. Home Assistant reaches the PC on ports 8765, 10300 and 10200; bartimaeus serve reaches Home Assistant on 8123.](images/two-machines.svg)

Home Assistant stays where it is, often on a small computer without a graphics card: a mini PC, a Raspberry Pi, Home Assistant OS. Bartimaeus, Whisper and Piper run on a PC with a card.

- **Across the home network.** Home Assistant calls the PC on three ports: 8765 for Bartimaeus, 10300 for Whisper and 10200 for Piper. Bartimaeus calls Home Assistant on 8123. If the PC has a firewall, let Home Assistant's computer through on those three ports. The setup tells you when Home Assistant cannot reach them.
- **Unencrypted.** On the home network the sentences, the secret that protects Bartimaeus and the audio travel unencrypted. Keep those three ports closed to the internet.
- **When the PC is off,** Home Assistant works as usual: automations, the app, the dashboards. Only the Bartimaeus assistant does not answer, and Home Assistant says so. When Home Assistant restarts, or the network drops, Bartimaeus reconnects by itself.
- **The integration** has to reach Home Assistant's own computer. With HACS, the setup adds and downloads it after your yes; without HACS, you copy a folder, and the setup does the rest (see [Installation](installation.md#the-integration-on-another-computer)).

With text only (configuration 6) there is no speech, so the PC needs no graphics card. Any Linux computer that stays on will do.

## How you talk to it

| | Ogion | The Home Assistant app, by voice | Text |
|---|---|---|---|
| **To call it** | Say "Bartimeus" | Tap the microphone, or use the app's own wake word | Open Assist and type |
| **Who is speaking** | You, with your own Home Assistant user | You, with your own Home Assistant user | You, with your own Home Assistant user |
| **The reply** | Spoken | Spoken, if the pipeline has a voice (Piper) | Written |
| **"Shall I go ahead?"** | Just say yes: the microphone stays open | The app should reopen the microphone (not yet tried again) | Type yes |
| **Needs** | Ogion on an Android phone | The Home Assistant app | Nothing more |

Who is speaking matters: your role, and so what you may do, comes from your Home Assistant user. A voice satellite speaks for no user, so it gets the guest role: green actions only.

### Ogion

[Ogion](https://github.com/flongo82/ogion) is an Android app that is always listening for one word, "Bartimeus". It recognizes the word on the phone, and no audio leaves the phone before it hears it. Then it sends what you say to Home Assistant's Assist, with the Bartimaeus pipeline, and reads the reply aloud. When Bartimaeus asks a question, Ogion keeps the microphone open, so a confirmation needs no second "Bartimeus". It signs in as you, so Bartimaeus knows who is speaking.

Ogion is the default way to talk to Bartimaeus, but it is still a personal app. Today the address of Home Assistant and the sign-in are built into it, and it is installed from a PC. A first-run screen that asks for them, with "Sign in with Home Assistant", is planned. Until then, configurations 2 and 3 are the ones anyone can use.

### The Home Assistant app, by voice

In the official Home Assistant app, open Assist and choose the "Bartimaeus" assistant. Then tap the microphone and speak. The app sends the audio to Home Assistant, Whisper on the PC writes it down, and the reply comes back spoken if the pipeline has a voice. The setup gives it Piper's voice for the house's language. When Bartimaeus asks for a confirmation, tap the microphone again to answer: the app does not reopen it by itself.

- **The app's wake word.** Recent versions of the app have an experimental wake word of their own ("Hey Nabu", "Hey Jarvis", "Hey Mycroft"). It works with the phone locked, uses more battery, and needs Home Assistant as the phone's default assistant.
- **It remembers the last assistant.** The app, like Home Assistant's web page, opens the last assistant used, not the preferred one. Choose "Bartimaeus" once, and it stays.

Voice satellites, such as Home Assistant Voice, use the same pipeline. Remember that they get the guest role.

### Text

In Home Assistant's web page or app, open Assist, choose "Bartimaeus" and type. Confirmations work the same way: type "yes". There is no Whisper or Piper in the way, so this is also the quickest way to try Bartimaeus out, and to see what it would do.

## A command that asks first

![A sequence: you ask to close the kitchen blind; Home Assistant passes the text to Bartimaeus; the fast lane understands it, and since a blind is yellow Bartimaeus asks "I'll close Kitchen blind. Shall I go ahead?" and keeps the microphone open; you say yes; Bartimaeus recognizes it by fixed rules, closes the blind, sees it start to move, and says "Done: I closed Kitchen blind."](images/confirmation.svg)

A blind is yellow for the policy, so Bartimaeus asks first. Home Assistant is told to keep listening, so you just answer. Only an unequivocal yes runs the plan, and it is recognized by fixed rules, not by the agent. A doubt ("Pardon?", "Are you sure?") runs nothing: Bartimaeus says it has not done anything yet and asks again. A confirmation nobody answers expires after 30 seconds.

After the yes, Bartimaeus sends the command and watches the blind. It says "Done" because it saw the blind start to close. For a door, a lock or a gate it also tells you to check that it got all the way.

## What leaves the house

- **Audio** never reaches Bartimaeus: Home Assistant turns it into text. With Whisper on your PC it does not leave the house. With a cloud speech service, it does.
- **To Claude**, for each sentence the agent handles, Bartimaeus sends text only. That is the sentence, the date and time, and the room when known. It also sends the catalog: the names, rooms and actions of the devices Bartimaeus sees, with their current state in a house of up to 60 of them. And it sends the conversation so far.
- **Not to Claude:** the sentences the fast lane handles (they reach the agent only as a note, together with the next sentence it handles), yes and no, "thanks", and your name alone.
- **The audit log** stays on the PC, readable only by your user. Codes and PINs are masked in it.

## Away from home

Each configuration can also work with the phone away from home, if your Home Assistant can be reached over HTTPS. How you expose it is up to you. From outside, only harmless actions are planned to be allowed. Telling that a sentence comes from outside is not there yet.

## How far each one has been tried

| | Configuration | Tried |
|---|---|---|
| 1 | One computer, Ogion | Used a lot by voice, with a development build of Ogion connected to the PC by USB. Not yet over Wi-Fi. |
| 2 | One computer, the Home Assistant app | Commands by voice work, and the reply is read aloud. A confirmation is answered by voice, in the same conversation, but the app does not reopen the microphone after the question: tap it to say yes. |
| 3 | One computer, text | Tried, commands and confirmations, from the browser. |
| 4 | Two machines, Ogion | Not yet. |
| 5 | Two machines, the Home Assistant app | Not yet. |
| 6 | Two machines, text | Half: Bartimaeus on the PC read and commanded a Home Assistant on another computer. The other direction, that computer's integration calling the PC, has not been tried yet. |
