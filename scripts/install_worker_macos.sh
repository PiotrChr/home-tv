#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INSTALL_DIR="${HOME_TV_WORKER_INSTALL_DIR:-$HOME/Library/Application Support/HomeTV Worker}"
CONFIG_DIR="${HOME_TV_WORKER_CONFIG_DIR:-$HOME/.config/home-tv}"
CONFIG_FILE="$CONFIG_DIR/worker.env"
TOKEN_FILE="$CONFIG_DIR/worker-token"
LOG_DIR="$HOME/Library/Logs/HomeTV Worker"
LAUNCH_AGENTS="$HOME/Library/LaunchAgents"
PLIST="$LAUNCH_AGENTS/com.hometv.conversion-worker.plist"
LABEL="com.hometv.conversion-worker"
DOMAIN="gui/$UID"
PYTHON="${PYTHON:-python3}"

mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$LOG_DIR" "$LAUNCH_AGENTS"
chmod 700 "$CONFIG_DIR"

"$PYTHON" -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/python" -m pip install --upgrade pip
"$INSTALL_DIR/venv/bin/python" -m pip install --upgrade "$ROOT"

install -m 755 "$ROOT/scripts/home-tv-worker-run" "$INSTALL_DIR/run-worker"
if [ ! -f "$CONFIG_FILE" ]; then
  install -m 600 "$ROOT/deploy/worker/worker.env.example" "$CONFIG_FILE"
fi
chmod 600 "$CONFIG_FILE"
if [ -n "${HOME_TV_WORKER_TOKEN:-}" ]; then
  printf '%s\n' "$HOME_TV_WORKER_TOKEN" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
elif [ ! -s "$TOKEN_FILE" ]; then
  echo "Set HOME_TV_WORKER_TOKEN for installation or place the token in $TOKEN_FILE" >&2
  exit 2
fi
chmod 600 "$TOKEN_FILE"

RUNNER_ESCAPED=$(printf '%s' "$INSTALL_DIR" | sed 's/[\/&]/\\&/g')
LOG_ESCAPED=$(printf '%s' "$LOG_DIR" | sed 's/[\/&]/\\&/g')
sed -e "s/__RUNNER__/$RUNNER_ESCAPED\\/run-worker/g" -e "s/__LOG_DIR__/$LOG_ESCAPED/g" \
  "$ROOT/deploy/worker/macos/com.hometv.conversion-worker.plist.tpl" > "$PLIST"
plutil -lint "$PLIST" >/dev/null

launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "$DOMAIN" "$PLIST"
launchctl kickstart -k "$DOMAIN/$LABEL"

echo "Installed HomeTV worker. Run 'make worker-doctor' to validate mounts and credentials."
