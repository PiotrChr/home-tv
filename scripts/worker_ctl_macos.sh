#!/bin/bash
set -euo pipefail

ACTION="${1:-status}"
INSTALL_DIR="${HOME_TV_WORKER_INSTALL_DIR:-$HOME/Library/Application Support/HomeTV Worker}"
CONFIG_DIR="${HOME_TV_WORKER_CONFIG_DIR:-$HOME/.config/home-tv}"
PLIST="$HOME/Library/LaunchAgents/com.hometv.conversion-worker.plist"
LABEL="com.hometv.conversion-worker"
DOMAIN="gui/$UID"

case "$ACTION" in
  up)
    launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || launchctl bootstrap "$DOMAIN" "$PLIST"
    launchctl kickstart -k "$DOMAIN/$LABEL"
    ;;
  down)
    launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
    ;;
  restart)
    launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || launchctl bootstrap "$DOMAIN" "$PLIST"
    launchctl kickstart -k "$DOMAIN/$LABEL"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL"
    ;;
  logs)
    tail -n 200 -F "$HOME/Library/Logs/HomeTV Worker/worker.log" "$HOME/Library/Logs/HomeTV Worker/worker-error.log"
    ;;
  doctor)
    set -a
    . "$CONFIG_DIR/worker.env"
    set +a
    "$INSTALL_DIR/venv/bin/home-tv-worker" --token-file "$CONFIG_DIR/worker-token" --worker-id-file "$CONFIG_DIR/worker-id" --doctor
    ;;
  *)
    echo "Usage: $0 {up|down|restart|status|logs|doctor}" >&2
    exit 2
    ;;
esac
