#!/usr/bin/env bash
# Home Assistant di prova per Bartimaeus, in un container Podman senza root.
#
# Gira come servizio systemd del tuo utente, scritto con Quadlet: niente sudo,
# niente Docker. Usa l'immagine ufficiale e l'integrazione Demo, che crea
# dispositivi finti. Non parte da solo all'accensione: lo avvii quando serve.
#
#   - Dati e configurazione di HA (utenti e token compresi) stanno in
#     ~/.local/share/bartimaeus/ha-prova, fuori dal repository. La cartella si
#     cambia con BARTIMAEUS_HA_DATI.
#   - HA nel container gira come root, e Podman senza root lo fa corrispondere
#     al tuo utente: i file nella cartella dei dati sono già tuoi. Per questo
#     non serve UserNS=keep-id, che farebbe girare HA come utente normale
#     mentre l'immagine è pensata per partire come root.
#   - Sta in una rete privata di Podman e la porta 8123 è aperta solo su
#     localhost. Con la rete del computer (Network=host) HA riceveva gli
#     annunci dei dispositivi di casa e, prima dell'onboarding, li aggiungeva
#     senza chiedere: così era entrato il Chromecast vero del salotto. E
#     chiunque sulla rete di casa poteva fare l'onboarding e diventarne il
#     proprietario. La casa di prova deve vedere solo i dispositivi finti.
#   - Subito dopo l'accensione aspetta 10 secondi: il primo comando di Podman
#     crea il suo processo di pausa e, se intanto systemd ricarica le unità
#     (il desktop lo fa al login), l'avvio fallisce con 'protocol'. Se il
#     processo di pausa non c'è, il computer si è appena acceso.
#
# Uso: sviluppo/ha-prova/ha-prova.sh COMANDO
#   installa         prepara cartella, configurazione e servizio, scarica l'immagine (rilancialo per aggiornare)
#   avvia            avvia HA e aspetta che risponda su http://localhost:8123
#   ferma            ferma HA
#   stato            dice se il servizio è attivo e se HA risponde
#   log              segue i log di HA (Ctrl+C per uscire)
#   mostra           mostra il file del servizio, senza cambiare niente
#   rimuovi [--dati] toglie il servizio; con --dati cancella anche dati, utenti e token
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="bartimaeus-ha"
IMAGE="ghcr.io/home-assistant/home-assistant:stable"
URL="http://localhost:8123"
DATA_DIR="${BARTIMAEUS_HA_DATI:-${XDG_DATA_HOME:-$HOME/.local/share}/bartimaeus/ha-prova}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
UNIT="$UNIT_DIR/$NAME.container"

unit_text() {
  # Quadlet vuole i percorsi senza virgolette e protegge da sé gli spazi.
  cat <<EOF
# Scritto da sviluppo/ha-prova/ha-prova.sh di Bartimaeus: rilancia "installa" per
# aggiornarlo, "rimuovi" per toglierlo.
[Unit]
Description=Home Assistant di prova per Bartimaeus

[Container]
ContainerName=$NAME
Image=$IMAGE
# Rete privata, non quella del computer: niente scoperta dei dispositivi di casa.
Network=pasta
PublishPort=127.0.0.1:8123:8123
Volume=$DATA_DIR:/config
Timezone=local
# Tempo per chiudere bene il database, come consiglia la documentazione di HA.
StopTimeout=60

[Service]
ExecStartPre=/bin/sh -c '/usr/bin/pgrep -u %U -x catatonit >/dev/null || /bin/sleep 10'
Restart=on-failure
RestartSec=30
TimeoutStartSec=300
EOF
}

responding() {
  # Durante l'avvio HA non risponde; dopo, la pagina iniziale dà 200 o un rinvio.
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$URL/" || true)"
  [[ "$code" =~ ^(200|302)$ ]]
}

require_installed() {
  if [ ! -f "$UNIT" ]; then
    echo "Il servizio non è installato: lancia prima '$0 installa'." >&2
    exit 1
  fi
}

case "${1:-}" in
  installa)
    command -v podman >/dev/null || { echo "Podman non è installato." >&2; exit 1; }
    if [ ! -x /usr/libexec/podman/quadlet ] && [ ! -x /usr/lib/podman/quadlet ]; then
      echo "Manca Quadlet: arriva con Podman 4.4 o successivo." >&2
      exit 1
    fi
    case "$DATA_DIR" in
      *:*|*$'\n'*)
        echo "Il percorso dei dati contiene ':' o un a capo, che Podman non sa montare: $DATA_DIR" >&2
        exit 1 ;;
    esac
    mkdir -p "$DATA_DIR" "$UNIT_DIR"
    if [ ! -f "$DATA_DIR/configuration.yaml" ]; then
      cp "$HERE/configuration.yaml" "$DATA_DIR/configuration.yaml"
      echo "Configurazione copiata in $DATA_DIR."
    elif ! cmp -s "$HERE/configuration.yaml" "$DATA_DIR/configuration.yaml"; then
      cp "$DATA_DIR/configuration.yaml" "$DATA_DIR/configuration.yaml.prima"
      cp "$HERE/configuration.yaml" "$DATA_DIR/configuration.yaml"
      echo "Configurazione aggiornata in $DATA_DIR (la precedente è in configuration.yaml.prima)."
      echo "Se HA è acceso, riavvialo: '$0 ferma' e poi '$0 avvia'."
    fi
    unit_text > "$UNIT"
    if ! podman image exists "$IMAGE"; then
      echo "Scarico l'immagine di Home Assistant (una volta sola, può richiedere qualche minuto)..."
      podman pull "$IMAGE"
    fi
    systemctl --user daemon-reload
    echo
    echo "Fatto. Il servizio si chiama $NAME e non parte da solo all'accensione."
    echo "Avvialo con: $0 avvia"
    ;;
  avvia)
    require_installed
    systemctl --user start "$NAME.service"
    echo -n "Avvio di Home Assistant (la prima volta ci vuole qualche minuto)"
    for _ in $(seq 1 120); do
      if responding; then
        echo
        echo "Home Assistant risponde su $URL"
        exit 0
      fi
      echo -n "."
      sleep 3
    done
    echo
    echo "Dopo 6 minuti HA non risponde ancora: guarda i log con '$0 log'." >&2
    exit 1
    ;;
  ferma)
    require_installed
    systemctl --user stop "$NAME.service"
    echo "Home Assistant fermato."
    ;;
  stato)
    require_installed
    if systemctl --user is-active --quiet "$NAME.service"; then
      if responding; then
        echo "Attivo: Home Assistant risponde su $URL"
      else
        echo "Il servizio è attivo, ma HA non risponde ancora (sta partendo?)."
      fi
    else
      echo "Fermo. Avvialo con: $0 avvia"
    fi
    echo "Dati: $DATA_DIR"
    ;;
  log)
    require_installed
    journalctl --user -u "$NAME.service" -f
    ;;
  mostra)
    unit_text
    ;;
  rimuovi)
    systemctl --user stop "$NAME.service" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl --user daemon-reload
    echo "Servizio $NAME tolto."
    if [ "${2:-}" = "--dati" ]; then
      rm -rf "$DATA_DIR"
      echo "Cancellati anche dati, utenti e token in $DATA_DIR."
    else
      echo "I dati restano in $DATA_DIR (con '--dati' li cancelli)."
    fi
    echo "L'immagine resta in Podman: 'podman rmi $IMAGE' per toglierla."
    ;;
  *)
    sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'
    exit 1
    ;;
esac
