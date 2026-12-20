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
#   - From inside the container, 127.0.0.1:8765, 127.0.0.1:10300 and
#     127.0.0.1:10200 lead to the same ports on this computer, and nothing
#     else does: there are `bartimaeus serve`, Whisper and Piper. The rest of
#     this computer stays out of reach.
#   - Whisper (optional) turns speech into text for the Assist pipelines.
#     It is a second service, bartimaeus-sandbox-whisper, in its own container,
#     listening on localhost:10300 only: the audio never leaves this
#     computer. There are two ways to install it, one at a time:
#       install --whisper      Canary-1b-v2 on the processor. The first
#                              start downloads it (about 1 GB).
#       install --whisper-gpu  Whisper large-v3-turbo on an NVIDIA card,
#                              told the words to expect: the list in
#                              BARTIMAEUS_SPEECH_HINTS, taken from the
#                              environment or from the env file
#                              (BARTIMAEUS_ENV, or .env.sandbox in the
#                              repository). It needs the NVIDIA Container
#                              Toolkit, and downloads the card's libraries
#                              at install (about 1.3 GB) and the model at
#                              the first start (about 1.6 GB).
#     Models and libraries live in ~/.local/share/bartimaeus/sandbox-whisper.
#     Set BARTIMAEUS_WHISPER_DATA to use another folder: "install" then keeps
#     using it, until it is given another.
#   - Piper, installed with Whisper, reads the replies aloud for the voice
#     clients that do not speak them themselves (Home Assistant's app). A
#     third service, bartimaeus-sandbox-piper, on localhost:10200 only, on the
#     processor. The voice is it_IT-paola-medium unless BARTIMAEUS_PIPER_VOICE
#     says another; the first start downloads it (about 60 MB) into
#     ~/.local/share/bartimaeus/sandbox-piper. In HA it is added as a Wyoming service
#     (127.0.0.1, port 10200) and chosen as a pipeline's voice.
#   - Right after boot it waits 10 seconds: Podman's first command creates
#     its pause process (catatonit) and, if systemd reloads its units in the
#     meantime (the desktop does it at login), the start fails with
#     'protocol'. If the pause process is not there, the computer has just
#     booted.
#
# Usage: dev/sandbox/sandbox.sh COMMAND
#   install [--whisper|--whisper-gpu]
#                       prepare data folder, configuration, Bartimaeus's integration and
#                       service, pull the image (run it again to update); the option adds Whisper
#                       and Piper
#   start               start HA (and Whisper, Piper) and wait until HA answers on http://localhost:8123
#   stop                stop HA (and Whisper, Piper)
#   status              tell whether the services are active and answer
#   log [whisper|piper] follow HA's logs, or Whisper's, or Piper's (Ctrl+C to quit)
#   show [--whisper-gpu]
#                       print the service files, without changing anything
#   remove [--data]     remove the services; with --data also delete data, users, tokens and models
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="bartimaeus-ha"
IMAGE="ghcr.io/home-assistant/home-assistant:stable"
URL="http://localhost:8123"
DATA_DIR="${BARTIMAEUS_SANDBOX_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/sandbox}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
UNIT="$UNIT_DIR/$NAME.container"
# Not bartimaeus-whisper and bartimaeus-piper, nor their folders: those are
# `bartimaeus setup`'s, which may run on this same computer.
WHISPER_NAME="bartimaeus-sandbox-whisper"
WHISPER_IMAGE="docker.io/rhasspy/wyoming-whisper:3.11.1"
WHISPER_DIR="${BARTIMAEUS_WHISPER_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/sandbox-whisper}"
WHISPER_UNIT="$UNIT_DIR/$WHISPER_NAME.container"
WHISPER_PORT=10300
WHISPER_GPU_MODEL="large-v3-turbo"
# Inside Whisper's data folder: the NVIDIA libraries the image does not carry.
CUDA_LIBS="cuda-libs"
PIPER_NAME="bartimaeus-sandbox-piper"
PIPER_IMAGE="docker.io/rhasspy/wyoming-piper:2.5.7"
PIPER_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/sandbox-piper"
PIPER_UNIT="$UNIT_DIR/$PIPER_NAME.container"
PIPER_PORT=10200
PIPER_VOICE="${BARTIMAEUS_PIPER_VOICE:-it_IT-paola-medium}"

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
# -T: from inside, these ports of 127.0.0.1 lead to this computer's (Bartimaeus, Whisper, Piper).
Network=pasta:-T,8765,-T,$WHISPER_PORT,-T,$PIPER_PORT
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

