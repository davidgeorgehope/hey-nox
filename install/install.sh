#!/bin/zsh
# Build the audio helper, make the venv, and create ~/.config/hey-nox. Safe to rerun.
set -euo pipefail
ROOT="${0:A:h:h}"
cd "$ROOT"
mkdir -p build
swiftc -O audio/NoxAudio.swift -o build/nox-audio
[[ -d .venv ]] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
CONF="${HEYNOX_CONFIG:-$HOME/.config/hey-nox}"
mkdir -p "$CONF/skills"
chmod 700 "$CONF"
if [[ ! -f "$CONF/env" ]]; then
  print "XAI_API_KEY=" > "$CONF/env"
  chmod 600 "$CONF/env"
  print "Put your xAI API key in $CONF/env"
fi
chmod +x install/hey-nox skills/* 2>/dev/null || true
print "Installed. Test silently with:"
print "  $ROOT/install/hey-nox --simulate 'what time is it' --out /tmp/nox.wav"
