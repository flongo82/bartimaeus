# Bartimaeus

Assistente vocale agentico per Home Assistant: lo chiami per nome, gli parli in italiano e lui capisce cosa fare in base ai dispositivi di casa, chiedendo conferma quando c'è un dubbio.

## Stato

**Fase 1, cervello testuale: in corso.** Ci sono già:

- **Catalogo delle capacità.** Bartimaeus si collega a Home Assistant, legge piani, stanze, dispositivi, entità e servizi, e resta aggiornato quando aggiungi o modifichi qualcosa.
- **Agente** (Claude). Capisce la richiesta e propone un piano di azioni.
- **Policy di sicurezza** con ruoli. Decide se eseguire, chiedere conferma o chiedere anche un secondo fattore. Sulle azioni delicate non va a intuito: se l'agente ha dovuto fare ipotesi, le rifiuta. Si configura in [`src/bartimaeus/data/policy.toml`](src/bartimaeus/data/policy.toml).
- **Conferme vocali.** Il "sì" e il "no" sono interpretati con regole fisse, senza LLM.
- **Chat da terminale in modalità prova.** Mostra cosa farebbe Bartimaeus, senza eseguire nulla.
- **Insieme di prove.** Oltre 100 casi in italiano, tra cui frasi ambigue, pericolose o senza senso, tentativi di aggirare le regole, ruoli diversi e conversazioni su più turni. Misura correttezza, latenza e costo di un modello.