whisper_gpu_unit_text() {
  # $1: the words to expect, or nothing.
  local prompt=""
  if [ -n "${1:-}" ]; then
    prompt=" --initial-prompt \"$1\""
  fi
  cat <<EOF
# Written by Bartimaeus's dev/sandbox/sandbox.sh: run "install --whisper-gpu"
# again to update it, "remove" to remove it.
[Unit]
Description=Whisper speech recognition on the NVIDIA card for Bartimaeus's sandbox Home Assistant

[Container]
ContainerName=$WHISPER_NAME
Image=$WHISPER_IMAGE
Network=pasta
PublishPort=127.0.0.1:$WHISPER_PORT:$WHISPER_PORT
Volume=$WHISPER_DIR:/data
# The NVIDIA card, by the name the NVIDIA Container Toolkit gives it.
AddDevice=nvidia.com/gpu=all
SecurityLabelDisable=true
# cuBLAS and cuDNN are not in the image: "install --whisper-gpu" puts them here.
Environment=LD_LIBRARY_PATH=/data/$CUDA_LIBS/nvidia/cublas/lib:/data/$CUDA_LIBS/nvidia/cudnn/lib
# Italian, with Whisper $WHISPER_GPU_MODEL (about 1.6 GB), downloaded at the first
# start. --vad-filter leaves out what is not speech. --initial-prompt is the
# list of words to expect, the names of the house: without it Whisper writes
# them as it hears them. On a cough it may write a piece of that list, which
# is why Bartimaeus gets the same list as BARTIMAEUS_SPEECH_HINTS.
Exec=--device cuda --language it --stt-library faster-whisper --model $WHISPER_GPU_MODEL --vad-filter$prompt

[Service]
ExecStartPre=/bin/sh -c '/usr/bin/pgrep -u %U -x catatonit >/dev/null || /bin/sleep 10'
# Without the card Whisper fails at start, after about half a minute, and is
# started again 30 seconds later. After a suspend that is not enough: the
# container sees the card again only once the driver's module is reloaded
# (sudo modprobe -r nvidia_uvm && sudo modprobe nvidia_uvm) or the computer
# restarts.
Restart=on-failure
RestartSec=30
# The first start downloads the model.
TimeoutStartSec=900
MemorySwapMax=0
EOF
}

