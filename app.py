#!/usr/bin/env python3
"""Spotify → MP3: server web locale.

Legge l'elenco dei brani di una playlist Spotify (solo metadati), cerca
ogni brano su YouTube tramite spotdl/yt-dlp e lo salva come MP3 320 kbps
con tag ID3 e copertina. Più schede = più playlist scaricate in parallelo,
ognuna con la propria sessione indipendente. Solo per uso personale.
"""
import copy
import os
import queue
import tempfile
import re
import shlex
import shutil
import subprocess
import sys
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_file

import extended
import soundcloud_source
import sc_gate_dl_client

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
PORT = int(os.environ.get("PORT", "8765"))
CHUNK_SIZE = 4  # brani scaricati in parallelo per blocco (per scheda)
THREADS = 4
ALBUM_THREADS = 8  # richieste album in parallelo al caricamento (12 = errori)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024**3  # file importati (WAV lunghi)

# Il client Spotify di spotdl è un singleton di processo: si inizializza una
# volta sola e si condivide fra le schede. Ogni scheda ha invece il proprio
# Downloader (con event loop e impostazioni separate), così i download di
# playlist diverse procedono davvero in parallelo.
_init_lock = threading.Lock()
_spotify_ready = False
_search_lock = threading.Lock()  # serializza le ricerche sul client condiviso


def _blank_state():
    return {
        "phase": "idle",  # idle | loading | ready | downloading | done | error
        "message": "",
        "playlist": None,
        "songs": [],
        "folder": None,
        "total": 0,
        "done": 0,
        "errors": 0,
        "free_total": 0,  # SoundCloud: brani che hanno un free download
        "extended": False,  # Spotify: ultimo download con preferenza extended
        "load_id": 0,  # cambia a ogni caricamento: la pagina rifà l'elenco
    }


def _sanitize(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "", name).strip().rstrip(".")
    return name or "playlist"


def _try(func, *args):
    """func(*args), oppure None se solleva un'eccezione."""
    try:
        return func(*args)
    except Exception:
        return None


def _js_runtime_args() -> str:
    """yt-dlp richiede un runtime JavaScript per le challenge di YouTube:
    senza, molti video risultano falsamente «non disponibili»."""
    for runtime in ("deno", "node", "bun"):
        if shutil.which(runtime):
            return f"--js-runtimes {runtime}"
    return ""


COOKIES_FILE = BASE_DIR / "cookies.txt"
# Profilo Chrome con un login YouTube che funziona per i video vietati ai
# minori (provato il 2026-12-06: col profilo Default YouTube risponde con una
# pagina che yt-dlp non sa leggere, KeyError INNERTUBE_CONTEXT).
YT_COOKIES_DEFAULT = "chrome:Profile 1"
_YT_LOGIN_COOKIES = {"LOGIN_INFO", "SAPISID", "__Secure-3PSID", "SID"}
_cookie_lock = threading.Lock()
_cookie_cfg = None  # calcolata una volta per processo


def _cookie_settings() -> dict:
    """Cookie di YouTube per i video che chiedono il login (vietati ai minori,
    controllo anti-bot «Please sign in»).

    Ordine: un file cookies.txt nella cartella del progetto (formato Netscape),
    altrimenti i cookie del browser in YT_COOKIES_BROWSER, nel formato di
    yt-dlp «browser[:profilo]» (default YT_COOKIES_DEFAULT; "none" per
    disattivare). Il browser si usa solo se i cookie si leggono
    davvero e contengono un login YouTube: se macOS nega l'accesso, yt-dlp
    fallirebbe su TUTTI i download, quindi in quel caso si va avanti senza.
    """
    global _cookie_cfg
    with _cookie_lock:
        if _cookie_cfg is not None:
            return _cookie_cfg
        cfg, msg = {}, ""
        browser = os.environ.get("YT_COOKIES_BROWSER", YT_COOKIES_DEFAULT).strip()
        if COOKIES_FILE.is_file():
            cfg = {"cookie_file": str(COOKIES_FILE)}
            msg = (f"cookie YouTube da {COOKIES_FILE.name} "
                   "(solo per ritentare i brani falliti)")
        elif browser and browser.lower() != "none":
            try:
                from yt_dlp.cookies import extract_cookies_from_browser

                name, _, profile = browser.partition(":")
                jar = extract_cookies_from_browser(
                    name.lower(), profile or None
                )
                logged = any(
                    c.domain.endswith("youtube.com") and c.name in _YT_LOGIN_COOKIES
                    for c in jar
                )
                if logged:
                    cfg = {
                        "browser_args": "--cookies-from-browser "
                        + shlex.quote(browser)
                    }
                    msg = (f"cookie YouTube da {browser} "
                           "(solo per ritentare i brani falliti)")
                else:
                    msg = f"nessun login YouTube in {browser}: niente cookie"
            except Exception as exc:
                msg = f"cookie di {browser} non leggibili ({exc}): niente cookie"
        _cookie_cfg = cfg
        if msg:
            print(f"  ♫  {msg}", flush=True)
        return cfg


def _fill_defaults(song):
    """Valori neutri per i campi che Spotify non ha dato.

    I None fanno crashare la scrittura dei tag ID3; inoltre se manca uno fra
    genres, disc_count, tracks_count, track_number, album_id, album_artist,
    spotdl rilegge il brano da Spotify prima di scaricarlo (reinit_song) e,
    se Spotify rifiuta («Could not get session», dopo molte richieste), il
    brano fallisce senza nemmeno cercarlo su YouTube.
    """
    if song.publisher is None:
        song.publisher = ""
    if song.isrc is None:
        song.isrc = ""
    if song.genres is None:
        song.genres = []
    if song.disc_count is None:
        song.disc_count = song.disc_number or 1
    if song.track_number is None:
        song.track_number = 1
    if song.tracks_count is None:
        song.tracks_count = song.track_number
    if song.album_id is None:
        song.album_id = ""
    if song.album_artist is None:
        song.album_artist = song.artists[0] if song.artists else ""


