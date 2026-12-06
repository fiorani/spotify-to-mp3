"""SoundCloud: lettura di playlist e brani, free download, importazione e tag.

Da SoundCloud si scarica SOLO tramite il free download offerto dall'artista:
un gate tipo Hypeddit/Droploud oppure il pulsante Download di SoundCloud.
I gate possono essere sbloccati in due modi:

  - Automaticamente via sc-gate-dl (https://github.com/D3SOX/sc-gate-dl),
    se il server è in esecuzione. free_download_link() fornisce l'URL del
    gate a sc_gate_dl_client.download_track(), che ne gestisce lo sblocco.

  - Manualmente: l'utente apre il link del gate nel browser, scarica il
    file e lo importa con import_file(), che lo converte e lo tagga.

Unica eccezione senza gate: se l'artista mette nella descrizione un link a
un file diretto su Dropbox o Google Drive, il sito lo scarica da solo
(fetch_direct), poi lo importa come gli altri.

Le playlist si leggono dall'API v2 di SoundCloud a blocchi di 50 brani
(una richiesta per brano, come fa yt-dlp, sarebbe lentissima sulle playlist
lunghe); il client e la chiave di accesso sono quelli di yt-dlp, che sa già
rinnovarla.
"""
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import yt_dlp

# Siti di free download con gate visti davvero nei link «Free Download» dei
# brani house su SoundCloud (purchase_url), dal più frequente.
GATE_HOSTS = (
    "hypeddit.com",
    "droploud.com",
    "pumpyoursound.com",
    "hitsdistrict.com",
    "gaterush.me",
    "fangate.eu",
    "sicktaste.com",
    "wump.io",
)
_FREE_WORD_RE = re.compile(r"\bfree\b", re.I)
_DOWNLOAD_WORD_RE = re.compile(r"\bdownload\b|\bdl\b", re.I)
# «Download» verso un negozio è un acquisto, non un free download
STORE_HOSTS = (
    "beatport.com", "bandcamp.com", "apple.com", "itunes.apple.com",
    "amazon.com", "traxsource.com", "junodownload.com", "spotify.com",
    "deezer.com", "tidal.com", "payhip.com", "smarturl.it",
)
_GATE_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:[\w-]+\.)*(?:"
    + "|".join(re.escape(h) for h in GATE_HOSTS)
    + r")/[^\s<>\"'()\[\]]+",
    re.I,
)
# «[FREE DOWNLOAD]», «(Free DL)»… nel titolo: utili su SoundCloud, non nei tag
_FREE_TAG_RE = re.compile(
    r"\s*[\[({][^\])}]*\b(?:free\s*(?:download|dl)|download)\b[^\])}]*[\])}]",
    re.I,
)
# Link diretti a un file, senza gate: Dropbox e Google Drive
DIRECT_HOSTS = ("dropbox.com", "drive.google.com")
# Siti da cui fetch_direct accetta di scaricare (link e redirect): niente altro
_FETCH_HOSTS = (
    "dropbox.com", "dropboxusercontent.com", "drive.google.com",
    "drive.usercontent.google.com", "googleusercontent.com",
)
_DIRECT_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:[\w-]+\.)*(?:dropbox\.com|drive\.google\.com)/[^\s<>\"'()\[\]]+",
    re.I,
)
_DRIVE_ID_RE = re.compile(r"/file/d/([\w-]{10,})|[?&]id=([\w-]{10,})")
MAX_DIRECT_BYTES = 1024 * 1024 * 1024  # un file audio più grande non è un brano
AUDIO_EXTS = {".mp3", ".wav", ".aif", ".aiff", ".flac", ".m4a", ".ogg", ".opus"}
FREE_DOWNLOAD_TAG = "FREE DOWNLOAD"  # TXXX: segna i file arrivati dal free download

class _Silent:
    """Logger muto per yt-dlp: gli errori arrivano comunque come eccezioni."""

    def debug(self, msg):
        pass

    warning = error = debug


