#!/bin/bash
set -euo pipefail

INSTALL_DIR="${HOME_TV_WORKER_INSTALL_DIR:-$HOME/Library/Application Support/HomeTV Worker}"
CONFIG_DIR="${HOME_TV_WORKER_CONFIG_DIR:-$HOME/.config/home-tv}"
PLIST="$HOME/Library/LaunchAgents/com.hometv.conversion-worker.plist"
LABEL="com.hometv.conversion-worker"
DOMAIN="gui/$UID"

launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
rm -f "$PLIST"
rm -rf "$INSTALL_DIR"
if [ "${1:-}" = "--purge" ]; then
  rm -rf "$CONFIG_DIR" "$HOME/Library/Logs/HomeTV Worker"
else
  echo "Preserved worker identity, token, and configuration in $CONFIG_DIR"
fi
