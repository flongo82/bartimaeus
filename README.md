# Bartimaeus

Assistente vocale agentico per Home Assistant: lo chiami per nome, gli parli in italiano e lui capisce cosa fare in base ai dispositivi di casa, chiedendo conferma quando c'è un dubbio.

## Stato

**Fase 1, cervello testuale: in corso.** Ci sono già:

- **Catalogo delle capacità.** Bartimaeus si collega a Home Assistant, legge piani, stanze, dispositivi, entità e servizi, e resta aggiornato quando aggiungi o modifichi qualcosa.
- **Agente** (Claude). Capisce la richiesta e propone un piano di azioni.
- **Policy di sicurezza** con ruoli. Decide se eseguire, chiedere conferma o chiedere anche un secondo fattore. Si configura in [`src/bartimaeus/data/policy.toml`](src/bartimaeus/data/policy.toml).
- **Conferme vocali.** Il "sì" e il "no" sono interpretati con regole fisse, senza LLM.
- **Chat da terminale in modalità prova.** Mostra cosa farebbe Bartimaeus, senza eseguire nulla.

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

Con `--casa-di-prova` si usa una casa di esempio inclusa nel progetto ([`casa_di_prova.json`](src/bartimaeus/data/casa_di_prova.json)) al posto di Home Assistant. Ha due piani, tapparelle, luci, termostato, serratura e basculante del garage.

Nella chat, `--dettagli` mostra il piano, la decisione della policy con le sue ragioni, i tempi e i token usati. Si esce con `/esci`, mentre `/nuova` ricomincia la conversazione. Una richiesta di conferma scade dopo 2 minuti (`--attesa-conferma SECONDI` per cambiarlo); a voce saranno 30 secondi.

## Test

```bash
.venv/bin/pytest
.venv/bin/ruff check .
```

I test non hanno bisogno né di Home Assistant né della Claude API. Usano un server finto che parla lo stesso protocollo WebSocket di HA e un Claude finto che risponde secondo un copione.
