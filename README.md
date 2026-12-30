# Spotify / SoundCloud → MP3

Sito web che gira solo sul tuo computer. Incolla il link di una playlist
Spotify o SoundCloud e scarica tutti i brani come MP3 320 kbps con titolo,
artista e copertina nei tag. **Solo per uso personale.**

- **Spotify** — legge i metadati della playlist, cerca l'audio su YouTube
  Music / YouTube via [spotdl](https://github.com/spotDL/spotify-downloader) +
  yt-dlp, salva in MP3 320 kbps con i tag Spotify.
- **SoundCloud** — scarica solo tramite il free download offerto dall'artista
  (Hypeddit, Droploud, Gaterush, pulsante Download SC…). I gate possono essere
  aperti a mano oppure sbloccati in automatico con
  [sc-gate-dl](https://github.com/D3SOX/sc-gate-dl).

---

## Requisiti

| Cosa | Versione |
|------|----------|
| Python | 3.11 o superiore |
| Node / Bun / Deno | almeno uno (serve a yt-dlp per YouTube) |
| FFmpeg | scaricato da spotdl al primo avvio se manca |

Le librerie Python si installano da sole in un venv al primo `./run.sh`.

---

## Avvio

```bash
./run.sh
```

Il browser si apre da solo su <http://127.0.0.1:8765>.  
Per fermare il server: `Ctrl+C` nel terminale.

La porta si può cambiare con la variabile d'ambiente `PORT`:

```bash
PORT=9000 ./run.sh
```

---

## Spotify

1. Incolla il link della playlist Spotify e premi **Carica playlist**.
2. Premi **Scarica tutto in MP3** (scarica 4 brani alla volta).
3. I file finiscono in `downloads/<nome playlist>/`.
4. Se qualche brano non viene trovato automaticamente, la riga mostra dei
   candidati: scegli quello giusto dall'elenco.
5. Se qualche brano fallisce, il motivo è scritto sulla riga e **Riprova gli
   errori** ritenta solo quelli.

### Versione normale o extended mix

Il menu accanto al pulsante sceglie quale versione cercare. Con **Extended mix**
il sito cerca prima la versione estesa (YouTube, o SoundCloud con download
diretto) e, se non la trova, scarica la normale. I file extended hanno
« (Extended Mix)» nel nome.

Se hai già scaricato la playlist nell'altra versione compare un pulsante in più,
che cerca quella scelta nel menu anche per i brani già presenti. I file che hai
già non vengono cancellati.

I tag includono: titolo, artista, album, data, genere, copertina, ISRC e
numero di traccia (da Spotify). L'audio viene da YouTube Music o YouTube,
non da Spotify.

---

## SoundCloud

Da SoundCloud si scarica **solo con il free download** offerto dall'artista.
I brani senza free download restano esclusi (il sito non aggira i gate e
non agisce sui tuoi account social).

### Tipi di free download riconosciuti

| Icona | Tipo | Come funziona |
|-------|------|---------------|
| 🔓 free DL | Gate (Hypeddit, Droploud, Gaterush…) | vedi sezioni sotto |
| ⬇ link diretto | Dropbox / Google Drive nella descrizione | scaricato automaticamente |
| ⬇ download SC | Pulsante Download nativo di SoundCloud | richiede login SoundCloud |

I tag vengono da SoundCloud: titolo, artista (estratto dal formato «Artista -
Titolo» se presente), album, data, genere, etichetta, ISRC, copertina, URL
del brano e URL del free download.

### Caricare una playlist

Incolla uno di questi formati:

```
https://soundcloud.com/utente/sets/nome-playlist
https://soundcloud.com/utente/sets/nome-playlist/s-XXXXXXXX   ← playlist privata
https://soundcloud.com/utente/nome-brano                       ← brano singolo
```

Le playlist private funzionano solo con il link di condivisione che contiene
il secret token (`/s-…`).  
I brani singoli vengono salvati in `downloads/Brani SoundCloud/`.

---

## SoundCloud – gate manuali

1. Premi **Apri il prossimo free download**: apre il gate nel browser uno
   alla volta.
2. Completa il gate nel browser (follow, like, inserisci l'email…).
3. Il browser scarica il file (MP3, WAV, AIFF, FLAC, ZIP con un audio…).
4. Premi **importa** sulla riga del brano e scegli il file scaricato.
   - MP3 → solo tag, nessuna ricodifica.
   - WAV, AIFF, FLAC → convertito in MP3 320 kbps con FFmpeg.
   - ZIP con un solo audio → estratto e convertito.

---

## SoundCloud – gate automatici (sc-gate-dl)

[sc-gate-dl](https://github.com/D3SOX/sc-gate-dl) è un server separato scritto
in Bun/TypeScript che sblocca i gate in automatico. Quando è in esecuzione
compaiono due pulsanti extra:

- **Scarica i gate (N)** — avvia il download automatico di tutti i brani con gate.
- **auto** (per singola riga) — avvia il download automatico di quel brano.

Se sc-gate-dl fallisce (gate con step sociali complessi, timeout…) il brano
torna a «pending» con il messaggio dell'errore: il flusso manuale rimane sempre
disponibile come fallback.

### Installazione e configurazione di sc-gate-dl

```bash
# Installa Bun (se non ce l'hai)
curl -fsSL https://bun.sh/install | bash

# Clona nella cartella del progetto (o altrove, non importa)
git clone https://github.com/D3SOX/sc-gate-dl
cd sc-gate-dl

# Installa le dipendenze
bun install

# Accedi a SoundCloud (serve una volta sola)
bun start --login

# Avvia il server (porta 3000)
bun run serve
```

**File `.env`** (dentro la cartella di sc-gate-dl):

```dotenv
GATE_NAME=Il Tuo Nome
GATE_EMAIL=tua@email.com
```

Molti gate Hypeddit e Droploud richiedono un'email: senza questi campi
falliscono con «This gate requires an email».

### Droploud e Firefox

Droploud richiede un repost su SoundCloud come step del gate. sc-gate-dl
usa **Firefox** per farlo (più affidabile con DataDome). Se Firefox non è
installato, cade su CloakBrowser che viene bloccato più facilmente.

```bash
brew install --cask firefox
```

Dopo l'installazione, riavvia `bun run serve`: sc-gate-dl trova Firefox da solo.

### Link diretti (Dropbox / Google Drive)

Se l'artista mette nella descrizione o nel campo «Free download» un link
diretto a un file su Dropbox o Google Drive, il sito lo scarica da solo senza
aprire nessun gate:

- il pulsante **Scarica i link diretti** li processa tutti in batch;
- il pulsante **scarica** sulla singola riga scarica quel brano.

Vengono scaricati solo da Dropbox e Google Drive (anche dopo redirect).
Se la durata del file differisce più del 20% da quella del brano (pack
multi-traccia, file sbagliato…) il download viene rifiutato: usa **importa**
in quel caso.

---

## Schede multiple

Il pulsante **＋ scheda** apre una nuova scheda: ogni scheda ha la sua sessione
indipendente e scarica una playlist diversa in parallelo.

> Usa playlist diverse per scheda: la stessa playlist in due schede scrive
> sugli stessi file.

---

## Struttura dei file

```
downloads/
  Nome Playlist Spotify/
    Artista - Titolo.mp3
    …
  Nome Playlist SoundCloud/
    Artista - Titolo.mp3        ← importato via gate
    Artista - Titolo.zip        ← scaricato via sc-gate-dl (pack)
    …
  Brani SoundCloud/             ← brani singoli
```

I brani già presenti vengono saltati al riavvio: puoi interrompere e riprendere
senza perdere nulla.

---

## Variabili d'ambiente

| Variabile | Default | Descrizione |
|-----------|---------|-------------|
| `PORT` | `8765` | Porta del server Flask |
| `SC_GATE_DL_URL` | `http://127.0.0.1:3000` | URL del server sc-gate-dl |

---

## Risoluzione problemi

### Tutti i download Spotify falliscono con «YT-DLP download error»

yt-dlp è probabilmente troppo vecchio per YouTube (HTTP 403). Aggiornalo:

```bash
.venv/bin/pip install -U "yt-dlp[default]"
```

Poi riavvia il server.

### «require Deno» / «no JavaScript runtime»

Installa Node.js (o Bun o Deno): serve a yt-dlp per risolvere le challenge
anti-bot di YouTube. Il messaggio «require Deno» di spotdl è fuorviante:
Node basta.

### sc-gate-dl: «Waiting for selector `#downloadProcess` failed»

Il gate richiede uno step sociale (follow Spotify, Instagram…) che sc-gate-dl
non riesce a completare. Usa il flusso manuale: apri il link 🔓, completa il
gate nel browser, poi **importa**.

### sc-gate-dl Droploud: «API GraphQL/PUT repost failed — HTTP 403 DataDome»

DataDome blocca il repost automatico su SoundCloud. Installa Firefox (vedi
sopra): sc-gate-dl lo usa per aprire la pagina SC e fare il repost con un
browser reale, che DataDome accetta.

### FFmpeg non trovato

Al primo avvio il sito scarica FFmpeg da solo (in `~/.spotdl/`). Se dovesse
fallire, installa FFmpeg manualmente con `brew install ffmpeg`.