_api_lock = threading.Lock()  # l'istanza yt-dlp dell'API non è thread-safe
_api = None  # (YoutubeDL, SoundcloudIE)


class SoundCloudError(Exception):
    """Errore con un messaggio già pronto per la UI."""


def is_soundcloud_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").lower()
    return host == "soundcloud.com" or host.endswith(".soundcloud.com")


def _call(path: str, **query):
    global _api
    with _api_lock:
        if _api is None:
            ydl = yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "logger": _Silent()})
            ie = ydl.get_info_extractor("Soundcloud")
            ie.initialize()
            _api = (ydl, ie)
        ie = _api[1]
        return ie._call_api(
            ie._API_V2_BASE + path, None, query=query, headers=ie._HEADERS
        )


def _http_url(url):
    """L'URL solo se è http(s): i link arrivano da descrizioni di terzi."""
    if not url:
        return None
    url = url.strip()
    if re.match(r"^[a-z][a-z0-9+.-]*:(?!\d)", url, re.I):  # ha già uno schema
        if not url.lower().startswith(("http://", "https://")):
            return None  # javascript:, data:, mailto:…
    else:
        url = "https://" + url  # «hypeddit.com/…» scritto senza https://
    return url if urlparse(url).scheme in ("http", "https") else None


def _host_in(url: str, hosts) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in hosts)


def free_download_link(track: dict):
    """Link al free download del brano, se l'artista ne offre uno."""
    url = _http_url(track.get("purchase_url"))
    title = track.get("purchase_title") or ""
    if url and (
        _host_in(url, GATE_HOSTS)
        or _FREE_WORD_RE.search(title)
        or (_DOWNLOAD_WORD_RE.search(title) and not _host_in(url, STORE_HOSTS))
    ):
        return url
    match = _GATE_IN_TEXT_RE.search(track.get("description") or "")
    return _http_url(match.group(0).rstrip(".,;:!")) if match else None


def _direct_download_url(link: str):
    """Link di condivisione Dropbox/Drive → URL che dà direttamente il file."""
    url = _http_url(link)
    if not url:
        return None
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if host == "dropbox.com" or host.endswith(".dropbox.com"):
        if parts.path.startswith(("/sh/", "/scl/fo/", "/home")):
            return None  # cartelle: più file, non un brano
        query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("dl", "raw")]
        return urlunparse(parts._replace(
            scheme="https", netloc="www.dropbox.com",
            query=urlencode(query + [("dl", "1")]), fragment=""))
    if host == "drive.google.com":
        if "/folders/" in parts.path or "/drive/" in parts.path:
            return None
        found = _DRIVE_ID_RE.search(parts.path + "?" + parts.query)
        if not found:
            return None
        file_id = found.group(1) or found.group(2)
        return ("https://drive.usercontent.google.com/download?id="
                f"{file_id}&export=download&confirm=t")
    return None


def direct_download_link(track: dict):
    """(link originale, URL del file) se l'artista offre un download diretto."""
    text = f"{track.get('purchase_url') or ''} {track.get('description') or ''}"
    for match in _DIRECT_IN_TEXT_RE.finditer(text):
        link = _http_url(match.group(0).rstrip(".,;:!"))
        url = _direct_download_url(link) if link else None
        if url:
            return link, url
    return None


def _cover(track: dict):
    url = track.get("artwork_url") or (track.get("user") or {}).get("avatar_url")
    return url.replace("-large.", "-t500x500.") if url else None


