"""Ricerca della versione «Extended Mix» di un brano Spotify.

Dato un brano (titolo, artisti, durata) cerca su YouTube Music / YouTube la
sua versione extended e, in alternativa, su SoundCloud una versione extended
col free download diretto (Dropbox/Drive: niente gate, che non si
automatizzano). Il riconoscimento è volutamente severo: meglio la versione
normale che il remix di un altro o un brano diverso.
"""
import re
import unicodedata

import soundcloud_source

EXT_SUFFIX = " (Extended Mix)"  # aggiunto al nome del file, non ai tag

# parole che indicano un'altra versione (remix di terzi, loop fatti dai fan…):
# scartate, a meno che non siano già nel titolo Spotify
_OTHER_VERSION = {
    "remix", "rmx", "rework", "bootleg", "flip", "vip", "mashup", "cover",
    "slowed", "sped", "nightcore", "karaoke", "instrumental", "acapella",
    "live", "8d", "reverb", "loop", "hour", "hours", "1h", "megamix", "medley",
    "remake", "tribute",
}
# parole ammesse nella parte del titolo che dice «extended», oltre ad artisti e
# titolo: «(DNG Extended)» o «(X & Y Future Rave Extended Mix)» sono versioni
# di qualcun altro
_EXT_WORDS = {
    "extended", "mix", "version", "club", "original", "edit", "vocal", "the",
    "ext", "and", "dance", "12", "inch", "feat", "ft", "featuring", "with",
    "remaster", "remastered",
}
# parole che nel titolo Spotify indicano una versione precisa («- Klaas Remix»,
# «(Spanish Version)»): l'extended dev'essere di quella, non dell'originale
_VERSION_WORDS = _OTHER_VERSION | {"edit", "mix", "version", "acoustic"}
# …tranne quelle che non cambiano la versione («- Radio Edit», «(Original Mix)»)
_NEUTRAL_WORDS = _EXT_WORDS | {
    "radio", "single", "album", "main", "short", "video", "explicit", "clean",
    "a", "of", "by",
}
# lettere che la scomposizione Unicode non riduce alla forma semplice
_PLAIN = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "ı": "i", "ß": "ss",
                        "æ": "ae", "œ": "oe"})
MIN_EXTRA = 15  # secondi in più (almeno) rispetto alla versione Spotify
MAX_EXTRA = 360  # secondi in più (al massimo)
MAX_LEN = 900  # un extended mix non dura più di 15 minuti


def norm(text: str) -> str:
    """minuscolo, senza accenti né punteggiatura, spazi singoli.

    Lettere e cifre di ogni alfabeto restano (cirillico, giapponese…).
    """
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = text.translate(_PLAIN).replace("&", " and ")
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _tokens(text: str) -> set:
    return set(norm(text).split())


def main_title(name: str) -> str:
    """Titolo senza «(feat. …)», «- Radio Edit», «[…]»."""
    return re.split(r"\s[-–—]\s|[(\[]", name or "")[0].strip() or (name or "")


def version_words(name: str) -> set:
    """Parole che identificano la versione nel titolo Spotify.

    «X - Klaas Vocal Edit» → {klaas}, «X - Remix» → {remix},
    «X (feat. Y) - Radio Edit» → niente.
    """
    out = set()
    for part in re.split(r"\s[-–—]\s|[()\[\]]", name or "")[1:]:
        words = _tokens(part)
        if words & _VERSION_WORDS:
            out |= {w for w in words - _NEUTRAL_WORDS if not w.isdigit()}
    return out


def is_extended(name: str) -> bool:
    return "extended" in _tokens(name)


def _has_artist(artists, text: str) -> bool:
    hay = f" {norm(text)} "
    return any(norm(a) and f" {norm(a)} " in hay for a in artists)


def match_score(song_name, artists, duration, cand_name, cand_author, cand_dur):
    """Punteggio se il candidato è l'extended di questo brano, altrimenti None."""
    toks = _tokens(cand_name)
    if "extended" not in toks:
        return None
    title = _tokens(main_title(song_name))
    if not title or not title <= toks:
        return None  # il titolo deve esserci tutto
    if not version_words(song_name) <= toks:
        return None  # extended dell'originale, non di questo remix
    if not _has_artist(artists, f"{cand_name} {cand_author}"):
        return None
    if (toks & _OTHER_VERSION) - _tokens(song_name):
        return None
    known = _EXT_WORDS | _tokens(song_name) | set().union(*map(_tokens, artists))
    for part in re.split(r"[()\[\]]|\s[-–—|]\s", cand_name):
        words = _tokens(part)
        if "extended" in words and any(
            w not in known and not w.isdigit() for w in words
        ):
            return None  # extended di qualcun altro
    if not duration or not cand_dur:
        return None  # senza durata non si può dire che sia più lunga
    if not (duration + MIN_EXTRA <= cand_dur <= min(duration + MAX_EXTRA, MAX_LEN)):
        return None
    author = norm(cand_author)
    official = _has_artist(artists, cand_author) or author.endswith(" topic")
    return 4 * official + 2 * ("extended mix" in norm(cand_name))


def query(song) -> str:
    version = " ".join(sorted(version_words(song.name)))
    return " ".join(
        f"{song.artists[0]} - {main_title(song.name)} {version} extended mix".split()
    )


def search_youtube(providers, song):
    """URL della migliore versione extended su YouTube Music / YouTube."""
    if not song.duration or is_extended(song.name):
        return None
    best = None
    for rank, provider in enumerate(providers):
        try:
            results = provider.get_results(query(song))
        except Exception:
            continue
        for r in results:
            score = match_score(
                song.name, song.artists, int(song.duration),
                r.name or "", r.author or "", int(r.duration or 0),
            )
            if score is None or not r.url:
                continue
            key = (score, -rank)  # a parità, YouTube Music prima di YouTube
            if best is None or key > best[0]:
                best = (key, r.url)
    return best[1] if best else None


def search_soundcloud(song):
    """Dati SoundCloud di una versione extended con download diretto, o None."""
    if not song.duration or is_extended(song.name):
        return None
    try:
        data = soundcloud_source._call(
            "search/tracks",
            q=query(song),
            limit=30,
        )
    except Exception:
        return None
    best = None
    for track in data.get("collection") or []:
        if track.get("policy") == "SNIP":
            continue  # anteprima di 30 secondi
        meta = soundcloud_source.track_meta(track)
        if not meta["direct"]:
            continue  # solo free download senza gate
        score = match_score(
            song.name, song.artists, int(song.duration),
            track.get("title") or "",
            (track.get("user") or {}).get("username") or "",
            meta["duration"],
        )
        if score is not None and (best is None or score > best[0]):
            best = (score, meta)
    return best[1] if best else None