speech_hints() {
  # The words Whisper should expect: the list Bartimaeus gets as
  # BARTIMAEUS_SPEECH_HINTS, from the environment or from the env file.
  local hints="${BARTIMAEUS_SPEECH_HINTS:-}" file line
  if [ -z "$hints" ]; then
    file="${BARTIMAEUS_ENV:-$HERE/../../.env.sandbox}"
    if [ -f "$file" ]; then
      line="$(grep -E '^[[:space:]]*(export[[:space:]]+)?BARTIMAEUS_SPEECH_HINTS=' "$file" | tail -n 1 || true)"
      hints="${line#*=}"
      hints="${hints%$'\r'}"
      # Quotes around the value, as an env file allows.
      case "$hints" in
        \"*\") hints="${hints#\"}"; hints="${hints%\"}" ;;
        \'*\') hints="${hints#\'}"; hints="${hints%\'}" ;;
      esac
    fi
  fi
  printf '%s' "$hints"
}

check_hints() {
  # The list becomes one quoted argument on the service's command line.
  case "$1" in
    *[\"\\%\$\`]*|*$'\n'*)
      echo "BARTIMAEUS_SPEECH_HINTS has a character the service file cannot carry:" >&2
      echo "a double quote, a backslash, %, \$, a backtick or a newline." >&2
      exit 1 ;;
  esac
}

require_nvidia() {
  # Podman finds the card by the name the NVIDIA Container Toolkit registers.
  if ! grep -qs 'nvidia.com/gpu' /etc/cdi/* /var/run/cdi/*; then
    echo "Podman sees no NVIDIA card: no nvidia.com/gpu device in /etc/cdi or /var/run/cdi." >&2
    echo "Install the NVIDIA Container Toolkit, then list the card for Podman:" >&2
    echo "  sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml" >&2
    exit 1
  fi
}

pull_whisper_image() {
  if ! podman image exists "$WHISPER_IMAGE"; then
    echo "Pulling the Whisper image (about 730 MB, only once)..."
    podman pull "$WHISPER_IMAGE"
  fi
}

install_cuda_libs() {
  # Whisper on the card needs cuBLAS 12 and cuDNN 9, which the image does not
  # carry. pip, in a throwaway container, unpacks NVIDIA's packages into the
  # data folder: nothing is installed on this computer.
  local libs="$WHISPER_DIR/$CUDA_LIBS/nvidia"
  if [ -f "$libs/cublas/lib/libcublas.so.12" ] && [ -f "$libs/cudnn/lib/libcudnn.so.9" ]; then
    return
  fi
  echo "Downloading NVIDIA's cuBLAS and cuDNN (about 1.3 GB, 1.9 GB on disk, only once)..."
  podman run --rm --volume "$WHISPER_DIR:/data" --security-opt label=disable \
    --entrypoint /usr/src/.venv/bin/python3 "$WHISPER_IMAGE" \
    -m pip install --quiet --no-cache-dir --no-deps --only-binary=:all: --upgrade \
    --target "/data/$CUDA_LIBS" "nvidia-cublas-cu12==12.*" "nvidia-cudnn-cu12==9.*"
}

current_whisper_dir() {
  # The folder of the Whisper this script installed, if any.
  local unit
  for unit in "$WHISPER_UNIT" "$UNIT_DIR/bartimaeus-whisper.container"; do
    if head -n 1 "$unit" 2>/dev/null | grep -q "^# Written by Bartimaeus's dev/sandbox/sandbox.sh"; then
      sed -n 's|^Volume=\(.*\):/data$|\1|p' "$unit" | head -n 1
      return
    fi
  done
}

move_old_voice() {
  # Before, the sandbox used the setup's names: bartimaeus-whisper and
  # bartimaeus-piper, with their folders. Only what this script wrote moves.
  local old new old_dir new_dir
  for pair in "bartimaeus-whisper $WHISPER_NAME whisper $WHISPER_DIR" \
              "bartimaeus-piper $PIPER_NAME piper $PIPER_DIR"; do
    read -r old new old_dir new_dir <<<"$pair"
    old_dir="${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/$old_dir"
    if head -n 1 "$UNIT_DIR/$old.container" 2>/dev/null \
        | grep -q "^# Written by Bartimaeus's dev/sandbox/sandbox.sh"; then
      systemctl --user stop "$old.service" 2>/dev/null || true
      rm -f "$UNIT_DIR/$old.container"
      echo "Removed the sandbox's old service $old: it is now $new."
      if [ -d "$old_dir" ] && [ ! -e "$new_dir" ]; then
        mv "$old_dir" "$new_dir"
        echo "Moved $old_dir to $new_dir."
      fi
    fi
  done
}

whisper_installed() {
  [ -f "$WHISPER_UNIT" ]
}

piper_installed() {
  [ -f "$PIPER_UNIT" ]
}

piper_unit_text() {
  cat <<EOF
# Written by Bartimaeus's dev/sandbox/sandbox.sh: run "install --whisper" or
# "install --whisper-gpu" again to update it, "remove" to remove it.
[Unit]
Description=Piper speech synthesis for Bartimaeus's sandbox Home Assistant

[Container]
ContainerName=$PIPER_NAME
Image=$PIPER_IMAGE
# Its own network, like Whisper's: HA reaches it through its -T port. Sharing
# HA's network instead would keep HA's container from being recreated.
Network=pasta
PublishPort=127.0.0.1:$PIPER_PORT:$PIPER_PORT
Volume=$PIPER_DIR:/data
Exec=--voice $PIPER_VOICE

[Service]
ExecStartPre=/bin/sh -c '/usr/bin/pgrep -u %U -x catatonit >/dev/null || /bin/sleep 10'
Restart=on-failure
RestartSec=30
# The first start downloads the voice.
TimeoutStartSec=300
EOF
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
    whisper="${2:-}"
    case "$whisper" in
      ""|--whisper|--whisper-gpu) ;;
      *) echo "Unknown option: $whisper (use --whisper or --whisper-gpu)." >&2; exit 1 ;;
    esac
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
    hints=""
    if [ "$whisper" = "--whisper-gpu" ]; then
      require_nvidia
      hints="$(speech_hints)"
      check_hints "$hints"
    fi
    mkdir -p "$DATA_DIR" "$UNIT_DIR"
    if [ -z "${BARTIMAEUS_WHISPER_DATA:-}" ]; then
      # The folder already in use stays, models and libraries with it; the
      # setup's folder, used before, moves to the sandbox's own.
      in_use="$(current_whisper_dir)"
      if [ -n "$in_use" ] && [ "$in_use" != "${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/whisper" ]; then
        WHISPER_DIR="$in_use"
      fi
    fi
    move_old_voice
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
    if [ "$whisper" = "--whisper" ]; then
      mkdir -p "$WHISPER_DIR"
      whisper_unit_text > "$WHISPER_UNIT"
      pull_whisper_image
    elif [ "$whisper" = "--whisper-gpu" ]; then
      mkdir -p "$WHISPER_DIR"
      pull_whisper_image
      install_cuda_libs
      whisper_gpu_unit_text "$hints" > "$WHISPER_UNIT"
      if [ -z "$hints" ]; then
        echo "No BARTIMAEUS_SPEECH_HINTS found: Whisper will not be told the names of the house."
      fi
    fi
    if [ -n "$whisper" ]; then
      mkdir -p "$PIPER_DIR"
      piper_unit_text > "$PIPER_UNIT"
      if ! podman image exists "$PIPER_IMAGE"; then
        echo "Pulling Piper's image (only once)..."
        podman pull "$PIPER_IMAGE"
      fi
    fi
    systemctl --user daemon-reload
    echo
    echo "Done. The service is called $NAME and does not start by itself at boot."
    if whisper_installed; then
      echo "Whisper is installed too ($WHISPER_NAME): it starts and stops with HA."
    fi
    if piper_installed; then
      echo "Piper is installed too ($PIPER_NAME, voice $PIPER_VOICE): it starts and stops with HA."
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
    if piper_installed; then
      systemctl --user start --no-block "$PIPER_NAME.service"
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
    if piper_installed; then
      systemctl --user stop "$PIPER_NAME.service"
      echo "Piper stopped."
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
    if piper_installed; then
      if systemctl --user is-active --quiet "$PIPER_NAME.service"; then
        echo "Piper: active on localhost:$PIPER_PORT"
      else
        echo "Piper: stopped."
      fi
    fi
    ;;
  log)
    require_installed
    if [ "${2:-}" = "whisper" ]; then
      journalctl --user -u "$WHISPER_NAME.service" -f
    elif [ "${2:-}" = "piper" ]; then
      journalctl --user -u "$PIPER_NAME.service" -f
    else
      journalctl --user -u "$NAME.service" -f
    fi
    ;;
  show)
    unit_text
    echo
    if [ "${2:-}" = "--whisper-gpu" ]; then
      hints="$(speech_hints)"
      check_hints "$hints"
      whisper_gpu_unit_text "$hints"
    else
      whisper_unit_text
    fi
    echo
    piper_unit_text
    ;;
  remove)
    systemctl --user stop "$NAME.service" "$WHISPER_NAME.service" "$PIPER_NAME.service" \
      2>/dev/null || true
    rm -f "$UNIT" "$WHISPER_UNIT" "$PIPER_UNIT"
    systemctl --user daemon-reload
    echo "Services $NAME, $WHISPER_NAME and $PIPER_NAME removed."
    if [ "${2:-}" = "--data" ]; then
      rm -rf "$DATA_DIR" "$WHISPER_DIR" "$PIPER_DIR"
      echo "Data, users, tokens, models and voices in $DATA_DIR, $WHISPER_DIR and $PIPER_DIR deleted."
    else
      echo "The data stays in $DATA_DIR, $WHISPER_DIR and $PIPER_DIR ('--data' deletes it)."
    fi
    echo "The images stay in Podman: 'podman rmi $IMAGE $WHISPER_IMAGE' remove them."
    ;;
  *)
    sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'
    exit 1
    ;;
esac