def track_meta(track: dict) -> dict:
    """Dati del brano per elenco, nome file e tag."""
    pub = track.get("publisher_metadata") or {}
    title = _FREE_TAG_RE.sub("", track.get("title") or "").strip()
    # su SoundCloud il titolo è spesso «Artista - Titolo» anche quando a
    # caricarlo è un'etichetta o un canale
    if " - " in title:
        artist, title = (p.strip() for p in title.split(" - ", 1))
    else:
        artist = pub.get("artist") or (track.get("user") or {}).get("username")
    date = (track.get("release_date") or track.get("created_at") or "")[:10]
    gate, gate_kind = free_download_link(track), "gate"
    direct = direct_download_link(track)
    if direct and (not gate or _host_in(gate, DIRECT_HOSTS)):
        gate, gate_kind = direct[0], "direct"  # niente gate: si scarica da solo
    elif not gate and track.get("downloadable") and track.get("has_downloads_left"):
        # pulsante Download sulla pagina SoundCloud (serve il login)
        gate, gate_kind = _http_url(track.get("permalink_url")), "soundcloud"
    return {
        "id": track.get("id"),
        "url": track.get("permalink_url"),
        "title": title or (track.get("title") or "").strip(),
        "artist": artist or "",
        "album": pub.get("album_title") or pub.get("release_title"),
        "date": date or None,
        "genre": (track.get("genre") or "").strip() or None,
        "label": (track.get("label_name") or "").strip() or None,
        "isrc": pub.get("isrc") or None,
        "duration": int((track.get("duration") or 0) / 1000),
        "cover": _cover(track),
        "gate": gate,
        "gate_kind": gate_kind if gate else None,
        "direct": direct[1] if direct else None,
        "problem": None,
    }


def _missing_meta(track_id) -> dict:
    return {
        "id": track_id, "url": None, "title": f"Brano {track_id}", "artist": "",
        "album": None, "date": None, "genre": None, "label": None, "isrc": None,
        "duration": 0, "cover": None, "gate": None, "gate_kind": None,
        "direct": None, "problem": "non disponibile (rimosso o privato)",
    }


