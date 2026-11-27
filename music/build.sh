#!/bin/sh
# Build build/NoxMusic.app. Signed with the first Apple Development identity if it is
# usable, so the Accessibility / Automation grants survive rebuilds; ad-hoc otherwise.
set -e
cd "$(dirname "$0")/.."
APP=build/NoxMusic.app
mkdir -p "$APP/Contents/MacOS"
cp music/Info.plist "$APP/Contents/Info.plist"
swiftc -O music/NoxMusic.swift -o "$APP/Contents/MacOS/NoxMusic"
ID=$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Apple Development/{print $2; exit}')
# A locked login keychain (ssh sessions) makes the identity unusable: fall back to ad-hoc.
if [ -z "$ID" ] || ! codesign --force --sign "$ID" --identifier com.heynox.music "$APP" 2>/dev/null; then
  ID=""
  codesign --force --sign - --identifier com.heynox.music "$APP"
fi
echo "built $APP (${ID:-ad-hoc; rebuilding means granting Accessibility and Automation again})"
