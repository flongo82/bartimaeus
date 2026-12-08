# Bartimaeus

Assistente vocale agentico per Home Assistant: lo chiami per nome, gli parli in italiano e lui capisce cosa fare in base ai dispositivi di casa, chiedendo conferma quando c'è un dubbio.

## Stato

**Fase 1, cervello testuale: in corso.** Ci sono già:

- **Catalogo delle capacità.** Bartimaeus si collega a Home Assistant, legge piani, stanze, dispositivi, entità e servizi, e resta aggiornato quando aggiungi o modifichi qualcosa.
- **Agente** (Claude). Capisce la richiesta e propone un piano di azioni.
- **Corsia veloce.** I comandi semplici ("spegni la luce della cucina", "tapparella del soggiorno al 30%") li riconosce Home Assistant in pochi millisecondi, senza LLM. Il piano che ne esce passa dalla stessa policy e dalle stesse conferme di quelli dell'agente.
- **Policy di sicurezza** con ruoli. Decide se eseguire, chiedere conferma o chiedere anche un secondo fattore. Sulle azioni delicate non va a intuito: se l'agente ha dovuto fare ipotesi, le rifiuta. Si configura in [`src/bartimaeus/data/policy.toml`](src/bartimaeus/data/policy.toml).
- **Conferme vocali.** Il "sì" e il "no" sono interpretati con regole fisse, senza LLM.
- **Esecuzione con verifica.** Le azioni confermate partono verso Home Assistant, e Bartimaeus controlla che ogni dispositivo reagisca. Al primo errore si ferma e dice cosa ha fatto e cosa no.
- **Annulla.** "Annulla" rimette com'era ciò che l'ultimo comando ha cambiato: è un piano come gli altri, che passa dalla policy e chiede sempre conferma.
- **Verifica della casa.** `bartimaeus verifica` segnala cosa sistemare in HA perché Bartimaeus capisca bene e la policy riconosca i dispositivi delicati.
- **Registro.** Ogni frase finisce in un file JSONL locale: chi, cosa, piano, decisione della policy, esito e stato dei dispositivi prima e dopo.
- **Chat da terminale.** In modalità prova mostra cosa farebbe Bartimaeus senza eseguire nulla; con `--esegui` agisce davvero.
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
.venv/bin/bartimaeus verifica                                    # cosa sistemare in HA: nomi, stanze, tipi
.venv/bin/bartimaeus chat --esegui --dettagli                    # esegue davvero su HA (chiede conferma all'avvio)
.venv/bin/bartimaeus registro -n 20                              # le ultime 20 frasi del registro
```

Con `--casa-di-prova` si usa una casa di esempio inclusa nel progetto ([`casa_di_prova.json`](src/bartimaeus/data/casa_di_prova.json)) al posto di Home Assistant. Ha due piani, tapparelle, luci, termostato, serratura e basculante del garage. Le azioni confermate ne cambiano lo stato simulato, così le frasi successive vedono la casa aggiornata; a Home Assistant non arriva nulla.

Nella chat, `--dettagli` mostra il piano, la decisione della policy con le sue ragioni, i tempi, i token usati e il costo. Si esce con `/esci`, mentre `/nuova` ricomincia la conversazione. Una richiesta di conferma scade dopo 2 minuti (`--attesa-conferma SECONDI` per cambiarlo); a voce saranno 30 secondi.

### Esecuzione, verifica e annulla

Collegata a Home Assistant, la chat non esegue niente finché non si aggiunge `--esegui`. Con `--esegui` chiede all'avvio una conferma che nomina l'HA a cui è collegata, così non si agisce sulla casa sbagliata. Il secondo fattore vero (una notifica sul telefono di un adulto) non c'è ancora, quindi con `--esegui` le azioni rosse vengono rifiutate. Sull'HA di prova `--secondo-fattore-terminale` lo simula con una domanda nel terminale; sulla casa vera non ha senso, perché a rispondere sarebbe la stessa persona che ha appena detto sì.

Dopo ogni azione Bartimaeus segue gli eventi di HA e controlla che lo stato cambi come previsto, per al massimo 3 secondi. Non aspetta la fine della corsa: una tapparella che ha cominciato a chiudersi conta come riuscita. Per serrature, porte e cancelli lo dice ("Basculante garage non ha ancora finito: controlla che arrivi in fondo"). Se un dispositivo non risponde o HA rifiuta un comando, lo dice ("Tapparella cucina non ha risposto"). Se HA non risponde affatto, dice che non sa se il comando è arrivato. Al primo errore si ferma, così non resta eseguita in silenzio solo una parte del piano.

"Annulla", "torna indietro" o "rimetti com'era" rimettono com'era ciò che l'ultimo comando ha cambiato, entro 10 minuti. Sono frasi fisse, riconosciute senza LLM. Bartimaeus costruisce dallo stato di prima un piano come quelli dell'agente: lo valida, lo giudica con la policy e chiede sempre conferma. Per esempio "Per annullare l'ultimo comando: porto Tapparella cucina all'80%. Confermi?". Annullare una porta chiusa a chiave vuol dire sbloccarla, quindi serve il secondo fattore. Si ripristinano acceso/spento e luminosità, posizioni, modalità e temperature, serrature, valvole e volume. Ciò che non si può rimettere com'era viene detto: un colore, un brano in pausa, uno script già eseguito.

### Verifica della casa

Bartimaeus legge tutto da Home Assistant, quindi capisce la casa tanto bene quanto HA la descrive. `bartimaeus verifica` legge il catalogo senza cambiare niente e segnala cosa conviene sistemare, con il rimedio:

- **Sicurezza.** Dispositivi il cui nome fa pensare a qualcosa di più delicato di come li vede la policy. Per esempio un cancello comandato da un relè registrato come interruttore, che per la policy è verde, o la presa di una stufa. Poi tapparelle senza tipo: se una è un garage o un cancello, la policy non lo sa. Per questi casi propone la riga da aggiungere alla policy.
- **Comprensione.** Dispositivi senza stanza; nomi difficili da dire, cioè generici ("Luce 7"), con la marca ("Shelly 1PM"), con un codice o in inglese; lo stesso nome per più dispositivi della stessa stanza o per più stanze.
- **Corsia veloce.** Entità che Assist non riconosce per nome, perché tra gli alias manca il nome.

Sono euristiche: segnalano ciò che probabilmente va sistemato. Le eccezioni già scritte nella policy contano come decisioni prese, e non vengono più segnalate. Esce con codice 1 se c'è qualcosa da sistemare per la sicurezza. Con `--casa-di-prova` lavora sulla casa di esempio.

### Corsia veloce

Collegata a Home Assistant, la chat prova prima il riconoscitore di frasi di HA, quello di Assist, che risponde in 5–30 ms. Lo usa solo per capire la frase, mai per eseguirla. Se HA riconosce un comando semplice, Bartimaeus ne fa un piano senza chiamare l'agente; altrimenti la frase va all'agente, che ci mette 2–3 secondi. La corsia gestisce accendi/spegni, apri/chiudi, luminosità, posizione delle tapparelle, temperatura e scene, su luci, prese, ventilatori, tapparelle, termostati e TV.

È prudente di proposito: basta un dubbio e decide l'agente. Vanno all'agente:

- domande, negazioni, condizioni e tempi ("non", "se", "tra 5 minuti", "anzi"...);
- frasi riconosciute solo in parte;
- frasi senza stanza ("accendi la luce"), finché non si saprà da quale stanza si parla (Fase 2);
- dispositivi delicati, cioè serrature, allarmi, valvole, garage, cancelli e porte;
- un nome condiviso da più dispositivi;
- frasi personalizzate e automazioni di HA.

Poi, alla frase dopo, l'agente viene informato di cosa è stato fatto senza di lui. Sull'insieme di prove la corsia prende circa un quarto delle frasi e non ne sbaglia nessuna. HA riconosce un dispositivo per nome solo se è esposto ad Assist e se tra i suoi alias c'è anche il nome. `--senza-corsia-veloce` manda tutto all'agente, per confrontare.

### Registro

Ogni frase aggiunge una riga a `~/.local/state/bartimaeus/registro.jsonl`, un file leggibile solo da te. La riga contiene ora, sessione, ruolo, stanza, frase, risposta, piano, decisione della policy con le ragioni, secondo fattore ed esito, con lo stato di ogni dispositivo prima e dopo. Per l'agente registra anche tempi, token e costo; per la corsia veloce, se è stata usata, l'intento riconosciuto e, se no, il motivo. `bartimaeus registro` mostra le ultime righe. Per spostarlo: `BARTIMAEUS_REGISTRO=percorso`; per disattivarlo: `BARTIMAEUS_REGISTRO=no`.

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

È il posto giusto per provare l'esecuzione vera, con i dispositivi finti che reagiscono come quelli veri: la tapparella si muove per una decina di secondi, la serratura ci mette 2 secondi. Dopo le prove, `prepara.py --solo-stato` rimette lo stato iniziale.

```bash
BARTIMAEUS_ENV=.env.ha-prova BARTIMAEUS_MODEL=claude-haiku-5-5 .venv/bin/bartimaeus chat --esegui --secondo-fattore-terminale --dettagli
```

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
