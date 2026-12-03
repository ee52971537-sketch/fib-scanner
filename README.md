# fib-scanner

Fibonacci scanner + dashboard for serv00, kept in sync with the Muse dashboard.

## Files

- `scanner.py` — Fib scanner (OKX perpetual data, lookback-50 swing, framework 78.6%/61.8%/50%)
- `osc.py` — oscillator / RSI / money-flow status (Lux Oscillator Matrix + RSI Primed)
- `notify.py` — Telegram alert sender (reads `telegram.json` + `alerts_pending.json`)
- `fib.html` — dashboard page (reads only `dashboard_snapshot.json`, no OKX calls)
- `update.sh` — one-click update script (run on serv00)

## Update on serv00

```bash
bash ~/fib-scanner/update.sh
```

This pulls the latest `scanner.py`, `osc.py`, `notify.py` and `fib.html` from this repo.
It does NOT touch `watchlist.json`, `datasource.json`, `state.json`,
`telegram.json`, weekly caches, or `dashboard_snapshot.json`.

## Layout on serv00

- Scanner: `~/fib-scanner/` (`scanner.py`, `osc.py`, `notify.py`, plus local
  `watchlist.json`, `datasource.json`, `state.json`, `telegram.json`, caches)
- Page: `~/domains/walterh.serv00.net/public_html/fib.html`
- Cron (every 5 min): runs `scanner.py --once`, then `notify.py`, then copies
  `dashboard_snapshot.json` to `public_html/`
