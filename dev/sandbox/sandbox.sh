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
#     added them without asking: that is how a real media player got in.
#     And anyone on the home network could do the onboarding and
#     become its owner. The sandbox must see only the fake devices.
#   - From inside the container, 127.0.0.1:8765 and 127.0.0.1:10300 lead
#     to the same ports on this computer, and nothing else does: there are
#     `bartimaeus serve` and Whisper. The rest of this computer stays out of
#     reach.
#   - Whisper (optional, "install --whisper") turns speech into text for
#     the Assist pipelines. It is a second service, bartimaeus-whisper, in
#     its own container, listening on localhost:10300 only. The model is
#     chosen for the language (Fluid Speech Pro for Italian): the first
#     start downloads it (about 850 MB) into
#     ~/.local/share/bartimaeus/whisper. Then the audio never leaves this
#     computer.
#   - Right after boot it waits 10 seconds: Podman's first command creates
#     its pause process (catatonit) and, if systemd reloads its units in the
#     meantime (the desktop does it at login), the start fails with
#     'protocol'. If the pause process is not there, the computer has just
#     booted.
#
# Usage: dev/sandbox/sandbox.sh COMMAND
#   install [--whisper] prepare data folder, configuration, Bartimaeus's integration and
#                       service, pull the image (run it again to update); --whisper adds Whisper
#   start               start HA (and Whisper) and wait until HA answers on http://localhost:8123
#   stop                stop HA (and Whisper)
#   status              tell whether the services are active and answer
#   log [whisper]       follow HA's logs, or Whisper's (Ctrl+C to quit)
#   show                print the service files, without changing anything
#   remove [--data]     remove the services; with --data also delete data, users, tokens and models
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="bartimaeus-ha"
IMAGE="ghcr.io/home-assistant/home-assistant:stable"
URL="http://localhost:8123"
DATA_DIR="${BARTIMAEUS_SANDBOX_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/sandbox}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
UNIT="$UNIT_DIR/$NAME.container"
WHISPER_NAME="bartimaeus-whisper"
WHISPER_IMAGE="docker.io/rhasspy/wyoming-whisper:3.11.1"
WHISPER_DIR="${BARTIMAEUS_WHISPER_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/whisper}"
WHISPER_UNIT="$UNIT_DIR/$WHISPER_NAME.container"
WHISPER_PORT=10300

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
# -T: from inside, these ports of 127.0.0.1 lead to this computer's (Bartimaeus, Whisper).
Network=pasta:-T,8765,-T,$WHISPER_PORT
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

whisper_unit_text() {
  cat <<EOF
# Written by Bartimaeus's dev/sandbox/sandbox.sh: run "install --whisper" again
# to update it, "remove" to remove it.
[Unit]
Description=Whisper speech recognition for Bartimaeus's sandbox Home Assistant

[Container]
ContainerName=$WHISPER_NAME
Image=$WHISPER_IMAGE
Network=pasta
PublishPort=127.0.0.1:$WHISPER_PORT:$WHISPER_PORT
Volume=$WHISPER_DIR:/data
# Italian by default, with Canary-1b-v2 (int8, about 1 GB, CC BY 4.0), downloaded
# and loaded at start: it takes the language as part of its prompt. The default
# for Italian, Fluid Speech Pro, guesses the language from the audio and writes
# a lone "sì" as the English letter "C".
Exec=--language it --stt-library onnx-asr --onnx-quantization int8

[Service]
ExecStartPre=/bin/sh -c '/usr/bin/pgrep -u %U -x catatonit >/dev/null || /bin/sleep 10'
Restart=on-failure
RestartSec=30
# The first start downloads the model.
TimeoutStartSec=900
# The model stays in memory: after hours of silence the system had moved
# half of it to swap, and the first sentence took 2 seconds instead of 0.3.
MemorySwapMax=0
EOF
}

whisper_installed() {
  [ -f "$WHISPER_UNIT" ]
}

whisper_responding() {
  # Wyoming is not HTTP: ask it to describe itself. An open port is not enough,
  # because Podman accepts the connection even before Whisper listens inside.
  local reply
  reply="$(timeout 3 bash -c "exec 3<>/dev/tcp/127.0.0.1/$WHISPER_PORT \
    && printf '{\"type\": \"describe\"}\n' >&3 && head -c 200 <&3" 2>/dev/null || true)"
  [[ "$reply" == *'"info"'* ]]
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
    # Bartimaeus's integration (custom_components/bartimaeus): a copy, updated at every install.
    mkdir -p "$DATA_DIR/custom_components"
    rm -rf "$DATA_DIR/custom_components/bartimaeus"
    cp -r "$HERE/../../custom_components/bartimaeus" "$DATA_DIR/custom_components/"
    find "$DATA_DIR/custom_components/bartimaeus" -name __pycache__ -prune -exec rm -rf {} +
    unit_text > "$UNIT"
    if ! podman image exists "$IMAGE"; then
      echo "Pulling the Home Assistant image (only once, it can take a few minutes)..."
      podman pull "$IMAGE"
    fi
    if [ "${2:-}" = "--whisper" ]; then
      mkdir -p "$WHISPER_DIR"
      whisper_unit_text > "$WHISPER_UNIT"
      if ! podman image exists "$WHISPER_IMAGE"; then
        echo "Pulling the Whisper image (about 730 MB, only once)..."
        podman pull "$WHISPER_IMAGE"
      fi
    fi
    systemctl --user daemon-reload
    echo
    echo "Done. The service is called $NAME and does not start by itself at boot."
    if whisper_installed; then
      echo "Whisper is installed too ($WHISPER_NAME): it starts and stops with HA."
    fi
    echo "Start it with: $0 start"
    ;;
  start)
    require_installed
    if whisper_installed; then
      # It does not wait for Whisper: the first time, the model takes a while to download.
      systemctl --user start --no-block "$WHISPER_NAME.service"
      echo "Starting Whisper in the background (the first time it downloads the model)."
    fi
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
    if whisper_installed; then
      systemctl --user stop "$WHISPER_NAME.service"
      echo "Whisper stopped."
    fi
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
    if whisper_installed; then
      if systemctl --user is-active --quiet "$WHISPER_NAME.service"; then
        if whisper_responding; then
          echo "Whisper: active, it answers on localhost:$WHISPER_PORT"
        else
          echo "Whisper: active, but it does not answer yet (downloading or loading the model?)."
        fi
      else
        echo "Whisper: stopped."
      fi
      echo "Whisper's models: $WHISPER_DIR"
    fi
    ;;
  log)
    require_installed
    if [ "${2:-}" = "whisper" ]; then
      journalctl --user -u "$WHISPER_NAME.service" -f
    else
      journalctl --user -u "$NAME.service" -f
    fi
    ;;
  show)
    unit_text
    echo
    whisper_unit_text
    ;;
  remove)
    systemctl --user stop "$NAME.service" "$WHISPER_NAME.service" 2>/dev/null || true
    rm -f "$UNIT" "$WHISPER_UNIT"
    systemctl --user daemon-reload
    echo "Services $NAME and $WHISPER_NAME removed."
    if [ "${2:-}" = "--data" ]; then
      rm -rf "$DATA_DIR" "$WHISPER_DIR"
      echo "Data, users, tokens and models in $DATA_DIR and $WHISPER_DIR deleted too."
    else
      echo "The data stays in $DATA_DIR and $WHISPER_DIR ('--data' deletes it)."
    fi
    echo "The images stay in Podman: 'podman rmi $IMAGE $WHISPER_IMAGE' remove them."
    ;;
  *)
    sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'
    exit 1
    ;;
esac
