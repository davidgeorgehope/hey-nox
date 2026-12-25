# hey-nox

A wake-word home voice assistant for macOS on [Grok Voice](https://docs.x.ai/docs/guides/voice/agent) (speech to speech), with a script library it checks first and the Grok CLI as the fallback agent.

Say the wake word, then talk. Nox answers in about half a second, runs house skills directly, searches the web or X itself, and hands anything bigger to the Grok CLI. When the Grok CLI solves something that will come up again, it saves the solution as a new skill, so next time it runs in under a second.

## Wake word

Two stages, the way Alexa and Google do it: a cheap always-on detector, then a strong recogniser on just the utterance that follows.

1. **Candidate (local, always on).** `nox-ear` (Swift) owns the microphone permission and pipes the mic to `heynox.wake`. Two Vosk recognisers (small English model, no cloud) listen. One is restricted to a tiny grammar, `"hey knox"` or `[unk]`, so it says "hey knox" for every way the phrase has been heard, even when free-form Vosk writes "canucks" or "hey not". The free-form one keeps the fuzzy near-miss rules ("hey dogs play some country music") as a fallback.
2. **Capture.** From just before the utterance started (pre-roll, at least 1.5 s), so a request said in the same breath as "hey Nox" is kept. The audio streams live to xAI speech to text (`grok-voice-transcribe-2.0`, keyterm "Nox"), whose VAD and Smart Turn end-of-turn model say when you stopped talking. A Grok Voice conversation connects at the same time.
3. **Verify.** If the transcript says "hey Nox", it becomes the conversation's first turn and Nox answers right away. If it doesn't, the whole clip gets a one-shot transcription as a second opinion (the stream sometimes mishears the first word). Still no "hey Nox" means a false candidate: the waiting conversation closes without a sound. With no speech to text at all, the conversation gets the audio instead, as before.

A bare "hey Nox" gets "Yes?" and the mic stays open for the request. The wake log has both what Vosk heard and the final transcript:

```
wake: candidate (vosk 'hey not', spotter 'hey knox', mic rms 1282); capturing
wake: answer 'Hey Knox, play some country and western.' (from stream, vosk 'hey not play some country and western', 5.6s clip, decided 0.62s after end of speech)
```

```sh
./install/install.sh
./install/install-wake.sh [old-listener-launchd-label]   # macOS asks once: allow nox-ear to use the microphone
```

`install-wake.sh` only stops the old listener after nox-ear is hearing real audio. Logs: `~/Library/Logs/hey-nox-wake.log` and `hey-nox.log`.

To test the wake word without a sound, `tools/wake-replay.sh [--far] "Hey Nox, stop the music" "Hey, not now please"` speaks each phrase with `say`, adds room noise, replays it through the listener with a simulated speaker, and prints what Vosk heard, the transcript, the tool calls and the latencies.

To test the whole chain by hand, replay a recording at real time (the conversation runs with a simulated mic and speaker):

```sh
say -o /tmp/p.wav --data-format=LEI16@24000 "Hey Nox, what's the weather"
# prepend 1 s of silence, then:
.venv/bin/python -m heynox.wake --input /tmp/in.pcm --session-args --no-mic --out /tmp/out.wav
```

## How a conversation works

1. The wake detector runs `install/hey-nox --once --heard-stdin` (one process per conversation) as soon as it has a candidate, then writes the transcript as a JSON line, or closes stdin if it wasn't for Nox. `--preroll-stdin` takes wake audio instead, for any other wake listener.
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
- Every run is checked and written to the outcome log (below). By default a run passes when it exits 0 with a non-empty result inside its timeout. If the effect can quietly fail later, add a verify hook to the header:

  ```sh
  # verify-after: 60
  ```

  60 s after the run, the same executable runs again with `NOX_VERIFY=1`, the original `NOX_ARG_*` and `NOX_RESULT` (what the run printed). It prints `ok: <why>` or `fail: <why>` (a non-zero exit also fails). A later tool call before the check (a pause after a play, say) marks it superseded rather than failed. See `music_play` / `skills/music.py` for an example.

## Fallback to the Grok CLI

`ask_grok(request)` does this:

1. A music request ("play some country music", "play some drum and bass", "stop the music", "next song", "resume the music") runs `music_play`, `music_pause`, `music_next` or `music_resume` directly, with the genre, artist or song as the query. Only an explicit video request goes to `youtube_play`. Otherwise BM25 search over the skill descriptions: a clear winner that needs no arguments runs straight away.
2. Otherwise the request is queued as a background job and `ask_grok` returns at once. Nox says "This'll take a little longer since I haven't learned that skill yet, but I'm on it." and ends the conversation, so the mic goes straight back to the wake word.
3. A detached worker (`heynox.worker`, up to `HEYNOX_JOB_SLOTS` = 3 at a time, any number queued) runs `grok -p` (default `grok-4.7`, low effort) with the three closest skills as hints. The worker is told to save a parameterized skill when the task is likely to recur and all of its varying inputs can be arguments. The log has `job <id> queued / started / done in N s`.
4. The answer lands in `~/.config/hey-nox/outbox/`. The wake listener picks it up between conversations and opens a short spoken session (`heynox.voice --announce`) that tells you the result and listens for a reply. If that session can't start, it falls back to xAI TTS, then `say`.

## Music (Apple Music)

`music_play(query)` plays through the Music app, verifies Music reports `playing`, and says what started. In order:

1. Drum and bass in any spelling ("dnb", "drum n bass", and the "drummer beats" mishearing) plays the UKF Liquid Drum and Bass playlist on shuffle.
2. A library playlist with exactly that name plays from AppleScript.
3. Apple Music's public search page picks the best match: an exact artist (their top songs, then Autoplay), song (that song, then Autoplay), album or playlist name, else the first playlist (genres: "country and western" gets Outlaw Country Essentials, "jazz" gets Jazz Chill). The page opens in Music, and its Play / Shuffle button is pressed through Accessibility. The button is only pressed once the page header carries the item's own id, so a stale page is never played. Focus goes back to whatever app was in front.
4. Library tracks matching the name, artist, album or genre.
5. YouTube in Chrome, only if all of that failed.

`music_pause` (also pauses a YouTube fallback), `music_resume` and `music_next` are plain AppleScript. `music_play` has `verify-after: 60`: a minute later Music must still be playing and advancing.

Everything goes through `build/NoxMusic.app` (`music/NoxMusic.swift`, built by `music/build.sh`, started with `open` by `music/nox-music.sh`), so the Automation (control Music) and Accessibility grants belong to NoxMusic, whoever runs it. Grant both once (System Settings > Privacy & Security > Accessibility / Automation). The app is ad-hoc signed unless an Apple Development identity is usable, so a rebuild means granting again. Silent test: set Music's own volume to 0 first (`tell application "Music" to set sound volume to 0`), then put it back.

## Outcome log

Every conversation that really started (a verified wake, a handoff or an announcement) is written to `~/.local/state/hey-nox/outcomes.jsonl` (`$HEYNOX_OUTCOMES`), one JSON object per line. Chatter the wake listener rejects never goes in. Kinds:

- `tool`: every dispatch (`run_skill`, `ask_grok`, including skills `ask_grok` ran itself), with skill, args, result, duration and the default check.
- `check`: a skill's `verify-after` result.
- `request`: one per conversation at the end, with the Vosk text, final transcript, `wake_verified`, follow-ups heard, replies, tools, end reason, and `outcome` ok/fail with reasons. A verified wake with no tool and no spoken answer is a failure, and so is a Grok Voice error.
- `repeat`: the same request again (half the words shared), or a correction ("no, I said..."), within 30 s of the last conversation ending. That's a strong sign the previous one failed.
- `voice_error`, and `job` (an `ask_grok` background job finished, ok or not).

`tools/outcomes-report.sh [since] [--all]` prints the failures, for example `tools/outcomes-report.sh 13:00`, `tools/outcomes-report.sh "2026-11-27 09:00"` or `tools/outcomes-report.sh 2h`.

## YouTube (video fallback)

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
| `HEYNOX_MIN_PREROLL_S` | `1.5` | Least audio from before the wake candidate that goes to speech to text |
| `HEYNOX_MAX_CAPTURE_S` | `10` | Longest request after the candidate |
| `HEYNOX_VOSK_GRACE_S` | `0.5` | How long to wait for the stream's end of turn after Vosk heard the end |
| `HEYNOX_VOSK_MODEL` | `~/.local/share/hey-nox/vosk-model-small-en-us-0.15` | Pin a Vosk model dir (never fetched). Unset, a missing model is moved from the old `~/.cache` spot or downloaded again |
| `HEYNOX_WAKE_FAIL_BACKOFF_S` | `60` | If the listener can't start (no model), it records a `voice_error` (at most hourly) and waits this long before exiting, so nox-ear restarts it about once a minute |
| `HEYNOX_CLIP_DIR` | | Debugging only: save every wake clip here as a wav |

Put a `persona.md` in `~/.config/hey-nox/` to set the personality and household facts. `persona.example.md` shows the format.

## Tests

```sh
.venv/bin/python -m unittest discover tests
```

## Tapo rooms (all six Tapo cameras)

`com.heynox.tapo-room` listens for "Hey Nox" on every Tapo camera microphone: bedroom1, bedroom2, bedroom3, kitchen,
landing and pool. It runs as one process that loads the Vosk model once and gives each camera its own pair of recognisers
and its own ffmpeg reader. Each reader pulls that camera audio from the local go2rtc restream (`rtsp://127.0.0.1:8080/<camera>`,
PCMA 8 kHz) and reconnects if the stream stalls. The lounge camera is a USB webcam with no speaker, so it is not included.

When a wake is confirmed, a short chime plays on that camera speaker. The transcript then goes to the normal conversation
(`install/hey-nox --once --heard-stdin`), started with `HEYNOX_TAPO_ROOM=<camera>`, so the reply plays on that room speaker
and follow-ups are heard through that room microphone.

Arbitration: confirmed wakes whose candidates started within about 0.6 s of each other compete, and the listener waits up to
4 s for a competing clip to finish deciding. The room where the wake was loudest (loudest 300 ms of the clip) wins. The other
rooms are dropped without a chime. While any conversation is running, no other room can start one. While any camera speaker
plays a chime or reply, plus 0.8 s after, every room hears silence, so a reply in one room cannot wake another.

Bare "Hey Nox": on the camera mic, speech to text sometimes writes a bare "Hey Nox" as "Hey, no." (kitchen, 18:44).
If the local spotter heard the wake phrase and the transcript is only that near-miss, it is treated as a bare "Hey Nox",
so Nox answers "Yes?" and listens for the command.

Logs: `~/Library/Logs/hey-nox-tapo.log`. Status: `~/.config/hey-nox/tapo-room/status.json`.
The plist is `install/com.heynox.tapo-room.plist`. LaunchAgents cannot read `/Volumes/Work` (macOS privacy), so runtime files stay under `~/.config/hey-nox`.
