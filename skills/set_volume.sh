#!/bin/sh
# nox-skill: set_volume
# description: Set this Mac's speaker volume (0-100), or mute or unmute it.
# args: level:int Volume 0-100 (optional)
# args: mute:bool true to mute, false to unmute (optional)
# side-effects: yes
if [ -n "$NOX_ARG_MUTE" ]; then
  [ "$NOX_ARG_MUTE" = "true" ] && osascript -e 'set volume output muted true' && echo "Muted." && exit 0
  osascript -e 'set volume output muted false'
fi
if [ -n "$NOX_ARG_LEVEL" ]; then
  osascript -e "set volume output volume $NOX_ARG_LEVEL" && echo "Volume's at $NOX_ARG_LEVEL." && exit 0
fi
echo "Volume's at $(osascript -e 'output volume of (get volume settings)')."