# pause fra le richieste quando si usa l'account YouTube: senza, centinaia di
# download di fila fanno scattare «Your account has been rate-limited by
# YouTube for up to an hour» (successo il 2026-12-07)
COOKIE_SLEEP_ARGS = "--sleep-requests 1 --sleep-interval 3 --max-sleep-interval 8"


def _downloader_settings(with_cookies: bool = False) -> dict:
    """Impostazioni di spotdl. Di norma SENZA cookie: l'account YouTube si usa
    solo per ritentare i brani falliti (vietati ai minori, «Please sign in»)."""
    from spotdl.utils.ffmpeg import get_ffmpeg_path

    cookies = _cookie_settings() if with_cookies else {}
    yt_args = " ".join(
        a for a in (
            _js_runtime_args(),
            cookies.get("browser_args", ""),
            COOKIE_SLEEP_ARGS if cookies else "",
        ) if a
    )
    return {
        "cookie_file": cookies.get("cookie_file"),
        "output": str(DOWNLOADS_DIR / "{artists} - {title}.{output-ext}"),
        "format": "mp3",
        "bitrate": "320k",
        "threads": 1 if cookies else THREADS,
        "overwrite": "skip",
        "simple_tui": True,
        "print_errors": True,
        "lyrics_providers": [],
        "audio_providers": ["youtube-music", "youtube"],
        "yt_dlp_args": yt_args,
        "ffmpeg": str(get_ffmpeg_path() or "ffmpeg"),
    }


_ffmpeg_lock = threading.Lock()
_ffmpeg = None


def _ensure_ffmpeg(status_cb) -> str:
    """Percorso di FFmpeg (quello di spotdl, scaricato la prima volta)."""
    global _ffmpeg
    with _ffmpeg_lock:
        if _ffmpeg is None:
            from spotdl.utils.ffmpeg import (
                download_ffmpeg,
                get_ffmpeg_path,
                is_ffmpeg_installed,
            )

            if not is_ffmpeg_installed():
                status_cb("Scarico FFmpeg (serve solo la prima volta)…")
                download_ffmpeg()
            _ffmpeg = str(get_ffmpeg_path() or "ffmpeg")
        return _ffmpeg


def _ensure_spotify(status_cb):
    """FFmpeg e client Spotify: inizializzati una sola volta per processo."""
    global _spotify_ready
    with _init_lock:
        if _spotify_ready:
            return
        from spotdl.utils.config import DEFAULT_CONFIG
        from spotdl.utils.spotify import SpotifyClient

        _ensure_ffmpeg(status_cb)
        SpotifyClient.init(
            client_id=DEFAULT_CONFIG["client_id"],
            client_secret=DEFAULT_CONFIG["client_secret"],
            user_auth=False,
            cache_path=None,
            no_cache=False,
            headless=True,
            use_official_api=False,
        )
        _keep_playlist_albums()
        _keep_download_reasons()
        _spotify_ready = True


def _keep_download_reasons():
    """spotdl riduce ogni errore di yt-dlp a «YT-DLP download error»: qui si
    aggiunge la causa vera, che finisce nel terminale e nella pagina."""
    from spotdl.providers.audio.base import AudioProvider, AudioProviderError

    original = AudioProvider.get_download_metadata
    if getattr(original, "keeps_reason", False):
        return

    def with_reason(self, url, download=False):
        try:
            return original(self, url, download=download)
        except AudioProviderError as exc:
            if exc.__cause__ is None:
                raise
            raise AudioProviderError(f"{exc}: {exc.__cause__}") from exc.__cause__

    with_reason.keeps_reason = True
    AudioProvider.get_download_metadata = with_reason


# (testo cercato nell'errore, spiegazione per la pagina): vale la prima trovata
_REASONS = (
    (r"no results found", "nessun risultato su YouTube"),
    (r"rate.?limit|http error 429|too many requests",
     "YouTube ha messo un limite temporaneo: riprova tra un'ora"),
    (r"confirm your age|age.restricted|inappropriate for some users",
     "video vietato ai minori: serve il login YouTube"),
    (r"not a bot|sign in|log in", "YouTube chiede il login"),
    (r"http error 403|signature|\bnsig\b|challenge|requested format is not available",
     "YouTube ha rifiutato il download: prova ad aggiornare yt-dlp"),
    (r"timed? ?out|failed to resolve|connection|urlopen|network|\bssl\b",
     "problema di connessione"),
    (r"unavailable|not available|private video|removed|terminated",
     "video non disponibile"),
    (r"could not get session", "Spotify non risponde: riprova tra poco"),
    (r"ffmpegerror", "conversione in MP3 fallita"),
    (r"metadataerror", "scrittura dei tag fallita"),
)


def _explain(error: str) -> str:
    """Motivo di un download fallito, in parole semplici."""
    for pattern, text in _REASONS:
        if re.search(pattern, error or "", re.I):
            return text
    error = " ".join((error or "").split())
    return f"download fallito: {error[:140]}" if error else "download fallito"


def _keep_playlist_albums():
    """Il client gratuito di spotdl (SpotipyFree) scarta l'album dei brani
    di una playlist, anche se i dati grezzi lo contengono: senza, mancano
    copertina, album e data, e spotdl li richiedeva brano per brano (lento).
    Qui lo si conserva nella stessa risposta."""
    try:
        from SpotipyFree.Formatter import SpotifyFormatter
    except ImportError:
        return
    original = SpotifyFormatter.formatPlaylistTrack
    if getattr(original, "keeps_album", False):
        return

    def format_with_album(track):
        meta = original(track)
        try:
            raw = track["itemV2"]["data"]["albumOfTrack"]
            date = raw["date"]["isoString"]
            cut = {"YEAR": 4, "MONTH": 7}.get(raw["date"].get("precision"), 10)
            meta["track"]["album"] = {
                "id": raw["uri"].removeprefix("spotify:album:"),
                "name": raw["name"],
                "artists": [
                    {"name": a["profile"]["name"]} for a in raw["artists"]["items"]
                ],
                "release_date": date[:cut],
                "images": [
                    {
                        "url": img["url"],
                        "width": img.get("width") or 0,
                        "height": img.get("height") or 0,
                    }
                    for img in raw["coverArt"]["sources"]
                ],
            }
        except (KeyError, TypeError, AttributeError):
            pass  # formato cambiato: ci pensa il ricaricamento in _search
        return meta

    format_with_album.keeps_album = True
    SpotifyFormatter.formatPlaylistTrack = staticmethod(format_with_album)


