#!/bin/bash
# Install hook-5g as a system LaunchDaemon (macOS). Run with sudo from the repo.
#   sudo launchd/install.sh                 label hook-5g, python3 from PATH
#   sudo LABEL=uk.example.hook-5g PYTHON=/usr/local/bin/python3 launchd/install.sh
#   OLD_LABEL=...                           an earlier daemon to stop first
# Only one instance may run per modem: two would keep kicking each other out of the modem's login session.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="${LABEL:-hook-5g}"
PYTHON="${PYTHON:-$(sudo -u "${SUDO_USER:-root}" bash -lc 'command -v python3')}"
PLIST="/Library/LaunchDaemons/$LABEL.plist"
[ -f "$ROOT/config/settings.json" ] || { echo "create config/settings.json first (see config/settings.example.json)"; exit 1; }

mkdir -p "$ROOT/logs"
sed -e "s|@LABEL@|$LABEL|g" -e "s|@PYTHON@|$PYTHON|g" -e "s|@ROOT@|$ROOT|g" \
    "$ROOT/launchd/hook-5g.plist.in" > "$ROOT/launchd/$LABEL.plist"
if [ -n "${OLD_LABEL:-}" ]; then
  launchctl bootout "system/$OLD_LABEL" 2>/dev/null || true
  rm -f "/Library/LaunchDaemons/$OLD_LABEL.plist"
fi
launchctl bootout "system/$LABEL" 2>/dev/null || true
install -m 644 -o root -g wheel "$ROOT/launchd/$LABEL.plist" "$PLIST"
launchctl bootstrap system "$PLIST"
sleep 6
launchctl print "system/$LABEL" | grep -E '^\s+(state|pid) ='
tail -3 "$ROOT/logs/monitor.log"
