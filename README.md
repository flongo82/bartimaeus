# Bartimaeus

Assistente vocale agentico per Home Assistant: lo chiami per nome, gli parli in italiano e lui capisce cosa fare in base ai dispositivi di casa, chiedendo conferma quando c'è un dubbio.

L'architettura completa e la roadmap sono in [docs/ARCHITETTURA.md](docs/ARCHITETTURA.md).

## Stato

**Fase 1, cervello testuale: in corso.** Per ora c'è il **catalogo delle capacità**. Bartimaeus si collega a Home Assistant, legge piani, stanze, dispositivi, entità e servizi, e resta aggiornato quando aggiungi o modifichi qualcosa.

## Installazione (sviluppo)

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env   # poi compila HA_URL e HA_TOKEN
```

## Comandi

```bash
.venv/bin/bartimaeus catalogo                          # il catalogo come lo vedrà l'agente
.venv/bin/bartimaeus cerca tapparelle --area soggiorno # ricerca nel catalogo
.venv/bin/bartimaeus osserva                           # mostra in tempo reale le modifiche in HA
```

## Test

```bash
.venv/bin/pytest
.venv/bin/ruff check .
```

I test non hanno bisogno di un Home Assistant vero: usano un server finto che parla lo stesso protocollo WebSocket, con i dati di una casa di esempio (`tests/fixtures/casa.json`).
