#!/usr/bin/env bash
# Miroo Router — quick start
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# venv aktif
if [ -f venv/bin/activate ]; then
    source venv/bin/activate
fi

# install deps kalo belum
if ! python3 -c "import fastapi" 2>/dev/null; then
    echo "Installing deps..."
    pip install -r requirements.txt -q
fi

# hint
if [ ! -f config.yaml ]; then
    echo "config.yaml tidak ditemukan. Copy dari config.yaml.example atau buat baru."
    exit 1
fi

echo "Miroo Router start di http://0.0.0.0:8765"
exec python3 -m uvicorn miroo_router.server:app --host 0.0.0.0 --port 8765 --reload