def _resolve_short(url: str) -> str:
    """on.soundcloud.com/xyz → link completo (segue i redirect)."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            full = resp.geturl()
    except OSError as exc:  # anche HTTPError (404 per i codici scaduti)
        raise SoundCloudError(
            "Link breve SoundCloud non valido o scaduto: apri il brano e "
            "copia il link completo (soundcloud.com/…)."
        ) from exc
    if (urlparse(full).hostname or "").lower() == "on.soundcloud.com":
        raise SoundCloudError(
            "Non riesco ad aprire questo link breve: apri il brano e copia "
            "il link completo (soundcloud.com/…)."
        )
    return full


def load(url: str):
    """(nome, copertina, [meta brano]) di una playlist o di un brano."""
    url = url.strip()
    if (urlparse(url).hostname or "").lower() == "on.soundcloud.com":
        url = _resolve_short(url)
    url = url.split("?")[0].split("#")[0]
    if re.search(r"/(likes|reposts|tracks|albums|sets)/?$", url):
        raise SoundCloudError(
            "Link SoundCloud non supportato: usa il link di una playlist "
            "(…/sets/nome) o di un singolo brano."
        )
    try:
        data = _call("resolve", url=url)
    except yt_dlp.utils.ExtractorError as exc:
        raise SoundCloudError(
            "SoundCloud non trova questo link. Se la playlist è privata usa il "
            "link di condivisione (Condividi → Copia link, finisce con /s-…); "
            "altrimenti controlla che non sia stata rinominata o rimossa."
        ) from exc

    kind = data.get("kind")
    if kind == "track":
        meta = track_meta(data)
        return "Brani SoundCloud", meta["cover"], [meta]  # una cartella per tutti
    if kind != "playlist":
        raise SoundCloudError(
            "Link SoundCloud non supportato: usa il link di una playlist "
            "(…/sets/nome) o di un singolo brano."
        )

    stubs = data.get("tracks") or []
    full = {t["id"]: t for t in stubs if t.get("permalink_url") and t.get("media")}
    need = [t["id"] for t in stubs if t["id"] not in full]
    token = re.search(r"/(s-[A-Za-z0-9]+)$", url)
    for start in range(0, len(need), 50):
        query = {"ids": ",".join(str(i) for i in need[start : start + 50])}
        if token:
            query.update(playlistId=data["id"], playlistSecretToken=token.group(1))
        # l'API risponde in ordine sparso e salta i brani rimossi
        try:
            batch = _call("tracks", **query)
        except yt_dlp.utils.ExtractorError as exc:
            raise SoundCloudError(
                "SoundCloud non risponde mentre leggo la playlist: riprova tra poco."
            ) from exc
        for track in batch:
            full[track["id"]] = track
    songs = [
        track_meta(full[t["id"]]) if t["id"] in full else _missing_meta(t["id"])
        for t in stubs
    ]
    cover = _cover(data) or next((s["cover"] for s in songs if s["cover"]), None)
    return data.get("title") or "Playlist SoundCloud", cover, songs


def file_stem(meta: dict) -> str:
    return f"{meta['artist']} - {meta['title']}" if meta["artist"] else meta["title"]


def write_tags(path: Path, meta: dict, free_download=None):
    """Tag ID3 v2.3 (come spotdl); solo i campi presenti, mai None."""
    from mutagen.id3 import (
        APIC, COMM, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPUB, TSRC, TXXX, WOAS,
        ID3NoHeaderError,
    )

    try:
        tags = ID3(path)
        tags.clear()
    except ID3NoHeaderError:
        tags = ID3()
    tags.add(TIT2(encoding=3, text=meta["title"]))
    if meta["artist"]:
        tags.add(TPE1(encoding=3, text=meta["artist"]))
    for frame, key in ((TALB, "album"), (TDRC, "date"), (TCON, "genre"),
                       (TPUB, "label"), (TSRC, "isrc")):
        if meta.get(key):
            tags.add(frame(encoding=3, text=meta[key]))
    if meta.get("url"):
        tags.add(WOAS(url=meta["url"]))
    if free_download:
        tags.add(TXXX(encoding=3, desc=FREE_DOWNLOAD_TAG, text=free_download))
        tags.add(COMM(encoding=3, lang="eng", desc="", text=free_download))
    if meta.get("cover"):
        try:
            req = urllib.request.Request(meta["cover"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                image = resp.read()
            mime = "image/png" if meta["cover"].lower().endswith(".png") else "image/jpeg"
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=image))
        except OSError:
            pass  # niente copertina, il resto dei tag va bene lo stesso
    tags.save(path, v2_version=3)


def is_free_download_file(path: Path) -> bool:
    """Il file è arrivato dal free download (e non è una vecchia versione stream)?"""
    from mutagen.id3 import ID3, ID3NoHeaderError

    try:
        return bool(ID3(path).getall(f"TXXX:{FREE_DOWNLOAD_TAG}"))
    except (ID3NoHeaderError, OSError):
        return False


def _is_valid_mp3(path: Path) -> bool:
    from mutagen.mp3 import MP3, HeaderNotFoundError

    try:
        return MP3(path).info.length > 0
    except (HeaderNotFoundError, OSError, ValueError):
        return False


def _extract_single_audio(archive: Path, into: Path) -> Path:
    with zipfile.ZipFile(archive) as zf:
        names = [
            n for n in zf.namelist()
            if Path(n).suffix.lower() in AUDIO_EXTS and not n.startswith("__MACOSX/")
        ]
        if len(names) != 1:
            raise SoundCloudError(
                "Lo ZIP deve contenere un solo file audio "
                f"(ne contiene {len(names)}): estrai tu quello giusto."
            )
        target = into / ("estratto" + Path(names[0]).suffix.lower())
        with zf.open(names[0]) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
        return target


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Segue i redirect solo verso i siti di download consentiti."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _fetchable(newurl):
            raise SoundCloudError("Il link rimanda a un sito non consentito.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetchable(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme == "https" and _host_in(url, _FETCH_HOSTS)


def _sniff_ext(head: bytes):
    """Estensione del file dal contenuto (il nome sul server può mancare)."""
    if head.startswith(b"PK\x03\x04"):
        return ".zip"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return ".mp3"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ".wav"
    if head[:4] == b"FORM" and head[8:11] == b"AIF":
        return ".aif"
    if head.startswith(b"fLaC"):
        return ".flac"
    if head[4:8] == b"ftyp":
        return ".m4a"
    if head.startswith(b"OggS"):
        return ".ogg"
    return None


def fetch_direct(url: str, into: Path, stop=None) -> Path:
    """Scarica un file da un link diretto Dropbox/Drive dentro la cartella into."""
    if not _fetchable(url):
        raise SoundCloudError("Link diretto non consentito.")
    opener = urllib.request.build_opener(_SafeRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        resp = opener.open(req, timeout=30)
    except urllib.error.HTTPError as exc:
        raise SoundCloudError(
            f"Il link diretto non funziona (HTTP {exc.code}): è privato, scaduto o rimosso."
        ) from exc
    except OSError as exc:
        raise SoundCloudError("Non riesco a scaricare il link diretto.") from exc
    with resp:
        if resp.headers.get_content_type() in ("text/html", "application/xhtml+xml"):
            raise SoundCloudError(
                "Il link porta a una pagina web e non a un file (privato o con "
                "una pagina di conferma): usa il link normale e importa il file a mano."
            )
        if int(resp.headers.get("Content-Length") or 0) > MAX_DIRECT_BYTES:
            raise SoundCloudError("Il file è troppo grande per essere un brano.")
        target = into / "download.bin"
        size = 0
        with open(target, "wb") as out:
            while chunk := resp.read(1024 * 256):
                if stop is not None and stop.is_set():
                    raise SoundCloudError("Interrotto.")
                size += len(chunk)
                if size > MAX_DIRECT_BYTES:
                    raise SoundCloudError("Il file è troppo grande per essere un brano.")
                out.write(chunk)
    with open(target, "rb") as f:
        ext = _sniff_ext(f.read(16))
    if ext is None:
        raise SoundCloudError("Il link diretto non contiene un file audio o uno ZIP.")
    final = target.with_suffix(ext)
    target.rename(final)
    return final


def _audio_length(path: Path):
    from mutagen import File

    try:
        audio = File(path)
        return float(audio.info.length) if audio is not None else None
    except Exception:
        return None


def import_file(upload: Path, meta: dict, dest: Path, ffmpeg: str,
                check_duration: bool = False) -> Path:
    """File ottenuto da un free download → MP3 320 kbps con i tag del brano.

    Con check_duration rifiuta i file di durata molto diversa dal brano: serve
    per i link diretti, dove nessuno ha verificato che il file sia quello giusto.
    """
    tmp = Path(tempfile.mkdtemp(prefix=".scimp-", dir=dest.parent))
    try:
        src = upload
        if src.suffix.lower() == ".zip":
            src = _extract_single_audio(src, tmp)
        if src.suffix.lower() not in AUDIO_EXTS:
            raise SoundCloudError(
                "Formato non supportato: usa MP3, WAV, AIFF, FLAC o uno ZIP."
            )
        if check_duration and meta.get("duration"):
            length = _audio_length(src)
            want = meta["duration"]
            if length is not None and abs(length - want) > max(20, want * 0.2):
                raise SoundCloudError(
                    f"Il file dura {int(length)} s ma il brano ne dura {want}: "
                    "non sembra quello giusto."
                )
        out = tmp / "audio.mp3"
        if src.suffix.lower() == ".mp3" and _is_valid_mp3(src):
            # già MP3 (spesso 320 dai gate): ricodificarlo perderebbe qualità
            shutil.copyfile(src, out)
            write_tags(out, meta, meta.get("gate"))
            shutil.move(str(out), dest)
            return dest
        proc = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(src), "-vn",
             "-map_metadata", "-1", "-codec:a", "libmp3lame", "-b:a", "320k",
             str(out)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0 or not out.exists():
            raise SoundCloudError("Il file non sembra un audio valido.")
        write_tags(out, meta, meta.get("gate"))
        shutil.move(str(out), dest)
        return dest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
