#!/bin/bash
# Avvia il sito Spotify → MP3 e apre il browser.
cd "$(dirname "$0")" || exit 1
export PORT="${PORT:-8765}"

if [ ! -x .venv/bin/python ]; then
  echo "Creo l'ambiente Python (solo la prima volta)…"
  python3 -m venv .venv || exit 1
  .venv/bin/python -m pip install -q --upgrade pip
fi

# Copia dei requisiti già installati: se manca (installazione interrotta) o è
# diversa (requisiti aggiornati) si installano le librerie.
if ! cmp -s requirements.txt .venv/requirements.installed; then
  echo "Installo le librerie…"
  .venv/bin/python -m pip install -q -r requirements.txt || {
    echo "Installazione non riuscita: controlla la connessione e rilancia ./run.sh"
    exit 1
  }
  cp requirements.txt .venv/requirements.installed
fi

# Apre il browser appena il server risponde (al massimo dopo 60 secondi).
(
  for _ in $(seq 120); do
    kill -0 $$ 2>/dev/null || exit  # il server si è già chiuso
    if curl -s -o /dev/null -m 2 "http://127.0.0.1:$PORT/"; then
      open "http://127.0.0.1:$PORT" 2>/dev/null
      break
    fi
    sleep 0.5
  done
) &
exec .venv/bin/python app.py
