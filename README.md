# hey-nox

A wake-word home voice assistant for macOS on [Grok Voice](https://docs.x.ai/docs/guides/voice/agent) (speech to speech), with a script library it checks first and the Grok CLI as the fallback agent.

Say the wake word, then talk. Nox answers in about half a second, runs house skills directly, searches the web or X itself, and hands anything bigger to the Grok CLI. When the Grok CLI solves something that will come up again, it saves the solution as a new skill, so next time it runs in under a second.

## Wake word

`nox-ear` (Swift) owns the microphone permission, captures the mic and pipes it to `heynox.wake`, which runs a local streaming recogniser (Vosk, small English model, no cloud) and fuzzy-matches "hey Nox" (it hears "hey knocks", "they knox", and with a request after it, near-misses like "hey dogs play some country music"). On a match it starts a conversation and hands it the last ~2 s of audio plus the live mic, so a run-on "hey Nox, what's the weather" in one breath works with no pause and no chime. A bare "hey Nox" gets "Yes?".

```sh
./install/install.sh
./install/install-wake.sh [old-listener-launchd-label]   # macOS asks once: allow nox-ear to use the microphone
```

`install-wake.sh` only stops the old listener after nox-ear is hearing real audio. Logs: `~/Library/Logs/hey-nox-wake.log` and `hey-nox.log`.

To test the whole chain without a sound, replay a recording at real time (the conversation runs with a simulated mic and speaker):

```sh
say -o /tmp/p.wav --data-format=LEI16@24000 "Hey Nox, what's the weather"
# prepend 1 s of silence, then:
.venv/bin/python -m heynox.wake --input /tmp/in.pcm --session-args --no-mic --out /tmp/out.wav
```

## How a conversation works

1. The wake detector runs `install/hey-nox --once --preroll-stdin` (one process per conversation). You can also run it directly from any other wake listener.
2. `nox-audio` (Swift, `AVAudioEngine` voice processing) captures the mic with echo cancellation and plays Nox's voice. If voice processing can't start, it falls back to plain capture.
3. The mic is closed while Nox talks and for 0.35 s after, so Nox can't answer itself. Set `HEYNOX_BARGE_IN=1` to keep the mic open over echo cancellation and let people interrupt.
4. Grok Voice (`grok-voice-3.0`, server VAD) hears the request and either answers, uses `web_search` / `x_search`, calls `run_skill`, or calls `ask_grok`.
5. After the reply the mic stays open 6 s for a follow-up (10 s if Nox asked a question). Then it plays a soft cue and exits.

## Skills

A skill is any executable with a header in its first lines:

```sh
#!/bin/sh
# nox-skill: set_volume
# description: Set this Mac's speaker volume (0-100), or mute or unmute it.
# args: level:int Volume 0-100 (optional)
# side-effects: yes
```

- Arguments arrive as JSON on stdin and as `NOX_ARG_<NAME>` env vars. Stdout is what Nox says.
- A stdout line `NOX_AFTER_SPEECH: <command>` runs after Nox finishes talking, for example to start music after the spoken confirmation.
- Skills load from `skills/` in this repo and from `$HEYNOX_SKILLS` (default `~/.config/hey-nox/skills`). Put house-specific skills there, out of git.
- The voice model sees every skill's one-line description and calls `run_skill` by name.

## Fallback to the Grok CLI

`ask_grok(request)` does this:

1. A play/stop-music request ("play some country music", "play some country and western", "stop the music") runs `youtube_play` or `youtube_stop` directly, with the genre, artist or song as the query. Otherwise BM25 search over the skill descriptions: a clear winner that needs no arguments runs straight away.
2. Otherwise the request is queued as a background job and `ask_grok` returns at once. Nox says "This'll take a little longer since I haven't learned that skill yet, but I'm on it." and ends the conversation, so the mic goes straight back to the wake word.
3. A detached worker (`heynox.worker`, up to `HEYNOX_JOB_SLOTS` = 3 at a time, any number queued) runs `grok -p` (default `grok-4.7`, low effort) with the three closest skills as hints. The worker is told to save a parameterized skill when the task is likely to recur and all of its varying inputs can be arguments. The log has `job <id> queued / started / done in N s`.
4. The answer lands in `~/.config/hey-nox/outbox/`. The wake listener picks it up between conversations and opens a short spoken session (`heynox.voice --announce`) that tells you the result and listens for a reply. If that session can't start, it falls back to xAI TTS, then `say`.

## YouTube

`youtube_play` finds the best match, opens it in Chrome and checks that the `<video>` is advancing (it starts it itself if autoplay was refused, and tries to skip ads). It drives Chrome over the DevTools protocol in its own profile (`~/.config/hey-nox/chrome`, port 9333), so no macOS automation permission is needed. `youtube_stop` pauses it. For silent tests set `HEYNOX_YT_MUTE=1 HEYNOX_YT_PORT=9334 HEYNOX_YT_PROFILE=/tmp/x`.


## Smoker

`smoker_status` and `smoker_lock` talk to the GE Profile indoor smoker over SmartHQ (unofficial `gehomesdk`). They live in this repo but use a separate Python 3.11 venv, because the main hey-nox venv may be too new for that library:

```sh
/opt/homebrew/bin/python3.11 -m venv ~/.config/hey-nox/smarthq-venv
~/.config/hey-nox/smarthq-venv/bin/pip install gehomesdk
```

Put `SMARTHQ_USERNAME` and `SMARTHQ_PASSWORD` in `~/.config/hey-nox/smarthq.env` (chmod 600). The lock ERD is `0x0004` with values `01` (locked) and `02` (unlocked). A successful cloud write can still be ignored, especially while a cook or preheat is running; `smoker_lock` re-reads the ERD and says so if it didn't take. There is no heat or start skill.

## Install (macOS)

```sh
git clone https://github.com/davidgeorgehope/hey-nox && cd hey-nox
./install/install.sh            # builds build/nox-audio, makes .venv, creates ~/.config/hey-nox
echo 'XAI_API_KEY=...' > ~/.config/hey-nox/env && chmod 600 ~/.config/hey-nox/env
```

You need Xcode command line tools, Python 3.10+, an xAI API key, and the [Grok CLI](https://x.ai/cli) for `ask_grok`.

The mic permission belongs to whichever app or binary launches `hey-nox`. If an already-approved wake-word listener runs it, it inherits that approval.

## Test without making a sound

```sh
./install/hey-nox --simulate "what time is it" "thanks" --out /tmp/nox.wav
```

This turns each phrase into speech with `say`, feeds it in place of the mic, writes Nox's replies to the wav, and logs transcripts, tool calls and the time to first audio. Queued `ask_grok` jobs and their announcements stay silent too. To replay a recording through the whole wake loop (several sessions back to back, no sound): `python -m heynox.wake --input in.pcm --session-args --no-mic --out /tmp/x.wav` with `HEYNOX_SILENT=1`, `HEYNOX_LOG`, `HEYNOX_OUTBOX`, `HEYNOX_JOBS` and `HEYNOX_STATUS` pointed at a scratch dir.

## Settings

Set these in `~/.config/hey-nox/env` as `KEY=value` lines, or in the environment.

| Variable | Default | Meaning |
| --- | --- | --- |
| `XAI_API_KEY` | | xAI key (or set `HEYNOX_OP_REF` to an `op://` reference) |
| `HEYNOX_MODEL` | `grok-voice-3.0` | Grok Voice model |
| `HEYNOX_VOICE` | `rex` | Voice ID (`GET /v1/tts/voices`) |
| `HEYNOX_REASONING` | `none` | `none` for the fastest replies, `high` for harder questions |
| `HEYNOX_SKILLS` | `~/.config/hey-nox/skills` | Local skills, and where the Grok CLI saves new ones |
| `HEYNOX_GROK_CWD` | `~` | Working directory for the Grok CLI |
| `HEYNOX_GROK_CONTEXT` | | Extra context for the Grok CLI (where notes live, etc.) |
| `HEYNOX_KEYTERMS` | `Nox` | Comma-separated names to bias speech recognition toward |
| `HEYNOX_VP` | `0` | `1` turns on macOS voice processing (echo cancellation, noise suppression) on the mic |
| `HEYNOX_BARGE_IN` | `0` | `1` lets you talk over Nox (needs echo cancellation) |
| `HEYNOX_FOLLOWUP_S` | `6` | Follow-up window after a reply |

Put a `persona.md` in `~/.config/hey-nox/` to set the personality and household facts. `persona.example.md` shows the format.

## Tests

```sh
.venv/bin/python -m unittest discover tests
```
