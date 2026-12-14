#!/usr/bin/env bash
# Fib scanner fresh install on EUserv (prepared 2026-12-14 after serv00 ban).
# Run ON the EUserv machine as the user that will own the cron.
# Differences vs serv00 update.sh:
#   - also fetches radius_keltner.py (serv00 update.sh omitted it; missing
#     module silently drops the white-line/moon-bay snapshot)
#   - seeds watchlist/modes/datasource to Liu's last serv00 state instead of
#     scanner defaults ([ETH] only, both modes on)
#   - no public_html/PHP dashboard: EUserv free is IPv6-only, page serving
#     is decided separately; this installs scanner + snapshot only
#   - no Telegram: token was only on serv00; notify.py is fetched but cron
#     does not run it until telegram.json is recreated
set -euo pipefail

BASE="https://raw.githubusercontent.com/ee52971537-sketch/fib-scanner/main"
DIR="$HOME/fib-scanner"
mkdir -p "$DIR"
cd "$DIR"

command -v python3 >/dev/null || { echo "python3 missing - install it first"; exit 1; }
python3 --version

# OKX reachability over this machine's network (IPv6-only): fail early.
python3 - <<'PY'
import json, urllib.request
url = "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT-SWAP&bar=5m&limit=1"
req = urllib.request.Request(url, headers={"User-Agent": "fib-scanner/1.0"})
with urllib.request.urlopen(req, timeout=15) as r:
    payload = json.loads(r.read().decode("utf-8"))
assert payload.get("code") == "0", payload
print("OKX reachable, code 0")
PY

for f in scanner.py osc.py radius_keltner.py notify.py apply_settings.py fib.html; do
  curl -fsSL "$BASE/$f" -o "$f"
  echo "fetched $f"
done

# Seed config only when absent, so re-running never clobbers live settings.
[ -f watchlist.json ]  || cat > watchlist.json <<'JSON'
{"sources": {"okx-swap": ["BTC", "ETH", "NVDA", "SOL", "XAU", "TSLA"], "okx-spot": ["BTC", "ETH", "NVDA", "SOL", "XAU", "TSLA"], "binance-swap": ["BTC", "ETH", "NVDA", "SOL", "XAU", "TSLA"], "binance-spot": ["BTC", "ETH", "NVDA", "SOL", "XAU", "TSLA"], "us-stock": [], "cn-stock": []}}
JSON
[ -f modes.json ]      || echo '{"live": false, "confirmed": true}' > modes.json
[ -f datasource.json ] || echo '{"source": "okx-swap"}' > datasource.json

# First cycle in the foreground: verifies snapshot + timing on 1 core/1GB.
time python3 scanner.py --once
python3 - <<'PY'
import json
snap = json.load(open("dashboard_snapshot.json"))
print("symbols:", [s.get("symbol") or s.get("base") for s in snap.get("symbols", [])])
print("datasource:", snap.get("datasource"))
PY

# Cron every 5 minutes (idempotent: replaces any existing fib-scanner line).
CRON_LINE="*/5 * * * * cd $DIR && /usr/bin/env python3 scanner.py --once >> scanner-cron.log 2>&1 # fib-scanner"
( crontab -l 2>/dev/null | grep -v '# fib-scanner' ; echo "$CRON_LINE" ) | crontab -
echo "cron installed:"
crontab -l | grep '# fib-scanner'
echo "done. Dashboard page serving + Telegram bot recreation are separate steps."
