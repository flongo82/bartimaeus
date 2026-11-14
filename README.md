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
