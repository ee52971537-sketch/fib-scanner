#!/usr/bin/env bash
# One-click update for the serv00 Fib scanner + dashboard page.
# Pulls the latest files from GitHub and places them in the right spots.
# Run on serv00:  bash ~/fib-scanner/update.sh
# Does NOT touch: watchlist.json, datasource.json, state.json, telegram.json,
# weekly caches, or dashboard_snapshot.json (auto-updated by the cron).
set -euo pipefail

BASE="https://raw.githubusercontent.com/ee52971537-sketch/fib-scanner/main"
SCANNER_DIR="$HOME/fib-scanner"
WEB_DIR="$HOME/domains/walterh.serv00.net/public_html"

# Self-update: if the update.sh on GitHub is newer, replace this copy and re-run,
# so future file additions reach serv00 without a manual re-install.
SELF_TMP="$(mktemp)"
if curl -fsSL "$BASE/update.sh" -o "$SELF_TMP" && [ -s "$SELF_TMP" ]; then
  if ! cmp -s "$SELF_TMP" "$0"; then
    cp "$SELF_TMP" "$0"
    rm -f "$SELF_TMP"
    exec bash "$0" "$@"
  fi
fi
rm -f "$SELF_TMP"

curl -fsSL "$BASE/scanner.py" -o "$SCANNER_DIR/scanner.py"
curl -fsSL "$BASE/osc.py" -o "$SCANNER_DIR/osc.py"
curl -fsSL "$BASE/notify.py" -o "$SCANNER_DIR/notify.py"
curl -fsSL "$BASE/refresh_scan.sh" -o "$SCANNER_DIR/refresh_scan.sh"
curl -fsSL "$BASE/check_refresh.sh" -o "$SCANNER_DIR/check_refresh.sh"
curl -fsSL "$BASE/apply_settings.py" -o "$SCANNER_DIR/apply_settings.py"
curl -fsSL "$BASE/check_settings.sh" -o "$SCANNER_DIR/check_settings.sh"
curl -fsSL "$BASE/fib.html" -o "$WEB_DIR/fib.html"
curl -fsSL "$BASE/refresh.php" -o "$WEB_DIR/refresh.php"
curl -fsSL "$BASE/settings.php" -o "$WEB_DIR/settings.php"
echo "updated: scanner.py osc.py notify.py refresh_scan.sh check_refresh.sh apply_settings.py check_settings.sh fib.html refresh.php settings.php"
echo "next scan (cron, every 5 min) will use the new code."
