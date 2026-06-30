# 🔗 Miroo Router

**Local AI Gateway** — smart routing, multi-key rotation, auto model discovery, circuit breaker.

Bikin banyak API provider/AI jadi **satu endpoint local** yang auto-switch kalau lemot, down, credit habis.

---

## ✨ Fitur

| Fitur | Detail |
|-------|--------|
| **Multi-Provider** | Bisa daftar banyak provider (OpenRouter, OpenAI, custom, local) sekaligus |
| **Multi-Key Rotator** | 1 provider = bisa punya **ratusan API key** auto-rotate kalau ada yang kena rate limit |
| **Aggressive Rotation** | Key fail **2x langsung skip**, auto recovery dalam **30 detik** |
| **Circuit Breaker** | Provider lemot/down langsung flag OPEN, test ulang otomatis |
| **Auto Model Discovery** | Fetch semua model dari endpoint `/models` provider, **338+ model otomatis tanpa daftar manual** |
| **OpenAI-Compatible** | Client tinggal ganti `base_url` ke router, langsung jalan |
| **Web Dashboard** | Add/Edit/Delete provider + liat health status real-time via browser |
| **Systemd Ready** | Auto-start saat VPS boot, auto-restart kalau crash |
| **Credit Check** | Deteksi credit remaining via header (OpenRouter style) |
| **API Key Validator** | CLI tool buat cek key masih aktif atau udah mati |

---

## 🚀 Quick Start (Lokal)

```bash
# 1. Clone & setup
git clone https://github.com/diobagusberaksi/miroo-router.git
cd miroo-router
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 2. Edit config
cp config.yaml config.yaml.bak
nano config.yaml        # paste API keys kamu

# 3. Run
./start.sh              # atau: python3 -m uvicorn miroo_router.server:app --host 0.0.0.0 --port 8765
```

Dashboard: `http://localhost:8765`

---

## 🖥️ Deploy di VPS (Production)

```bash
# 1. SSH ke VPS, clone repo
git clone https://github.com/diobagusberaksi/miroo-router.git
cd miroo-router && python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt

# 2. Edit config.yaml (isi provider + key)
nano config.yaml

# 3. Install systemd auto-start
sudo ./install-systemd.sh ubuntu   # ganti 'ubuntu' sama user VPS kamu

# 4. Cek status
./manage.sh status
./manage.sh logs
```

Server langsung up di `http://vps-ip:8765`

---

## ⚙️ Konfigurasi (config.yaml)

### Single Key per Provider
```yaml
providers:
  - name: openrouter
    base_url: https://openrouter.ai/api/v1
    api_key: ***
    models:
      - name: deepseek/deepseek-chat
        alias: deepseek
    weight: 100
    timeout: 90
```

### Multi-Key Rotation (200 key? Bisa!)
```yaml
providers:
  - name: openrouter
    base_url: https://openrouter.ai/api/v1
    api_key:
      - ***
      - ***
      - ***
      # ... tambahin tanpa batas
    models:
      - name: deepseek/deepseek-chat
        alias: deepseek
    auto_discover: true   # ← auto fetch semua model dari provider
    weight: 100
```

### Settings Global
```yaml
settings:
  health_check_interval: 30   # detik
  slow_threshold: 15          # detik, lemot = flag
  failure_threshold: 2        # consecutive fail sebelum down
  max_retries: 3              # retry count
  retry_backoff: 2            # exponential backoff multiplier
  default_model_alias: deepseek
  circuit_halfopen_after: 60  # tes ulang provider setelah 60 detik
  discover_ttl: 300           # refresh model list tiap 5 menit
```

---

## 📡 Cara Client Pakai

### Python (openai SDK)
```python
import openai

client = openai.OpenAI(
    api_key="dummy",                        # router pakai key internal
    base_url="http://43.134.72.40:8765/v1"  # ganti sama IP router kamu
)

# Pakai alias dari config
resp = client.chat.completions.create(
    model="deepseek",
    messages=[{"role":"user","content":"Halo"}]
)

# ATAU pakai exact model name dari discovery
resp = client.chat.completions.create(
    model="anthropic/claude-sonnet-4",
    messages=[{"role":"user","content":"Halo"}]
)
```

### curl
```bash
curl http://43.134.72.40:8765/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek","messages":[{"role":"user","content":"test"}]}'
```

---

## 🔍 API Key Validator (Bonus Tool)

Cek apakah key masih aktif, quota sisa berapa:

```bash
cd miroo-router
source venv/bin/activate

# Single key
python3 -m miroo_router.key_checker https://openrouter.ai/api/v1 ***

# Output:
# {
#   "valid": true,
#   "status": "active",
#   "latency_ms": 207.5,
#   "models_available": 338,
#   "credit_remaining": "999999",
#   "rate_limit": "1000000",
#   "error": null
# }
```

---

## 🛠️ Management Commands

| Command | Action |
|---------|--------|
| `./manage.sh start` | Start systemd service |
| `./manage.sh stop` | Stop service |
| `./manage.sh restart` | Restart service |
| `./manage.sh status` | Cek status |
| `./manage.sh logs` | Live log streaming |
| `./manage.sh run` | Run manual (dev mode) |
| `./manage.sh install` | Install systemd |

---

## 🩺 Troubleshooting

| Masalah | Solusi |
|---------|--------|
| **Provider DOWN terus** | Cek API key valid? `python3 -m miroo_router.key_checker <url> <key>` |
| **Key ke-ban semua** | Coba naikin `slow_threshold` atau cek rate limit provider |
| **Model ga ketemu** | Aktifkan `auto_discover: true`, atau tambahin manual di config |
| **Port 8765 occupied** | Ganti `port` di config.yaml, restart |
| **VPS restart mati** | Pastikan `sudo ./install-systemd.sh` sudah dijalankan |

---

## 📁 Project Structure

```
miroo-router/
├── config.yaml              # Provider + keys config
├── miroo_router/
│   ├── core.py              # Engine routing + discovery
│   ├── server.py            # FastAPI + dashboard
│   └── key_checker.py       # API key validator tool
├── start.sh                 # Quick start script
├── manage.sh                # Systemd management
├── install-systemd.sh       # Install as service
├── miroo-router@.service    # systemd template
└── requirements.txt
```

---

## 📝 Changelog

- **v1.0** — Initial release: multi-provider, multi-key, circuit breaker, model discovery, dashboard, key checker

---

Made by Mirooo 🔥
