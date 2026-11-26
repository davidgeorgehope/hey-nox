#!/bin/zsh
# Install the always-on wake word as a LaunchAgent (nox-ear -> heynox.wake).
#
# macOS asks once to let nox-ear use the microphone: click Allow on the screen.
# If another wake listener is already running, pass its LaunchAgent label as $1.
# It is stopped only after nox-ear is hearing real audio, so a denied prompt
# never leaves the house without a wake word. Safe to rerun.
set -euo pipefail
ROOT="${0:A:h:h}"
LABEL=com.heynox.ear
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
OLD="${1:-}"
STATUS="${HEYNOX_CONFIG:-$HOME/.config/hey-nox}/wake.status"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$ROOT/build/nox-ear</string><string>$ROOT</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/hey-nox-ear.err.log</string>
</dict></plist>
PL
launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
rm -f "$STATUS"
launchctl bootstrap "gui/$UID" "$PLIST"
print "nox-ear started. If a microphone prompt appears, click Allow."
for i in {1..720}; do   # wait up to an hour for the click
  if [[ -f "$STATUS" ]] && python3 - "$STATUS" <<'PY'
import json, sys, time
s = json.load(open(sys.argv[1]))
sys.exit(0 if time.time() - s["ts"] < 15 and s["peak_rms"] > 0 else 1)
PY
  then
    print "nox-ear is hearing the microphone."
    if [[ -n "$OLD" ]]; then
      launchctl bootout "gui/$UID/$OLD" 2>/dev/null && print "Stopped old wake listener $OLD."
    fi
    exit 0
  fi
  sleep 5
done
print "nox-ear never heard audio (microphone permission denied?). Left the old listener alone." >&2
exit 1