class Session:
    """Una scheda del sito: playlist, stato e download indipendenti."""

    def __init__(self, sid: str):
        self.id = sid
        self.lock = threading.Lock()
        self.state = _blank_state()
        self.closed = False  # scheda chiusa: abbandona il lavoro in coda
        self.stop = threading.Event()
        self.jobs: queue.Queue = queue.Queue()
        self.source = None  # "spotify" | "soundcloud", deciso dal link caricato
        self.song_objs: list = []  # oggetti Song, indice allineato a state["songs"]
        self.sc_meta: list = []  # dati SoundCloud, indice allineato a state["songs"]
        self.folder = None
        self.downloader = None  # creato dal thread engine alla prima richiesta
        self.cookie_downloader = None  # col login YouTube, solo per i ritentativi
        self.extended = False  # Spotify: preferire la versione «Extended Mix»
        self.manual: set = set()  # brani col video scelto a mano dall'utente
        self.keep: dict = {}  # già scaricati, in cerca dell'altra versione
        self.reasons: dict = {}  # indice -> motivo dell'ultimo fallimento
        self.loads = 0
        threading.Thread(target=self._engine, daemon=True).start()

    def _set(self, **kwargs):
        with self.lock:
            self.state.update(kwargs)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def close(self):
        self.closed = True
        self.stop.set()
        self.jobs.put(("quit", None))

    # -- tutto ciò che segue gira solo nel thread engine della scheda --

    def _engine(self):
        while True:
            kind, arg = self.jobs.get()
            if kind == "quit" or self.closed:
                break
            try:
                if kind == "load":
                    self._do_load(*arg)
                elif kind == "download":
                    self._do_download(*arg)
                elif kind == "choose":
                    self._do_choose(arg)
                elif kind == "direct":
                    self._do_direct(arg)
                elif kind == "gate-dl":
                    self._do_gate_dl(arg)
            except Exception as exc:  # errore imprevisto: mostralo nella UI
                with self.lock:
                    self._unstick(range(len(self.state["songs"])))
                self._set(phase="error", message=f"{type(exc).__name__}: {exc}")

    def _sc_file(self, i):
        """Percorso dell'MP3 di un brano SoundCloud."""
        name = _sanitize(soundcloud_source.file_stem(self.sc_meta[i]))
        return self.folder / f"{name}.mp3"

    def _get_downloader(self):
        if self.downloader is None:
            _ensure_spotify(lambda msg: self._set(message=msg))
            from spotdl.download.downloader import Downloader

            self.downloader = Downloader(settings=_downloader_settings())
        return self.downloader

    def _search(self, url: str):
        """Elenco dei brani dal client Spotify condiviso.

        Usa get_simple_songs e non parse_query: quest'ultimo ricarica ogni
        brano con 3 richieste in più (traccia, artista, album) solo per
        generi, etichetta e copyright, e rende il caricamento lentissimo
        sulle playlist lunghe (oltre a restituire i brani in ordine sparso).
        """
        from spotdl.utils.search import get_simple_songs

        s = self.downloader.settings
        self._set(message="In coda: aspetto la ricerca di un'altra scheda…")
        with _search_lock:
            if self.closed:
                return []
            self._set(message="Recupero l'elenco dei brani da Spotify…")
            songs = get_simple_songs(
                [url],
                use_ytm_data=s["ytm_data"],
                playlist_numbering=s["playlist_numbering"],
                album_type=s["album_type"],
                playlist_retain_track_cover=s["playlist_retain_track_cover"],
            )
        # brani ancora senza dati essenziali per i tag: ricaricamento completo
        # da Spotify, solo per loro (come faceva parse_query per tutti)
        incomplete = [
            i
            for i, song in enumerate(songs)
            if not (song.date and song.album_name and song.cover_url)
        ]
        if incomplete and not self.closed:
            from spotdl.utils.search import reinit_song

            self._set(message=f"Completo i dati di {len(incomplete)} brani…")
            with _search_lock, ThreadPoolExecutor(max_workers=THREADS) as pool:
                fixed = pool.map(
                    lambda i: _try(reinit_song, songs[i]),
                    incomplete,
                )
                for i, song in zip(incomplete, fixed):
                    if song is not None:
                        songs[i] = song
        # etichetta, totale tracce e dischi stanno solo nei dati dell'album:
        # una richiesta per album (non tre per brano come parse_query)
        album_ids = list(
            dict.fromkeys(
                song.album_id
                for song in songs
                if song.album_id
                and (song.publisher is None or song.tracks_count is None)
            )
        )
        if album_ids and not self.closed:
            from spotdl.utils.spotify import SpotifyClient

            client = SpotifyClient()
            self._set(message=f"Recupero i dati di {len(album_ids)} album…")
            albums = {}
            with _search_lock:
                # secondo giro più piano per gli album rifiutati: oltre ~8
                # richieste in parallelo il client gratuito inizia a fallire
                for workers in (ALBUM_THREADS, 2):
                    todo = [a for a in album_ids if not albums.get(a)]
                    if not todo or self.closed:
                        break
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        albums.update(
                            zip(todo, pool.map(lambda a: _try(client.album, a), todo))
                        )
            for song in songs:
                album = albums.get(song.album_id)
                if not album:
                    continue
                if song.publisher is None:
                    song.publisher = album.get("label") or ""
                if song.tracks_count is None:
                    song.tracks_count = album.get("total_tracks")
                try:
                    song.disc_count = int(album["tracks"]["items"][-1]["disc_number"])
                except (KeyError, IndexError, TypeError, ValueError):
                    pass
        for song in songs:
            _fill_defaults(song)
        return songs

    def _template(self, ext=False) -> str:
        """Nome dei file per spotdl; l'extended ha « (Extended Mix)» in fondo."""
        suffix = extended.EXT_SUFFIX if ext else ""
        return str(self.folder / ("{artists} - {title}" + suffix + ".{output-ext}"))

    def _expected_file(self, song, ext=False):
        """Percorso in cui spotdl salva (o ha già salvato) il brano."""
        try:
            from spotdl.utils.formatter import create_file_name

            return Path(create_file_name(song, self._template(ext), "mp3"))
        except Exception:
            return None

    def _do_load(self, url: str, prefer_extended=False):
        self.loads += 1
        self.manual, self.keep, self.reasons = set(), {}, {}
        with self.lock:
            self.state.update(_blank_state())
            self.state["load_id"] = self.loads
            self.state["phase"] = "loading"
            self.state["message"] = "Recupero l'elenco dei brani da Spotify…"

        if soundcloud_source.is_soundcloud_url(url):
            return self._do_load_sc(url)
        self.source = "spotify"
        self._get_downloader()
        songs = self._search(url)
        if self.closed:
            return
        if not songs:
            raise RuntimeError("Nessun brano trovato a questo link.")

        playlist_name = _sanitize(songs[0].list_name or "Playlist")
        folder = DOWNLOADS_DIR / playlist_name
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder

        entries = []
        for i, song in enumerate(songs):
            # fra i file già presenti vince la versione scelta nella pagina
            file, version = None, None
            for ext in (prefer_extended, not prefer_extended):
                expected = self._expected_file(song, ext)
                if expected is not None and expected.exists():
                    file, version = expected, "extended" if ext else "normal"
                    break
            note = "già presente" if file else ""
            entries.append(
                {
                    "i": i,
                    "name": song.name,
                    "artists": ", ".join(song.artists),
                    "duration": int(song.duration or 0),
                    "cover": song.cover_url,
                    "status": "done" if file else "pending",
                    "note": note + (", extended" if version == "extended" else ""),
                    "file": str(file) if file else None,
                    "candidates": None,
                    # versione del file: "normal", "extended" o None (assente,
                    # oppure video scelto a mano: non si propone di cambiarla)
                    "version": version,
                    # inutile (ri)cercare l'extended di questo brano
                    "no_ext": extended.is_extended(song.name),
                }
            )

        self.song_objs = songs
        with self.lock:
            self.state["playlist"] = {
                "name": playlist_name,
                "url": url,
                "cover": songs[0].cover_url,
                "source": "spotify",
            }
            self.state["songs"] = entries
            self.state["total"] = len(entries)
            self.state["done"] = sum(e["status"] == "done" for e in entries)
            self.state["folder"] = str(folder)
            self.state["phase"] = "ready"
            self.state["message"] = ""

    def _do_load_sc(self, url: str):
        self.source = "soundcloud"
        self._set(message="Recupero l'elenco dei brani da SoundCloud…")
        try:
            name, cover, metas = soundcloud_source.load(url)
        except soundcloud_source.SoundCloudError as exc:
            self._set(phase="error", message=str(exc))
            return
        if self.closed:
            return
        if not metas:
            self._set(phase="error", message="La playlist è vuota.")
            return

        playlist_name = _sanitize(name)
        self.folder = DOWNLOADS_DIR / playlist_name
        self.folder.mkdir(parents=True, exist_ok=True)
        self.sc_meta = metas
        self.song_objs = []

        # da SoundCloud si scarica solo col free download: i brani senza
        # restano esclusi, e un MP3 già presente conta solo se viene da lì
        entries = []
        for i, m in enumerate(metas):
            expected = self._sc_file(i)
            exists = expected.exists()
            imported = exists and soundcloud_source.is_free_download_file(expected)
            if not m["gate"]:
                status = "skip"
                note = m["problem"] or "nessun free download"
            elif imported:
                status, note = "done", "free download"
            else:
                status = "pending"
                note = "c'è la versione stream: sostituiscila" if exists else ""
            entries.append(
                {
                    "i": i,
                    "name": m["title"],
                    "artists": m["artist"],
                    "duration": m["duration"],
                    "cover": m["cover"],
                    "status": status,
                    "note": note,
                    "file": str(expected) if imported else None,
                    "candidates": None,
                    "gate": m["gate"],
                    "gate_kind": m["gate_kind"],
                    "direct": bool(m["direct"]),
                }
            )
        with self.lock:
            self.state["playlist"] = {
                "name": playlist_name,
                "url": url,
                "cover": cover,
                "source": "soundcloud",
            }
            self.state["songs"] = entries
            self.state["total"] = len(entries)
            self.state["done"] = sum(e["status"] == "done" for e in entries)
            self.state["free_total"] = sum(1 for e in entries if e["gate"])
            self.state["folder"] = str(self.folder)
            self.state["phase"] = "ready"
            self.state["message"] = ""

    def _do_direct(self, only):
        """SoundCloud: scarica i brani con un link diretto (Dropbox/Drive)."""
        self.stop.clear()
        with self.lock:
            todo = [
                e["i"] for e in self.state["songs"]
                if e["direct"] and e["status"] in ("pending", "error")
                and (only is None or e["i"] == only)
            ]
            if not todo:
                self.state["phase"] = "ready"
                return
            self.state["phase"] = "downloading"
            self.state["message"] = ""
            for i in todo:
                self.state["songs"][i].update(status="queued", note="")
        ffmpeg = _ensure_ffmpeg(lambda msg: self._set(message=msg))
        failed = 0
        for i in todo:
            if self.stop.is_set() or self.closed:
                break
            with self.lock:
                self.state["songs"][i].update(status="downloading", note="scarico il link diretto…")
            tmp = Path(tempfile.mkdtemp(prefix=".direct-", dir=DOWNLOADS_DIR))
            try:
                raw = soundcloud_source.fetch_direct(
                    self.sc_meta[i]["direct"], tmp, self.stop
                )
                dest = soundcloud_source.import_file(
                    raw, self.sc_meta[i], self._sc_file(i), ffmpeg, check_duration=True
                )
                result = dict(status="done", file=str(dest), note="link diretto")
            except soundcloud_source.SoundCloudError as exc:
                result = dict(status="error", file=None, note=str(exc))
            except Exception as exc:
                result = dict(status="error", file=None,
                              note=f"{type(exc).__name__}: {exc}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            failed += result["status"] == "error"
            with self.lock:
                self.state["songs"][i].update(result)
                self._recount()
        with self.lock:
            for e in self.state["songs"]:
                if e["status"] in ("queued", "downloading"):
                    e["status"] = "pending"
            self.state["phase"] = "ready"
            self._recount()
            self.state["message"] = (
                f"{failed} link diretti non funzionano: usa il free download "
                "e importa il file a mano." if failed else ""
            )

    def _do_gate_dl(self, only):
        """SoundCloud: scarica i brani con gate (Hypeddit, Droploud…) via sc-gate-dl.

        I file vengono salvati così come arrivano (MP3, ZIP, TXT…) senza
        conversione né tag aggiuntivi.
        """
        self.stop.clear()
        with self.lock:
            todo = [
                e["i"] for e in self.state["songs"]
                if e.get("gate_kind") == "gate"
                and e["status"] in ("pending", "error")
                and (only is None or e["i"] == only)
            ]
            if not todo:
                self.state["phase"] = "ready"
                return
            self.state["phase"] = "downloading"
            self.state["message"] = ""
            for i in todo:
                self.state["songs"][i].update(status="queued", note="")
        failed = 0
        for i in todo:
            if self.stop.is_set() or self.closed:
                break
            meta = self.sc_meta[i]
            with self.lock:
                self.state["songs"][i].update(
                    status="downloading", note="scarico il gate…"
                )
            tmp = Path(tempfile.mkdtemp(prefix=".gate-", dir=DOWNLOADS_DIR))
            try:
                raw = sc_gate_dl_client.download_track(
                    meta["url"], meta.get("gate"),
                    tmp / "downloaded",
                    stop=self.stop,
                )
                stem = _sanitize(soundcloud_source.file_stem(meta))
                ext = raw.suffix.lower() or ".bin"
                dest = self.folder / f"{stem}{ext}"
                shutil.move(str(raw), dest)
                result = dict(status="done", file=str(dest),
                              note=ext.lstrip("."))
            except sc_gate_dl_client.ScGateDlError as exc:
                result = dict(status="pending", file=None,
                              note=f"auto fallito: {exc}")
            except Exception as exc:
                result = dict(status="pending", file=None,
                              note=f"auto fallito: {type(exc).__name__}: {exc}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            failed += result["status"] == "pending"
            with self.lock:
                self.state["songs"][i].update(result)
                self._recount()
        with self.lock:
            for e in self.state["songs"]:
                if e["status"] in ("queued", "downloading"):
                    e["status"] = "pending"
            self.state["phase"] = "ready"
            self._recount()
            self.state["message"] = (
                f"{failed} gate non riusciti automaticamente: "
                "usa il link 🔓 e poi importa il file a mano."
                if failed else ""
            )

    def _recount(self):
        """Contatori dello stato (da chiamare con self.lock preso)."""
        songs = self.state["songs"]
        self.state["done"] = sum(e["status"] == "done" for e in songs)
        self.state["errors"] = sum(e["status"] == "error" for e in songs)

    def _unstick(self, indices):
        """Brani rimasti a metà: di nuovo in attesa, o alla versione che c'era
        già (da chiamare con self.lock preso)."""
        for i in indices:
            e = self.state["songs"][i]
            if e["status"] in ("queued", "downloading"):
                e.update(self.keep.get(i) or {"status": "pending", "note": ""})
        self._recount()

    def _summary(self) -> str:
        """Cosa resta da fare dopo un download (con self.lock preso)."""
        choices = sum(e["status"] == "choice" for e in self.state["songs"])
        errors = self.state["errors"]
        parts = []
        if choices:
            parts.append(
                ("1 brano non scaricato: scegli tu la versione giusta"
                 if choices == 1 else
                 f"{choices} brani non scaricati: scegli tu le versioni giuste")
                + " dall'elenco qui sotto."
            )
        if errors:
            parts.append(
                ("1 brano in errore" if errors == 1 else f"{errors} brani in errore")
                + ": il motivo è scritto sulla riga. "
                "Premi «Riprova gli errori» per un nuovo tentativo."
            )
        return " ".join(parts)

    def _get_cookie_downloader(self):
        """Downloader col login YouTube (cookies.txt / browser), o None."""
        if not _cookie_settings():
            return None
        if self.cookie_downloader is None:
            from spotdl.download.downloader import Downloader

            self.cookie_downloader = Downloader(
                settings=_downloader_settings(with_cookies=True)
            )
        return self.cookie_downloader

    def _run_spotdl(self, dl, idxs, ext=False):
        """Un giro di spotdl: {indice: percorso o None}, motivi in self.reasons."""
        dl.settings["output"] = self._template(ext)
        dl.errors.clear()  # spotdl li accumula per sempre
        crash = ""
        try:
            results = dl.download_multiple_songs([self.song_objs[i] for i in idxs])
        except Exception as exc:
            results = [(None, None)] * len(idxs)
            crash = f"{type(exc).__name__}: {exc}"
        out = {}
        for i, (_, path) in zip(idxs, results):
            song = self.song_objs[i]
            if path is None:
                expected = self._expected_file(song, ext)
                if expected is not None and expected.exists():
                    path = expected
            out[i] = Path(path) if path else None
            if path is None:
                error = next(
                    (e for e in dl.errors if e.startswith(f"{song.url} - ")), crash
                )
                self.reasons[i] = _explain(error)
        return out

    def _dl_songs(self, idxs, ext=False):
        """Scarica con spotdl i brani indicati: {indice: percorso o None}.

        Prima senza account YouTube; i falliti si ritentano uno alla volta
        col login (cookie), che serve solo ai video vietati ai minori o
        bloccati dall'anti-bot. I doppioni (stesso file) si scaricano una volta.
        """
        if not idxs:
            return {}
        first = {}  # file -> primo brano che lo scrive
        same = {}
        for i in idxs:
            key = str(self._expected_file(self.song_objs[i], ext) or i)
            same[i] = first.setdefault(key, i)
        unique = list(first.values())
        out = self._run_spotdl(self.downloader, unique, ext)
        failed = [i for i in unique if out[i] is None]
        cookie_dl = self._get_cookie_downloader() if failed else None
        for i in failed if cookie_dl else []:
            if self.stop.is_set() or self.closed:
                break
            out.update(self._run_spotdl(cookie_dl, [i], ext))
        for i, j in same.items():
            if out[j] is None:
                self.reasons[i] = self.reasons.get(j, "")
        return {i: out[j] for i, j in same.items()}

    def _find_extended(self, i):
        """Versione «Extended Mix» di un brano Spotify.

        ("youtube", url) da scaricare con spotdl, oppure ("soundcloud", file)
        già scaricato da un free download diretto (Dropbox/Drive), oppure None.
        """
        song = self.song_objs[i]
        if i in self.manual:  # scelta manuale: non cercare altro
            return None
        url = extended.search_youtube(self.downloader.audio_providers, song)
        if url:
            return ("youtube", url)
        meta = extended.search_soundcloud(song)
        dest = self._expected_file(song, ext=True)
        if not meta or dest is None or self.stop.is_set():
            return None
        tmp = Path(tempfile.mkdtemp(prefix=".ext-", dir=DOWNLOADS_DIR))
        try:
            raw = soundcloud_source.fetch_direct(meta["direct"], tmp, self.stop)
            tags = {  # tag Spotify, come per i brani scaricati da YouTube
                "title": song.name,
                "artist": ", ".join(song.artists),
                "album": song.album_name,
                "date": song.date,
                "genre": None,
                "label": song.publisher or None,
                "isrc": song.isrc or None,
                "url": meta["url"],
                "cover": song.cover_url,
                "duration": meta["duration"],
                "gate": None,
            }
            soundcloud_source.import_file(
                raw, tags, dest, _ensure_ffmpeg(lambda msg: None),
                check_duration=True,
            )
            return ("soundcloud", dest)
        except Exception:
            return None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _download_indices(self, indices, success_note="", prefer_extended=False):
        """Scarica i brani indicati a blocchi paralleli, aggiornando lo stato.

        Con prefer_extended cerca prima la versione «Extended Mix» di ogni
        brano; se non c'è (o non si scarica) prende la versione normale. I
        brani in self.keep hanno già un file: se l'altra versione non si trova
        restano com'erano.
        """
        for start in range(0, len(indices), CHUNK_SIZE):
            if self.stop.is_set():
                break
            chunk = indices[start : start + CHUNK_SIZE]
            with self.lock:
                for i in chunk:
                    self.state["songs"][i]["status"] = "downloading"
                    if prefer_extended:
                        self.state["songs"][i]["note"] = "cerco l'extended mix…"
            for i in chunk:
                self.reasons.pop(i, None)
                if i not in self.manual:
                    # spotdl ci lascia il link dell'ultimo download, che può
                    # essere quello dell'altra versione
                    self.song_objs[i].download_url = None
            results, notes, searched = {}, {}, set()
            if prefer_extended:
                with ThreadPoolExecutor(max_workers=len(chunk)) as pool:
                    found = list(
                        pool.map(lambda i: _try(self._find_extended, i), chunk)
                    )
                on_youtube = []
                for i, hit in zip(chunk, found):
                    if hit and hit[0] == "youtube":
                        self.song_objs[i].download_url = hit[1]
                        on_youtube.append(i)
                    elif hit:
                        results[i] = hit[1]
                        notes[i] = "extended mix, SoundCloud"
                    elif not self.stop.is_set():
                        searched.add(i)  # cercato fino in fondo: non c'è
                for i, path in self._dl_songs(on_youtube, ext=True).items():
                    if path is not None:
                        results[i] = path
                        notes[i] = "extended mix"
                    else:  # trovato ma non scaricabile: si ripiega sulla normale
                        self.song_objs[i].download_url = None
            is_ext = set(results)
            normal = [
                i for i in chunk
                if i not in results and not (prefer_extended and i in self.keep)
            ]
            results.update(self._dl_songs(normal))
            with self.lock:
                for i in chunk:
                    path = results.get(i)
                    entry = self.state["songs"][i]
                    if i in searched:
                        entry["no_ext"] = True
                    if path is not None:
                        entry.update(
                            status="done", file=str(path), candidates=None,
                            note=notes.get(
                                i, "normale" if prefer_extended else success_note
                            ),
                            version=(
                                None if i in self.manual else
                                "extended" if i in is_ext else "normal"
                            ),
                        )
                    elif i in self.keep:
                        entry.update(self.keep[i])
                        if i in searched:
                            entry["note"] = "normale, extended non trovato"
                    else:
                        entry.update(
                            status="error",
                            file=None,
                            note=self.reasons.get(i) or "download fallito",
                        )
                self._recount()

    def _do_download(self, prefer_extended=False, upgrade=False):
        """Scarica i brani mancanti; con upgrade, invece, cerca l'altra versione
        (extended o normale) di quelli già scaricati. I brani in attesa di una
        scelta manuale non si toccano."""
        self._get_downloader()
        self.extended = bool(prefer_extended)
        want = "extended" if self.extended else "normal"
        with self.lock:
            self.state["extended"] = self.extended
            songs = self.state["songs"]
            if upgrade:
                todo = [
                    e["i"] for e in songs
                    if e["status"] == "done" and e["version"] not in (None, want)
                    and not (self.extended and e["no_ext"])
                ]
            else:
                todo = [
                    e["i"] for e in songs if e["status"] not in ("done", "choice")
                ]
            self.keep = {
                i: {k: songs[i][k] for k in ("status", "note", "file", "version")}
                for i in todo if upgrade
            }
            self.state["phase"] = "downloading"
            self.state["message"] = ""
            for i in todo:
                songs[i].update(status="queued", note="", file=None, candidates=None)
            self._recount()

        self._download_indices(todo, prefer_extended=self.extended)

        # Per i brani ancora in errore: propone i risultati della ricerca
        # su YouTube e lascia scegliere all'utente la versione giusta.
        with self.lock:
            leftovers = [i for i in todo if songs[i]["status"] == "error"]
        if leftovers and not self.stop.is_set():
            self._set(message="Cerco alternative per i brani non scaricati…")
            for i in leftovers:
                if self.stop.is_set():
                    break
                cands = self._get_candidates(self.song_objs[i])
                if cands:
                    with self.lock:
                        songs[i].update(status="choice", candidates=cands)
                        self._recount()

        with self.lock:
            stopped = self.stop.is_set()
            self._unstick(todo)
            self.keep = {}
            self.state["phase"] = "ready" if stopped else "done"
            self.state["message"] = (
                "Download interrotto: puoi riprenderlo quando vuoi."
                if stopped else self._summary()
            )

    def _get_candidates(self, song, limit=8):
        """Risultati della ricerca su YouTube fra cui far scegliere l'utente."""
        from spotdl.utils.formatter import create_song_title

        term = create_song_title(song.name, song.artists)
        seen, cands = set(), []
        for provider in self.downloader.audio_providers:
            try:
                results = provider.get_results(term)
            except Exception:
                continue
            for r in results:
                if not r.url or r.url in seen:
                    continue
                seen.add(r.url)
                cands.append(
                    {
                        "url": r.url,
                        "name": r.name,
                        "author": r.author,
                        "duration": int(r.duration or 0),
                        "source": r.source,
                    }
                )
        # prima i risultati con durata più vicina all'originale
        cands.sort(key=lambda c: abs(c["duration"] - int(song.duration or 0)))
        return cands[:limit]

    def _do_choose(self, arg):
        """Scarica il video scelto dall'utente per un brano non trovato."""
        i, url = arg
        self._get_downloader()
        self.song_objs[i].download_url = url
        self.manual.add(i)
        self._download_indices([i], success_note="scelta manuale")
        with self.lock:
            entry = self.state["songs"][i]
            if entry["status"] != "done":
                # il video scelto non si scarica: se ne può scegliere un altro
                self.manual.discard(i)
                entry["status"] = "choice"
                self._recount()
            if self.state["phase"] == "done":
                self.state["message"] = self._summary()


_sessions: dict = {}  # sid -> Session, in ordine di creazione
_sessions_lock = threading.Lock()


def _new_session() -> Session:
    sid = uuid.uuid4().hex[:8]
    s = Session(sid)
    with _sessions_lock:
        _sessions[sid] = s
    return s


def _get_session(sid):
    with _sessions_lock:
        return _sessions.get(sid)


@app.route("/")
def index():
    return render_template("index.html")


@app.get("/api/tabs")
def api_tabs():
    with _sessions_lock:
        ids = list(_sessions)
    return jsonify(tabs=ids)


@app.post("/api/tabs")
def api_tabs_new():
    return jsonify(id=_new_session().id)


@app.delete("/api/tabs/<sid>")
def api_tabs_close(sid):
    with _sessions_lock:
        s = _sessions.pop(sid, None)
    if s is not None:
        s.close()
    return jsonify(ok=True)


@app.post("/api/<sid>/load")
def api_load(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not (
        "spotify.com" in url
        or url.startswith("spotify:")
        or soundcloud_source.is_soundcloud_url(url)
    ):
        return jsonify(error="Inserisci un link Spotify o SoundCloud valido."), 400
    with s.lock:
        if s.state["phase"] in ("loading", "downloading"):
            return (
                jsonify(error="C'è già un'operazione in corso in questa scheda."),
                409,
            )
        # subito, non quando parte il lavoro: un doppio clic non lo accoda due volte
        s.state.update(phase="loading", message="")
    s.jobs.put(("load", (url, bool(data.get("extended")))))
    return jsonify(ok=True)


@app.post("/api/<sid>/download")
def api_download(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    data = request.get_json(force=True, silent=True) or {}
    with s.lock:
        phase = s.state["phase"]
        if phase == "downloading":
            return jsonify(error="C'è già un download in corso."), 409
        # "error" con l'elenco presente: download andato male, si può riprovare
        if phase not in ("ready", "done", "error") or not s.state["songs"]:
            return jsonify(error="Carica prima una playlist."), 409
        if s.source == "soundcloud":
            return jsonify(
                error="Da SoundCloud si scarica solo col free download: "
                "apri il link del brano, completa il gate e poi importa il file."
            ), 400
        # subito, così un doppio clic non accoda due download e uno Stop
        # premuto prima che il lavoro parta non va perso
        s.stop.clear()
        s.state.update(phase="downloading", message="")
    s.jobs.put(("download", (bool(data.get("extended")), bool(data.get("upgrade")))))
    return jsonify(ok=True)


@app.post("/api/<sid>/direct")
def api_direct(sid):
    """SoundCloud: scarica da solo i brani con un link diretto (Dropbox/Drive)."""
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    data = request.get_json(force=True, silent=True) or {}
    only = data.get("i")
    with s.lock:
        if s.source != "soundcloud" or s.state["phase"] != "ready":
            return jsonify(error="Carica prima una playlist SoundCloud."), 409
        songs = s.state["songs"]
        if only is not None and (
            not isinstance(only, int) or only < 0 or only >= len(songs)
        ):
            return jsonify(error="Brano inesistente."), 404
        if not any(
            e["direct"] and e["status"] in ("pending", "error")
            and (only is None or e["i"] == only)
            for e in songs
        ):
            return jsonify(error="Nessun link diretto da scaricare."), 400
        s.state["phase"] = "downloading"  # evita doppi avvii prima dell'engine
    s.jobs.put(("direct", only))
    return jsonify(ok=True)


@app.post("/api/<sid>/choose")
def api_choose(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    data = request.get_json(force=True, silent=True) or {}
    i, url = data.get("i"), data.get("url")
    with s.lock:
        if s.state["phase"] == "loading":
            return jsonify(error="Sto caricando un'altra playlist."), 409
        if not isinstance(i, int) or i < 0 or i >= len(s.state["songs"]):
            return jsonify(error="Brano inesistente."), 404
        entry = s.state["songs"][i]
        urls = [c["url"] for c in entry.get("candidates") or []]
        if entry["status"] != "choice" or url not in urls:
            return jsonify(error="Scelta non valida."), 400
        entry.update(status="queued", note="")
        if s.state["phase"] != "downloading":
            s.stop.clear()
    s.jobs.put(("choose", (i, url)))
    return jsonify(ok=True)


@app.post("/api/<sid>/import/<int:i>")
def api_import(sid, i: int):
    """File di un free download (dopo il gate) → MP3 con i tag del brano."""
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="Nessun file ricevuto."), 400
    with s.lock:
        if s.source != "soundcloud" or i < 0 or i >= len(s.state["songs"]):
            return jsonify(error="Brano inesistente."), 404
        entry = s.state["songs"][i]
        if not entry.get("gate"):
            return jsonify(error="Questo brano non ha un free download."), 400
        if entry["status"] in ("queued", "downloading"):
            return jsonify(error="Sto già importando questo brano."), 409
        before = {k: entry[k] for k in ("status", "note")}
        entry.update(status="downloading", note="importo il file…")
    tmp = Path(tempfile.mkdtemp(prefix=".upload-", dir=DOWNLOADS_DIR))
    try:
        src = tmp / ("file" + Path(upload.filename).suffix.lower())
        upload.save(src)
        ffmpeg = _ensure_ffmpeg(lambda msg: None)
        dest = soundcloud_source.import_file(src, s.sc_meta[i], s._sc_file(i), ffmpeg)
    except soundcloud_source.SoundCloudError as exc:
        with s.lock:
            entry.update(before)
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        with s.lock:
            entry.update(before)
        return jsonify(error=f"Importazione fallita: {exc}"), 500
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    with s.lock:
        entry.update(
            status="done", file=str(dest), note="free download", candidates=None
        )
        s.state["done"] = sum(e["status"] == "done" for e in s.state["songs"])
        s.state["errors"] = sum(e["status"] == "error" for e in s.state["songs"])
    return jsonify(ok=True)


@app.get("/api/sc-gate-dl")
def api_sc_gate_dl_status():
    """Verifica se il server sc-gate-dl è raggiungibile."""
    return jsonify(
        available=sc_gate_dl_client.is_available(),
        url=sc_gate_dl_client.SC_GATE_DL_URL,
    )


@app.post("/api/<sid>/gate-dl")
def api_gate_dl(sid):
    """SoundCloud: scarica i brani con gate (Hypeddit, Droploud…) via sc-gate-dl."""
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    data = request.get_json(force=True, silent=True) or {}
    only = data.get("i")
    with s.lock:
        if s.source != "soundcloud" or s.state["phase"] != "ready":
            return jsonify(error="Carica prima una playlist SoundCloud."), 409
        songs = s.state["songs"]
        if only is not None and (
            not isinstance(only, int) or only < 0 or only >= len(songs)
        ):
            return jsonify(error="Brano inesistente."), 404
        if not any(
            e.get("gate_kind") == "gate"
            and e["status"] in ("pending", "error")
            and (only is None or e["i"] == only)
            for e in songs
        ):
            return jsonify(error="Nessun gate da scaricare."), 400
        s.state["phase"] = "downloading"
    s.jobs.put(("gate-dl", only))
    return jsonify(ok=True)


@app.post("/api/<sid>/stop")
def api_stop(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    s.stop.set()
    return jsonify(ok=True)


@app.get("/api/<sid>/status")
def api_status(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    return jsonify(s.snapshot())


@app.get("/api/<sid>/file/<int:i>")
def api_file(sid, i: int):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    with s.lock:
        if i < 0 or i >= len(s.state["songs"]):
            return jsonify(error="Brano inesistente."), 404
        file = s.state["songs"][i].get("file")
    if not file or not Path(file).exists():
        return jsonify(error="File non ancora scaricato."), 404
    return send_file(file, as_attachment=True, download_name=Path(file).name)


@app.get("/api/<sid>/zip")
def api_zip(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    with s.lock:
        files = [
            e["file"]
            for e in s.state["songs"]
            if e["status"] == "done" and e["file"]
        ]
        name = s.state["playlist"]["name"] if s.state["playlist"] else "playlist"
    if not files:
        return jsonify(error="Nessun brano scaricato."), 404
    zip_path = DOWNLOADS_DIR / f"{name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for file in dict.fromkeys(files):  # senza duplicati
            p = Path(file)
            if p.exists():
                zf.write(p, p.name)
    return send_file(zip_path, as_attachment=True, download_name=zip_path.name)


@app.post("/api/<sid>/open-folder")
def api_open_folder(sid):
    s = _get_session(sid)
    if s is None:
        return jsonify(error="Scheda inesistente."), 404
    with s.lock:
        folder = s.state["folder"] or str(DOWNLOADS_DIR)
    Path(folder).mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        subprocess.Popen(["open", folder])
    elif sys.platform.startswith("win"):
        subprocess.Popen(["explorer", folder])
    else:
        subprocess.Popen(["xdg-open", folder])
    return jsonify(ok=True)


def _start_gate_dl() -> subprocess.Popen | None:
    """Avvia sc-gate-dl in background se bun è disponibile e non gira già."""
    if sc_gate_dl_client.is_available():
        return None
    bun = shutil.which("bun")
    if not bun:
        print("  ⚠  bun non trovato: sc-gate-dl non avviato automaticamente.")
        return None
    gate_dir = BASE_DIR / "sc-gate-dl"
    if not (gate_dir / "package.json").exists():
        return None
    proc = subprocess.Popen(
        [bun, "run", "."],
        cwd=gate_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Aspetta fino a 8 s che il server risponda.
    import time
    for _ in range(16):
        time.sleep(0.5)
        if sc_gate_dl_client.is_available():
            print("  ✓  sc-gate-dl avviato (gate SoundCloud attivo).")
            return proc
    print("  ⚠  sc-gate-dl avviato ma non ancora raggiungibile.")
    return proc


if __name__ == "__main__":
    DOWNLOADS_DIR.mkdir(exist_ok=True)
    _gate_proc = _start_gate_dl()
    import atexit
    if _gate_proc is not None:
        atexit.register(_gate_proc.terminate)
    print(f"\n  ♫  Spotify → MP3 attivo su http://127.0.0.1:{PORT}\n")
    _cookie_settings()  # subito, così l'esito dei cookie si vede nel terminale
    app.run(host="127.0.0.1", port=PORT, threaded=True)
