# Bartimaeus user guide

Bartimaeus is a voice assistant for Home Assistant. You call it by name and say what you want in your own words ("close the blinds in the living room", "it's cold in the kitchen"). It works out what to do from the devices in your house and asks before doing anything that needs a yes. It never acts on a guess when the action is a sensitive one.

This guide is for whoever installs it and looks after it. The [main README](../README.md) is for developers.

| Part | What is in it |
|---|---|
| [Architectures](architectures.md) | The pieces, the six ways to put them together, and which one to choose. |
| [Installation](installation.md) | What you need, how to get Bartimaeus, and the guided setup step by step. |
| [Configuration and daily use](configuration.md) | Roles and permissions, the service, costs, what to do when something goes wrong, and how to remove it. |

## How a sentence travels

![A voice client sends audio to Home Assistant; Whisper turns it into text; the Bartimaeus integration passes it to bartimaeus serve, which decides with fixed phrases, the fast lane or Claude, judges the plan with the policy, runs it on Home Assistant and checks it; the reply goes back through Home Assistant and Piper speaks it.](images/overview.svg)

Bartimaeus does not replace Home Assistant: it becomes the *conversation agent* of one of its Assist pipelines, the chain that Assist runs for every sentence.

1. **Your voice reaches Home Assistant.** It can come from Ogion (an Android app that is always listening for "Bartimeus"), from the Home Assistant app, or from a voice satellite. You can also type in Assist: then there is no audio at all.
2. **Whisper writes it down.** Speech recognition runs on your PC, so the audio stays in the house.
3. **The Bartimaeus integration passes the text on** to `bartimaeus serve`, the program that does the work, with who is speaking and from which device. The integration itself decides nothing.
4. **Bartimaeus understands it and acts.** Answers like yes, no and undo are recognized by fixed rules. Simple commands ("turn off the kitchen light") go through the *fast lane*: Home Assistant's own sentence recognizer, which takes a few milliseconds. Everything else goes to the *agent*, Claude, which takes 2–3 seconds. Claude only reads the house and proposes a plan; it never runs anything itself. Every plan, from any of the three, is checked against the house and judged by the same *policy*. The policy decides whether to run the plan, ask first, or refuse it. Confirmed actions are run one at a time, and Bartimaeus checks that each device really changed before it says so.
5. **The reply goes back** through Home Assistant.
6. **Piper speaks it**, on your PC, and the voice client plays it. If the reply is a question ("Shall I go ahead?"), the microphone stays open for the answer.

Every sentence, with what was planned, decided and done, goes into an audit log on your PC.

## What keeps it safe

- **Colors.** Each action has a risk color: green (a light), yellow (a blind, the heating), red (a lock, a garage door, an alarm). Who may do what depends on their role: adult, teen or guest. See [Roles and permissions](configuration.md#roles-and-permissions).
- **It asks first.** A green action (a light) runs at once. A yellow action, a guess, a value out of the usual range, or music, a vacuum or a siren at night is said back to you before anything happens. Only a clear yes runs it. A question back ("Are you sure?") is never taken as a yes.
- **No guesswork on sensitive things.** If Bartimaeus had to assume something, it does not run a red action on that assumption: it asks you to say it explicitly.
- **It tells the truth.** "Done" is said only of what was seen changing. A device that did not react, or did not finish moving, is said by name.
- **Stopping never waits.** "Stop the blind", or pausing the music or the vacuum, runs at once, even at night or on many devices.
- **Undo.** "Undo" or "put it back" restores what the last command changed, within 10 minutes.

## Where the project stands

Bartimaeus is in its first phase: it works, but it is young.

- **Red actions are refused for now.** They need a second factor, a confirmation on an adult's phone, and that does not exist yet.
- **Not every combination has been tried.** The configurations have been tried to different degrees: see [how far each one has been tried](architectures.md#how-far-each-one-has-been-tried).
