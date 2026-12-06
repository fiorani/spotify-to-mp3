"""Client HTTP per sc-gate-dl (https://github.com/D3SOX/sc-gate-dl).

sc-gate-dl è un server Bun separato che sblocca automaticamente i gate
(Hypeddit, Droploud, GateRush…) di SoundCloud. Questo modulo comunica
con la sua HTTP API: invia un job, monitora il progresso e scarica il
file risultante.

Configurazione: variabile d'ambiente SC_GATE_DL_URL (default
http://127.0.0.1:3000). Se il server non è raggiungibile, is_available()
restituisce False e le funzionalità gate-dl non vengono offerte nella UI.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote

SC_GATE_DL_URL: str = os.environ.get("SC_GATE_DL_URL", "http://127.0.0.1:3000")

_POLL_INTERVAL = 2.0       # secondi tra un poll e l'altro
_DEFAULT_TIMEOUT = 300.0   # secondi massimi per job (5 min)
_CHUNK = 1024 * 256        # 256 KB per chunk nel download del file


class ScGateDlError(Exception):
    """Errore con messaggio già pronto per la UI."""


def is_available(base_url: str = SC_GATE_DL_URL) -> bool:
    """True se sc-gate-dl risponde all'endpoint /api/capabilities."""
    try:
        req = urllib.request.Request(
            f"{base_url}/api/capabilities",
            headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=1):
            return True
    except Exception:
        return False


def _cd_filename(header: str) -> str | None:
    """Estrae il nome del file dall'header Content-Disposition."""
    m = re.search(r"filename\*\s*=\s*UTF-8''([^;\s]+)", header, re.I)
    if m:
        return unquote(m.group(1))
    m = re.search(r'filename\s*=\s*"([^"]+)"', header, re.I)
    if m:
        return m.group(1)
    m = re.search(r"filename\s*=\s*([^;\s]+)", header, re.I)
    return m.group(1) if m else None


def _call(method: str, url: str, body=None):
    """Chiamata JSON all'API di sc-gate-dl; lancia ScGateDlError in caso di errore."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            msg = json.loads(raw).get("error") or raw[:300]
        except Exception:
            msg = raw[:300] or f"HTTP {exc.code}"
        raise ScGateDlError(msg) from exc
    except OSError as exc:
        raise ScGateDlError(f"sc-gate-dl non raggiungibile: {exc}") from exc


def download_track(
    soundcloud_url: str,
    gate_url: str | None,
    dest: Path,
    base_url: str = SC_GATE_DL_URL,
    stop=None,
    timeout: float = _DEFAULT_TIMEOUT,
) -> Path:
    """Scarica un brano via sc-gate-dl e scrive il file MP3 in dest.

    soundcloud_url  permalink del brano su SoundCloud
    gate_url        link al gate rilevato da soundcloud_source (può essere None)
    dest            percorso dove scrivere il file scaricato
    stop            threading.Event: se impostato, interrompe e cancella il job
    timeout         secondi massimi di attesa totale

    Lancia ScGateDlError in caso di errore o interruzione.
    """
    # 1. Crea il job con destination="client" (il file rimane sul server
    #    per essere scaricato via GET /api/job/:id/file).
    # outputFormat "original": nessuna conversione, riceviamo il file così com'è
    # (MP3, FLAC, ZIP…). La conversione a MP3 320 kbps è fatta da import_file.
    job = _call("POST", f"{base_url}/api/job", {
        "soundcloudUrl": soundcloud_url,
        "outputFormat": "original",
        "destination": "client",
    })
    job_id = job.get("jobId") or job.get("id")
    if not job_id:
        raise ScGateDlError("sc-gate-dl non ha restituito un jobId.")

    def _cancel():
        try:
            _call("POST", f"{base_url}/api/job/{job_id}/cancel", {})
        except Exception:
            pass

    # 2. Se sc-gate-dl non ha trovato il gate da solo, forniamo l'URL che
    #    soundcloud_source ha già rilevato dalla pagina del brano.
    if job.get("needsGateUrl"):
        if not gate_url:
            _cancel()
            raise ScGateDlError(
                "sc-gate-dl non ha trovato il gate e nessun URL è disponibile."
            )
        _call("POST", f"{base_url}/api/job/{job_id}/gate", {"gateUrl": gate_url})
        _call("POST", f"{base_url}/api/job/{job_id}/start", {})

    # 3. Poll finché il job non è ready (o error / timeout / stop).
    # Lo stage si trova in response["progress"]["stage"], non al top level.
    deadline = time.monotonic() + timeout
    while True:
        if stop is not None and stop.is_set():
            _cancel()
            raise ScGateDlError("Interrotto.")
        if time.monotonic() > deadline:
            _cancel()
            raise ScGateDlError("Timeout: sc-gate-dl ci ha messo troppo.")
        status = _call("GET", f"{base_url}/api/job/{job_id}")
        stage = (status.get("progress") or {}).get("stage") or ""
        if stage == "ready":
            break
        if stage == "error":
            # Se il file originale è ancora disponibile (es. ZIP la cui
            # estrazione audio è fallita), /file lo serve tramite
            # downloadFilename anche in error state → proviamo a scaricarlo.
            if status.get("downloadFilename"):
                break
            raise ScGateDlError(
                status.get("error") or "sc-gate-dl ha restituito un errore."
            )
        time.sleep(_POLL_INTERVAL)

    # 4. Scarica il file in streaming per non caricare tutto in RAM.
    #    Usa l'header Content-Disposition per determinare l'estensione reale
    #    (MP3, FLAC, ZIP…) indipendentemente dall'outputFormat richiesto.
    req = urllib.request.Request(
        f"{base_url}/api/job/{job_id}/file",
        headers={"Accept": "*/*"},
    )
    tmp_dest = dest.parent / "downloaded.bin"
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            cd = resp.headers.get("Content-Disposition") or ""
            orig_name = _cd_filename(cd)
            ext = Path(orig_name).suffix.lower() if orig_name else ".mp3"
            with open(tmp_dest, "wb") as out:
                while chunk := resp.read(_CHUNK):
                    if stop is not None and stop.is_set():
                        tmp_dest.unlink(missing_ok=True)
                        _cancel()
                        raise ScGateDlError("Interrotto.")
                    out.write(chunk)
    except ScGateDlError:
        raise
    except OSError as exc:
        raise ScGateDlError(
            f"Impossibile scaricare il file da sc-gate-dl: {exc}"
        ) from exc

    if not tmp_dest.exists() or tmp_dest.stat().st_size == 0:
        raise ScGateDlError("sc-gate-dl ha restituito un file vuoto.")

    final = dest.parent / (dest.stem + ext)
    tmp_dest.rename(final)
    return final
