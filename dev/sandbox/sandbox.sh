#!/usr/bin/env bash
# Sandbox Home Assistant for Bartimaeus, in a rootless Podman container.
#
# It runs as a systemd service of your user, written with Quadlet: no sudo,
# no Docker. It uses the official image and the Demo integration, which
# creates fake devices. It does not start by itself at boot: you start it
# when you need it.
#
#   - HA's data and configuration (users and tokens included) live in
#     ~/.local/share/bartimaeus/sandbox, outside the repository. Set
#     BARTIMAEUS_SANDBOX_DATA to use another folder.
#   - HA runs as root in the container, and rootless Podman maps that root
#     to your user: the files in the data folder are already yours. That is
#     why UserNS=keep-id is not needed: it would run HA as a normal user,
#     while the image is meant to start as root.
#   - It sits in a private Podman network, and port 8123 is open on
#     localhost only. With the computer's network (Network=host) HA received
#     the announcements of the devices in the house and, before onboarding,
#     added them without asking: that is how the real Chromecast in the living
#     room got in. And anyone on the home network could do the onboarding and
#     become its owner. The sandbox must see only the fake devices.
#   - Right after boot it waits 10 seconds: Podman's first command creates
#     its pause process (catatonit) and, if systemd reloads its units in the
#     meantime (the desktop does it at login), the start fails with
#     'protocol'. If the pause process is not there, the computer has just
#     booted.
#
# Usage: dev/sandbox/sandbox.sh COMMAND
#   install         prepare data folder, configuration and service, pull the image (run it again to update)
#   start           start HA and wait until it answers on http://localhost:8123
#   stop            stop HA
#   status          tell whether the service is active and HA answers
#   log             follow HA's logs (Ctrl+C to quit)
#   show            print the service file, without changing anything
#   remove [--data] remove the service; with --data also delete data, users and tokens
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="bartimaeus-ha"
IMAGE="ghcr.io/home-assistant/home-assistant:stable"
URL="http://localhost:8123"
DATA_DIR="${BARTIMAEUS_SANDBOX_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/sandbox}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
UNIT="$UNIT_DIR/$NAME.container"

unit_text() {
  # Quadlet wants paths without quotes, and escapes spaces by itself.
  cat <<EOF
# Written by Bartimaeus's dev/sandbox/sandbox.sh: run "install" again to
# update it, "remove" to remove it.
[Unit]
Description=Sandbox Home Assistant for Bartimaeus

[Container]
ContainerName=$NAME
Image=$IMAGE
# Private network, not the computer's: no discovery of the devices in the house.
Network=pasta
PublishPort=127.0.0.1:8123:8123
Volume=$DATA_DIR:/config
Timezone=local
# Time to close the database properly, as HA's documentation recommends.
StopTimeout=60

[Service]
ExecStartPre=/bin/sh -c '/usr/bin/pgrep -u %U -x catatonit >/dev/null || /bin/sleep 10'
Restart=on-failure
RestartSec=30
TimeoutStartSec=300
EOF
}

responding() {
  # While starting, HA does not answer; afterwards the home page gives 200 or a redirect.
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$URL/" || true)"
  [[ "$code" =~ ^(200|302)$ ]]
}

require_installed() {
  if [ ! -f "$UNIT" ]; then
    echo "The service is not installed: run '$0 install' first." >&2
    exit 1
  fi
}

case "${1:-}" in
  install)
    command -v podman >/dev/null || { echo "Podman is not installed." >&2; exit 1; }
    if [ ! -x /usr/libexec/podman/quadlet ] && [ ! -x /usr/lib/podman/quadlet ]; then
      echo "Quadlet is missing: it comes with Podman 4.4 or later." >&2
      exit 1
    fi
    case "$DATA_DIR" in
      *:*|*$'\n'*)
        echo "The data path contains ':' or a newline, which Podman cannot mount: $DATA_DIR" >&2
        exit 1 ;;
    esac
    mkdir -p "$DATA_DIR" "$UNIT_DIR"
    if [ ! -f "$DATA_DIR/configuration.yaml" ]; then
      cp "$HERE/configuration.yaml" "$DATA_DIR/configuration.yaml"
      echo "Configuration copied to $DATA_DIR."
    elif ! cmp -s "$HERE/configuration.yaml" "$DATA_DIR/configuration.yaml"; then
      cp "$DATA_DIR/configuration.yaml" "$DATA_DIR/configuration.yaml.previous"
      cp "$HERE/configuration.yaml" "$DATA_DIR/configuration.yaml"
      echo "Configuration updated in $DATA_DIR (the previous one is in configuration.yaml.previous)."
      echo "If HA is running, restart it: '$0 stop' and then '$0 start'."
    fi
    unit_text > "$UNIT"
    if ! podman image exists "$IMAGE"; then
      echo "Pulling the Home Assistant image (only once, it can take a few minutes)..."
      podman pull "$IMAGE"
    fi
    systemctl --user daemon-reload
    echo
    echo "Done. The service is called $NAME and does not start by itself at boot."
    echo "Start it with: $0 start"
    ;;
  start)
    require_installed
    systemctl --user start "$NAME.service"
    echo -n "Starting Home Assistant (the first time it takes a few minutes)"
    for _ in $(seq 1 120); do
      if responding; then
        echo
        echo "Home Assistant answers on $URL"
        exit 0
      fi
      echo -n "."
      sleep 3
    done
    echo
    echo "After 6 minutes HA still does not answer: look at the logs with '$0 log'." >&2
    exit 1
    ;;
  stop)
    require_installed
    systemctl --user stop "$NAME.service"
    echo "Home Assistant stopped."
    ;;
  status)
    require_installed
    if systemctl --user is-active --quiet "$NAME.service"; then
      if responding; then
        echo "Active: Home Assistant answers on $URL"
      else
        echo "The service is active, but HA does not answer yet (is it starting?)."
      fi
    else
      echo "Stopped. Start it with: $0 start"
    fi
    echo "Data: $DATA_DIR"
    ;;
  log)
    require_installed
    journalctl --user -u "$NAME.service" -f
    ;;
  show)
    unit_text
    ;;
  remove)
    systemctl --user stop "$NAME.service" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl --user daemon-reload
    echo "Service $NAME removed."
    if [ "${2:-}" = "--data" ]; then
      rm -rf "$DATA_DIR"
      echo "Data, users and tokens in $DATA_DIR deleted too."
    else
      echo "The data stays in $DATA_DIR ('--data' deletes it)."
    fi
    echo "The image stays in Podman: 'podman rmi $IMAGE' removes it."
    ;;
  *)
    sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'
    exit 1
    ;;
esac
