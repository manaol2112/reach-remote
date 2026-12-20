#!/bin/sh
# Starts the helper at login. Run only after `python -m reach serve` works by hand.
#
# Permissions note: under launchd, macOS attributes Screen Recording and
# Accessibility to the Python binary itself, not to Terminal. After installing,
# check ~/Library/Logs/reach.log and run doctor from the agent's point of view;
# you will probably need to add the real Python binary (find it with
# `.venv/bin/python -c "import os, sys; print(os.path.realpath(sys.executable))"`)
# to both lists in System Settings > Privacy & Security.
set -eu
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$HOME/Library/LaunchAgents/com.reach.helper.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" \
  "$REPO/launchd/com.reach.helper.plist.template" > "$DEST"
launchctl bootout "gui/$(id -u)/com.reach.helper" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "Installed $DEST"
echo "Log: $HOME/Library/Logs/reach.log"
echo "Remove with: launchctl bootout gui/$(id -u)/com.reach.helper && rm \"$DEST\""
