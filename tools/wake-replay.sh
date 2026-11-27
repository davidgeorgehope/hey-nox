#!/bin/zsh
# Silent end-to-end test of the wake listener: speaks phrases with `say`, adds room
# noise (and with --far, echo and a band-limited, quieter voice), replays each one
# through heynox.wake at real time with a simulated speaker and a muted test Chrome,
# and prints what Vosk heard, the transcript, the tool calls and the latencies.
#
#   tools/wake-replay.sh [--far] "Hey Nox, play some country and western" "Hey, not now please"
#
# Needs ffmpeg. Scratch files go to $TMPDIR/wake-replay and are removed afterwards.
set -euo pipefail
ROOT="${0:A:h:h}"
far=0; [[ "${1:-}" == --far ]] && { far=1; shift; }
out="${TMPDIR:-/tmp}/wake-replay.$$"; mkdir -p "$out"
trap 'pkill -f "user-data-dir=$out/yt" 2>/dev/null || true; rm -rf "$out"' EXIT
export PATH="/opt/homebrew/bin:$PATH" HEYNOX_SILENT=1 HEYNOX_YT_MUTE=1 HEYNOX_YT_PORT=9334 HEYNOX_YT_PROFILE="$out/yt"
export HEYNOX_OUTBOX="$out/outbox" HEYNOX_JOBS="$out/jobs" HEYNOX_STATUS="$out/status"
voice_fx="anull"; noise=0.002
(( far )) && { voice_fx="aecho=0.8:0.7:40|70:0.35|0.2,highpass=f=200,lowpass=f=3400,volume=0.5"; noise=0.03; }
i=0
for phrase in "$@"; do
  i=$((i + 1))
  say -o "$out/$i.aiff" "$phrase"
  ffmpeg -loglevel error -y -f lavfi -t 3 -i anullsrc=r=24000:cl=mono -i "$out/$i.aiff" -f lavfi -t 4 -i anullsrc=r=24000:cl=mono \
    -f lavfi -i "anoisesrc=c=pink:r=24000:a=$noise" -filter_complex \
    "[1]aresample=24000,aformat=channel_layouts=mono,${voice_fx}[s];[0][s][2]concat=n=3:v=0:a=1[v];[3]lowpass=f=3400[nz];[v][nz]amix=inputs=2:duration=first:normalize=0" \
    -f s16le -ar 24000 -ac 1 "$out/$i.pcm"
  export HEYNOX_LOG="$out/$i.log"
  (cd "$ROOT" && .venv/bin/python -m heynox.wake --input "$out/$i.pcm" --session-args --no-mic --out "$out/$i.out.wav" >/dev/null 2>&1)
  print "=== $phrase"
  grep -E "wake: (heard|candidate|answer|ignore|handoff)|not for Nox|Nox: |tool |latency" "$HEYNOX_LOG" | cut -c12- | cut -c1-200 || true
done