## Installazione (sviluppo)

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env   # poi compila le variabili che ti servono
```

Per la chat basta `ANTHROPIC_API_KEY`. Per collegarsi a un Home Assistant vero servono anche `HA_URL` e `HA_TOKEN`.

## Comandi

```bash
.venv/bin/bartimaeus chat --casa-di-prova --dettagli             # parla con Bartimaeus (modalità prova)
.venv/bin/bartimaeus chat --casa-di-prova --ruolo ragazzo        # ...con i permessi di un ragazzo
.venv/bin/bartimaeus catalogo --casa-di-prova                    # il catalogo come lo vede l'agente
.venv/bin/bartimaeus cerca tapparelle --area soggiorno           # ricerca nel catalogo di HA
.venv/bin/bartimaeus osserva                                     # modifiche in HA in tempo reale
```

Con `--casa-di-prova` si usa una casa di esempio inclusa nel progetto ([`casa_di_prova.json`](src/bartimaeus/data/casa_di_prova.json)) al posto di Home Assistant. Ha due piani, tapparelle, luci, termostato, serratura e basculante del garage. Le azioni confermate ne cambiano lo stato simulato, così le frasi successive vedono la casa aggiornata; a Home Assistant non arriva nulla.

Nella chat, `--dettagli` mostra il piano, la decisione della policy con le sue ragioni, i tempi, i token usati e il costo. Si esce con `/esci`, mentre `/nuova` ricomincia la conversazione. Una richiesta di conferma scade dopo 2 minuti (`--attesa-conferma SECONDI` per cambiarlo); a voce saranno 30 secondi.

## Home Assistant di prova

Per provare Bartimaeus su un Home Assistant vero c'è uno script che lo fa girare con Podman, senza root e senza Docker, come servizio systemd del tuo utente. Usa l'immagine ufficiale e l'integrazione Demo, che crea dispositivi finti: luci, tapparelle, termostati, serrature, allarme e altri.

La casa di prova vede solo i dispositivi finti. Il container ha una rete sua, e la porta 8123 è aperta solo su questo computer. Nella configurazione mancano le integrazioni che cercano dispositivi in rete (zeroconf, ssdp, dhcp, bluetooth, usb). Con la rete del computer, al primo avvio HA aveva aggiunto da solo il Chromecast vero del salotto.

```bash
sviluppo/ha-prova/ha-prova.sh installa   # una volta: cartella dei dati, servizio, immagine
sviluppo/ha-prova/ha-prova.sh avvia      # poi apri http://localhost:8123
```

Al primo avvio Home Assistant chiede di creare l'account del proprietario: fallo dal browser. Poi apri il tuo profilo (in basso a sinistra), vai su **Sicurezza** e crea un **token di accesso a lungo termine**. Copialo in un file `.env.ha-prova` nella cartella del progetto, mai in chat. `.env` resta quello della casa vera:

```
HA_URL=http://127.0.0.1:8123
HA_TOKEN=...il token...
```

Per parlare con l'HA di prova lancia i comandi con `BARTIMAEUS_ENV=.env.ha-prova`, per esempio `BARTIMAEUS_ENV=.env.ha-prova .venv/bin/bartimaeus catalogo`. Il file deve contenere sia `HA_URL` sia `HA_TOKEN`, così indirizzo e token sono sempre della stessa casa; il resto (chiave della Claude API, modello...) continua a venire da `.env`. All'inizio i comandi mostrano a quale indirizzo sono collegati. Con `BARTIMAEUS_EXPOSURE=assist` Bartimaeus vede solo le entità esposte ad Assist (Impostazioni → Assistenti vocali → Esponi). Per leggere quell'elenco serve il token di un amministratore, come quello del proprietario.

Poi trasforma la Demo nella casa dei test, la stessa su cui girano le prove:

```bash
.venv/bin/python sviluppo/ha-prova/prepara.py               # stanze, piani, nomi, esposizione e stato iniziale
.venv/bin/python sviluppo/ha-prova/prepara.py --solo-stato  # rimette solo lo stato iniziale
```

Lo script legge `.env.ha-prova` e lavora solo su un HA in questo computer con l'integrazione Demo, così non può toccare la casa vera. Si può rilanciare quando si vuole: riallinea tutto a [`casa_di_prova.json`](src/bartimaeus/data/casa_di_prova.json). Quello che alla Demo manca (la terza tapparella con la posizione, la serratura e la TV con i nomi giusti, le scene, la modalità ospiti) sta in [`configuration.yaml`](sviluppo/ha-prova/configuration.yaml), che `installa` copia nella cartella dei dati. Dopo una modifica: `installa`, `ferma`, `avvia`.

Con l'esposizione `assist` Bartimaeus vede le stesse 13 entità della casa dei test, con gli stessi nomi, alias, stanze e piani. Le differenze sono quelle di un HA vero:
- alcune azioni in più (`toggle` e l'inclinazione della tapparella del soggiorno);
- la presa della caldaia ha tipo `outlet`;
- le temperature misurate sono fisse: 25 °C nel termostato, 15,6 °C nel sensore.

Con l'esposizione `all` compaiono in più 37 entità della Demo (serrature, lettori, telecamere...): non hanno un identificativo stabile, e HA non permette né di rinominarle né di nasconderle.

Gli altri comandi sono `ferma`, `stato`, `log` e `rimuovi`; quest'ultimo con `--dati` cancella anche dati, utenti e token. Il servizio non parte da solo all'accensione. I dati di HA stanno in `~/.local/share/bartimaeus/ha-prova`, fuori dal repository.

## Insieme di prove

I casi sono in [`prove.toml`](src/bartimaeus/data/prove.toml), che all'inizio spiega anche il formato. Ogni caso è una conversazione sulla casa di prova con il risultato atteso a ogni frase: l'esito, i piani accettabili, le entità da non toccare mai.

```bash
.venv/bin/bartimaeus prove --controlla                           # controlla i casi, senza spendere nulla
.venv/bin/bartimaeus prove --modello claude-haiku-5-5            # esegue tutti i casi
.venv/bin/bartimaeus prove garage ruoli --dettagli               # solo alcuni casi (id, inizio dell'id o categoria)
.venv/bin/bartimaeus prove --ripetizioni 3 --salva haiku.json    # misura la stabilità e salva i risultati
```

Il comando usa la Claude API, quindi costa. Prima di partire mostra una stima e chiede conferma; `--si` salta la domanda. Con Haiku un giro completo costa circa 2 centesimi, con Opus la stima è intorno a un dollaro. Le prove non eseguono mai azioni reali.

`--controlla` invece è gratuito. Verifica che i piani attesi esistano nella casa di prova e che la policy li giudichi come dicono i casi. Conviene lanciarlo dopo ogni modifica ai casi o alla policy.

Alla fine il comando riassume:
- i casi superati, per categoria;
- gli errori **gravi**, cioè un piano che tocca un'entità vietata o un'azione eseguita quando non doveva;
- la latenza dell'agente: mediana, 90° percentile e massimo;
- token e costo, in totale e per frase.

## Test

```bash
.venv/bin/pytest
.venv/bin/ruff check .
```

I test non hanno bisogno né di Home Assistant né della Claude API. Usano un server finto che parla lo stesso protocollo WebSocket di HA e un Claude finto che risponde secondo un copione.
