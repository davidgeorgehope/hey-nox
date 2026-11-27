#!/bin/sh
# Run NoxMusic.app through LaunchServices (so its own TCC grants apply) and print its output.
APP="$(cd "$(dirname "$0")/.." && pwd)/build/NoxMusic.app"
OUT=$(mktemp -t noxmusic)
open -W -g -n -a "$APP" --args --out "$OUT" "$@"
cat "$OUT"
rm -f "$OUT"
