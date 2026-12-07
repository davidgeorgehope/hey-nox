#!/bin/zsh
# Build the audio helper, make the venv, and create ~/.config/hey-nox. Safe to rerun.
set -euo pipefail
ROOT="${0:A:h:h}"
cd "$ROOT"
mkdir -p build
# Multi-file swiftc only allows top-level code in a file named main.swift, so stage the entry points.
build_swift() {  # build_swift <entry.swift> <output> [extra swiftc args...] -- <support files...>
  local entry="$1" out="$2"; shift 2
  local extra=() support=()
  while (( $# )); do [[ "$1" == "--" ]] && { shift; break; }; extra+=("$1"); shift; done
  support=("$@")
  local stage; stage="$(mktemp -d)"
  cp "$entry" "$stage/main.swift"
  swiftc -O "$stage/main.swift" "${support[@]}" -o "$out" "${extra[@]}"
  rm -rf "$stage"
}
build_swift audio/NoxAudio.swift build/nox-audio -- audio/MicPolicy.swift
build_swift audio/NoxEar.swift build/nox-ear -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker audio/Info.plist -- audio/MicPolicy.swift audio/MicDevices.swift
# NoxMusic holds the Music Automation + Accessibility grants: only build it when missing,
# since an ad-hoc rebuild means granting both again (music/build.sh to force).
[[ -d build/NoxMusic.app ]] || music/build.sh
[[ -d .venv ]] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
# The Vosk model lives in ~/.local/share/hey-nox (not ~/.cache, which gets cleaned); the wake
# listener also re-fetches it by itself if it goes missing.
.venv/bin/python -c "from heynox import model; print(model.ensure())"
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
