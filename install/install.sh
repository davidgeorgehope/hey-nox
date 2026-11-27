#!/bin/zsh
# Build the audio helper, make the venv, and create ~/.config/hey-nox. Safe to rerun.
set -euo pipefail
ROOT="${0:A:h:h}"
cd "$ROOT"
mkdir -p build
swiftc -O audio/NoxAudio.swift -o build/nox-audio
swiftc -O audio/NoxEar.swift -o build/nox-ear -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker audio/Info.plist
# NoxMusic holds the Music Automation + Accessibility grants: only build it when missing,
# since an ad-hoc rebuild means granting both again (music/build.sh to force).
[[ -d build/NoxMusic.app ]] || music/build.sh
MODEL="$HOME/.cache/hey-nox/vosk-model-small-en-us-0.15"
if [[ ! -d "$MODEL" ]]; then
  mkdir -p "${MODEL:h}"
  curl -fsSL -o "${MODEL:h}/m.zip" https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip
  unzip -q -o "${MODEL:h}/m.zip" -d "${MODEL:h}" && rm "${MODEL:h}/m.zip"
fi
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
print "Installed. Run the wake word with install/install-wake.sh. Test silently with:"
print "  $ROOT/install/hey-nox --simulate 'what time is it' --out /tmp/nox.wav"
