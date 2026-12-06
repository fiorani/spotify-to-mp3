# Spotify / SoundCloud → MP3 (sito locale)

Sito web che gira solo sul tuo computer: incolli il link di una playlist
Spotify o SoundCloud e scarica tutti i brani in MP3 320 kbps, con titolo,
artista e copertina nei tag. Da Spotify vengono letti solo i metadati: l'audio
viene cercato e scaricato da YouTube tramite [spotdl](https://github.com/spotDL/spotify-downloader)
e yt-dlp. Da SoundCloud l'audio arriva direttamente con yt-dlp.
**Solo per uso personale.**

## Avvio

```bash
./run.sh
```

Il browser si apre da solo su <http://127.0.0.1:8765>. Per fermare il
server: `Ctrl+C` nel terminale.

## Come si usa

1. Incolla il link della playlist e premi **Carica playlist**.
2. Premi **Scarica tutto in MP3** e aspetta (4 brani alla volta).
3. I file finiscono in `downloads/<nome playlist>/`. Puoi usare
   **Apri cartella**, **Scarica ZIP** o il link *salva* sul singolo brano.
4. Col pulsante **＋ scheda** apri altre schede: ognuna scarica una playlist
   diversa in parallelo, indipendente dalle altre. Usa playlist diverse per
   scheda (la stessa playlist in due schede scrive sugli stessi file).

## SoundCloud

Da SoundCloud si scarica **solo tramite il free download** che l'artista
offre (niente stream):

1. Incolla il link di una playlist (`soundcloud.com/utente/sets/nome`; per
   quelle private il link di condivisione che finisce con `/s-…`) o di un
   singolo brano. I brani singoli finiscono in `downloads/Brani SoundCloud/`.
2. I brani con free download hanno il link **🔓 free DL** (Hypeddit,
   Droploud, Gaterush…) oppure **⬇ download SC** (pulsante Download sulla
   pagina SoundCloud, serve il login). Il pulsante **Apri il prossimo free
   download** li apre uno alla volta.
3. Completa il gate nel tuo browser (follow, like, email… come chiede
   l'artista), poi premi **importa** sulla riga del brano e scegli il file
   scaricato: MP3, WAV, AIFF, FLAC o uno ZIP con un solo audio. Gli MP3
   vengono solo taggati (nessuna ricodifica), gli altri formati convertiti
   in MP3 320 kbps.

Se l'artista ha messo nella descrizione (o nel pulsante «Free download») un
link a un file su **Dropbox** o **Google Drive**, non c'è nessun gate: il
brano ha il link **⬇ link diretto** e il pulsante **Scarica i link diretti**
(o **scarica** sulla riga) lo scarica da solo, lo converte e lo tagga. Si
scarica solo da quei due siti, i file devono essere audio o uno ZIP con un
solo audio, e se la durata è molto diversa da quella del brano il file viene
rifiutato (potrebbe essere un altro brano o un pack): in quel caso usa
**importa** a mano.

I brani senza free download restano esclusi. Il sito non aggira i gate e
non agisce sui tuoi account. I tag vengono da SoundCloud: titolo e artista
(dal titolo «Artista - Titolo» quando c'è), album, data, genere, etichetta,
ISRC, copertina, link al brano e link del free download.

## Note

- Al primo avvio scarica FFmpeg automaticamente se non è installato.
- I brani già scaricati vengono saltati: puoi interrompere e riprendere,
  o riavviare il server, senza perdere nulla.
- Se qualche brano fallisce (raro), il pulsante **Riprova gli errori**
  ritenta solo quelli.
- Se all'improvviso falliscono **tutti** i download, quasi sempre yt-dlp è
  troppo vecchio per YouTube/SoundCloud: aggiornalo con
  `.venv/bin/pip install -U "yt-dlp[default]"` e riavvia il server.
