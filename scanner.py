#!/usr/bin/env python3
"""Fib scanner for Liu's Fibonacci opportunity scanner.

Pure Python 3 standard library only (urllib, json, time, os, datetime).
Contract: ~/workspace/goals/openmarket-fibonacci-retracement-drawing/
         hidden_files/fib-scanner/CONTRACT.md

  python3 scanner.py --once     one poll cycle then exit (production path,
                                    a hook calls this every 5 min)
  python3 scanner.py --loop     repeat every 300 s
  python3 scanner.py --dry-run  fetch + compute + print only, write NO files
  (extra, test-only) --base-dir DIR  use DIR instead of the script directory

No trading, no orders, no keys. Data sources are pluggable adapters
(OKX swap/spot now; any market later — crypto exchanges, US stocks,
A-shares); public APIs only, no keys.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# Oscillator/RSI status (Lux Matrix + RSI Primed, verified replication in
# osc.py). The scanner passes bars in; osc.py never fetches or touches
# state files.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import osc as osc_mod
# White line + moon bay snapshot (Radius Trend + Keltner basis, verified
# replication in radius_keltner.py; v4 demo approved by Liu 2026-12-04).
# Same pattern: the scanner passes bars in; the module never fetches.
# Defensive import: if radius_keltner.py is missing (e.g. an old
# update.sh that does not fetch it yet), the scanner must keep running
# — it just skips the snapshots instead of crashing on import.
try:
    import radius_keltner as rk_mod
except ImportError:
    rk_mod = None

OKX_CANDLES_URL = "https://www.okx.com/api/v5/market/candles"
OKX_HISTORY_CANDLES_URL = "https://www.okx.com/api/v5/market/history-candles"
OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments"
LOOKBACK = 50
MIN_BARS = 101
POLL_INTERVAL_SECS = 300
CYCLE_TIMEOUT_SECS = 240
HTTP_TIMEOUT_SECS = 15
MAX_OPPORTUNITIES = 200
LOG_MAX_LINES = 1000
# Deep fetch for synthesis sources (15m/1H): 900 source bars -> 300
# synthesized bars, so 45m/3h both contain swing flips in-window.
# The source TF's OWN Fib still uses only the last 360 bars (unchanged
# window -> its levels/swing_id do not change, no re-alerts).
SYNTH_SOURCE_FETCH = 900
SYNTH_SOURCE_WINDOW = 360
# Oscillator status (Liu 2026-12-03 17:14 approved the v4 demo): per
# framework timeframe. Non-1w TFs use the last OSC_WINDOW bars.
# 2026-12-04: Liu found the dashboard's bull/bear averages disagree with
# his chart (ETH 15m: dashboard bear_avg -17.26 vs chart -15.94, so the
# dashboard missed a bear big-money note the chart shows). The averages
# are history-dependent (the bull/bear lists accumulate over the whole
# run), and 300 bars is not enough for them to converge to the chart's
# full-history values — the chart is what Liu trades from, so the
# dashboard must match it. OSC_WINDOW is now 1000 (the most one
# Binance/OKX request returns); the Fib keeps its 300-bar window
# (FIB_WINDOW) so frameworks/swing_ids do not change and no re-alerts.
# 1w is different: it needs UTC-aligned weeks with FULL history (see
# weekly cache below); 150 weeks even flips the BTC 1w RSI state
# (43.16 正常 vs 27.47 超卖 at full history).
OSC_WINDOW = 1000
FIB_WINDOW = 300
# Weekly-cache backfill: history-candles pages (100 bars each) fetched per
# cycle while the cache is incomplete (~24 weeks per cycle at 40 pages).
WEEKLY_BACKFILL_PAGES_PER_CYCLE = 40
WEEKLY_BACKFILL_PAGE_SLEEP_SECS = 0.15

CST = timezone(timedelta(hours=8))  # Asia/Shanghai, no DST

# tf -> (OKX native bar or None if synthesized, period ms, synthesis source tf)
TIMEFRAMES = [
    ("5m",  "5m",  5 * 60 * 1000, None),
    ("15m", "15m", 15 * 60 * 1000, None),
    ("30m", "30m", 30 * 60 * 1000, None),
    ("45m", None,  45 * 60 * 1000, "15m"),
    ("1h",  "1H",  60 * 60 * 1000, None),
    ("2h",  "2H",  2 * 60 * 60 * 1000, None),
    ("3h",  None,  3 * 60 * 60 * 1000, "1h"),
    ("4h",  "4H",  4 * 60 * 60 * 1000, None),
    ("1d",  "1D",  24 * 60 * 60 * 1000, None),
    ("1w",  "1W",  7 * 24 * 60 * 60 * 1000, None),
    ("1M",  "1M",  30 * 24 * 60 * 60 * 1000, None),  # month length varies;
    # 1M period ms is only used for xFuture (not surfaced); 30d is the estimate.
]
TF_MS = {tf: ms for tf, _, ms, _ in TIMEFRAMES}
NATIVE_BAR = {tf: bar for tf, bar, _, _ in TIMEFRAMES if bar}
SYNTH_SOURCE = {tf: src for tf, _, _, src in TIMEFRAMES if src}

LEVEL_NAMES = ["78.6%", "61.8%", "50%", "38.2%", "23.6%"]
# reverse=ON: level name -> factor applied to span from the start anchor
LEVEL_FACTORS = {"78.6%": 0.236, "61.8%": 0.382, "50%": 0.5,
                 "38.2%": 0.618, "23.6%": 0.764}
# Focus levels Liu watches (rebound likely -> profit space). Shown first on
# the dashboard; 38.2%/23.6% are kept but moved to the back.
FOCUS_LEVELS = ["50%", "61.8%", "78.6%"]
# First rebound target per level (Liu's retracement method, from the
# indicator). 23.6% is the final boundary: no further target.
FIRST_TARGET = {"78.6%": "50%", "61.8%": "38.2%", "50%": "23.6%",
                "38.2%": "23.6%", "23.6%": None}
# Label depth ordering (Liu 2026-12-03: touches within one swing are
# SEQUENTIAL, not independent). Deepest = largest retracement label.
# 78.6% is deepest, 23.6% is shallowest (final boundary). A touch of a
# SHALLower label during the rebound is REALIZATION of the earlier deep
# touch, NOT a new opportunity. Only a touch of a DEEPER label is new.
DEPTH_RANK = {"78.6%": 5, "61.8%": 4, "50%": 3, "38.2%": 2, "23.6%": 1}
# Realization bands for opportunities (fraction of the move from touch
# price to the max target, 23.6%, already covered by the current price).
# >=0.80 "almost" = mostly done, NOT a fresh entry (Liu: entering after
# price already moved ~80% risks immediate reversal).
REALIZED_FRESH_MAX = 0.25
REALIZED_ALMOST_MIN = 0.80

# ---------------------------------------------------------------- helpers

def now_iso():
    return datetime.now(CST).isoformat(timespec="seconds")


def iso_from_ts_ms(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=CST).isoformat(timespec="seconds")


def log_line(base_dir, msg):
    line = "%s %s" % (now_iso(), msg)
    print(line, flush=True)
    path = os.path.join(base_dir, "scanner.log")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        # truncate to last LOG_MAX_LINES lines
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > LOG_MAX_LINES:
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines[-LOG_MAX_LINES:])
    except OSError:
        pass


def atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def normalize_symbol(raw, adapter=None):
    """Bare base -> (base, inst_id) per the ACTIVE adapter: 'BTC' ->
    ('BTC', 'BTC-USDT-SWAP') on okx-swap, ('BTC', 'BTC-USDT') on okx-spot.
    An explicit '-SWAP' suffix stays a swap id; a '-USDT' suffix means the
    swap on the swap source, the pair itself on the spot source.
    The scanner follows Liu's chart, which is the OKX USDT perpetual swap
    (e.g. ETH-USDT-SWAP), NOT spot, when the source is okx-swap. Spot and
    swap differ by the basis and their wicks differ, which shifts Fib
    levels enough to flip marginal touches (OKX 15m 61.8% vs spot 50%,
    Liu 2026-12-03)."""
    ad = adapter or ADAPTERS[DEFAULT_SOURCE]
    s = str(raw).strip().upper()
    if s.endswith("-SWAP"):
        return s.split("-")[0], s
    if s.endswith("-USDT"):
        base = s.split("-")[0]
        if ad["id"] == "okx-swap":
            return base, s + "-SWAP"
        return base, s
    base = s.split("-")[0]
    return base, ad["inst_id_for"](base)


# ---------------------------------------------------------------- data sources
# Generic adapter interface (Liu 2026-12-03 15:04): the scanner must be able
# to take ANY market later — crypto exchanges, US stocks (Yahoo), A-shares
# (Sina/Tencent) — without touching the Fib computation. Every adapter
# exposes the same contract and returns standard OHLC bars; compute_fib /
# swing_state_from_bars only consume bars and never know the source.
# Adapter fields:
#   id: stable id, e.g. "okx-swap"
#   exchange: e.g. "OKX" (shown on the dashboard)
#   instrument_type: e.g. "永续合约" / "现货" (shown on the dashboard)
#   display_name: e.g. "OKX 永续合约" (dashboard header)
#   inst_id_for(base): base symbol ("BTC") -> instrument id ("BTC-USDT-SWAP")
#   fetch_bars(inst_id, bar, target_count): ascending
#       [{ts, open, high, low, close, vol}]
#   validate(base): True if the instrument exists on this source (addcoin)
# Binance is HTTP 451-blocked from this VM (restricted location, verified
# 2026-12-03 15:01) — its adapters are tested by parsing real samples,
# not by a live fetch here, and verified live on serv00. Yahoo/Sina are
# reachable from this VM and are tested live.


def okx_instrument_exists(inst_type, inst_id):
    """True if OKX lists inst_id under inst_type (SWAP/SPOT). Public,
    no key. Used by the dashboard's add-coin validation."""
    url = "%s?instType=%s&instId=%s" % (OKX_INSTRUMENTS_URL, inst_type, inst_id)
    req = urllib.request.Request(url, headers={"User-Agent": "fib-scanner/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    return payload.get("code") == "0" and bool(payload.get("data"))


ADAPTERS = {
    "okx-swap": {
        "id": "okx-swap",
        "exchange": "OKX",
        "instrument_type": "永续合约",
        "display_name": "OKX 永续合约",
        "inst_id_for": lambda base: "%s-USDT-SWAP" % base,
        "fetch_bars": lambda inst_id, bar, target_count=300: (
            okx_fetch_bars(inst_id, bar, target_count)),
        "validate": lambda base: okx_instrument_exists(
            "SWAP", "%s-USDT-SWAP" % base),
    },
    "okx-spot": {
        "id": "okx-spot",
        "exchange": "OKX",
        "instrument_type": "现货",
        "display_name": "OKX 现货",
        "inst_id_for": lambda base: "%s-USDT" % base,
        "fetch_bars": lambda inst_id, bar, target_count=300: (
            okx_fetch_bars(inst_id, bar, target_count)),
        "validate": lambda base: okx_instrument_exists(
            "SPOT", "%s-USDT" % base),
    },
    "binance-swap": {
        "id": "binance-swap",
        "exchange": "Binance",
        "instrument_type": "永续合约",
        "display_name": "Binance 永续合约",
        "inst_id_for": lambda base: "%sUSDT" % base,
        "fetch_bars": lambda inst_id, bar, target_count=300: (
            binance_fetch_bars(inst_id, bar, target_count)),
        "validate": lambda base: binance_instrument_exists(
            "%sUSDT" % base),
    },
    "binance-spot": {
        "id": "binance-spot",
        "exchange": "Binance",
        "instrument_type": "现货",
        "display_name": "Binance 现货",
        "inst_id_for": lambda base: "%sUSDT" % base,
        "fetch_bars": lambda inst_id, bar, target_count=300: (
            binance_fetch_bars(inst_id, bar, target_count,
                               base_url=BINANCE_SPOT_KLINES_URL)),
        "validate": lambda base: binance_instrument_exists(
            "%sUSDT" % base, base_url=BINANCE_SPOT_KLINES_URL),
    },
    "us-stock": {
        "id": "us-stock",
        "exchange": "Yahoo",
        "instrument_type": "美股",
        "display_name": "美股",
        "inst_id_for": lambda base: base,
        "fetch_bars": lambda inst_id, bar, target_count=300: (
            yahoo_fetch_bars(inst_id, bar, target_count)),
        "validate": lambda base: yahoo_ticker_exists(base),
    },
    "cn-stock": {
        "id": "cn-stock",
        "exchange": "Sina",
        "instrument_type": "A股",
        "display_name": "A股",
        "inst_id_for": lambda base: base,
        "fetch_bars": lambda inst_id, bar, target_count=300: (
            sina_fetch_bars(inst_id, bar, target_count)),
        "validate": lambda base: sina_code_exists(base),
    },
}
DEFAULT_SOURCE = "okx-swap"


def get_adapter(source_id):
    """Adapter dict for source_id; unknown/missing -> default okx-swap."""
    return ADAPTERS.get(source_id) or ADAPTERS[DEFAULT_SOURCE]


def load_datasource(base_dir):
    """Active source id from datasource.json; missing/invalid -> default.
    Written by the dashboard's set-source action; read fresh every cycle."""
    cfg = load_json(os.path.join(base_dir, "datasource.json"), None)
    if isinstance(cfg, dict) and cfg.get("source") in ADAPTERS:
        return cfg["source"]
    return DEFAULT_SOURCE


def load_modes(base_dir):
    """Framework modes enabled for computation (Liu 2026-12-05 pause
    feature). modes.json {"live": bool, "confirmed": bool}; missing or
    invalid -> both True. Read fresh every cycle, like datasource.json.
    Written by the dashboard's pause checkboxes via the setmodes action.
    A paused mode is never computed (saves server load) and its
    snapshot fields are null; the chosen framework falls back to the
    other mode, or to nothing when both are paused."""
    cfg = load_json(os.path.join(base_dir, "modes.json"), None)
    if isinstance(cfg, dict):
        return {"live": bool(cfg.get("live", True)),
                "confirmed": bool(cfg.get("confirmed", True))}
    return {"live": True, "confirmed": True}


# ---------------------------------------------------------------- per-source watchlists
# Watchlists are PER SOURCE (Liu 2026-12-04: "能不能分好类呀？该接口只对
# 应该接口里的内容。A股里没有这些"): switching to A-shares must not keep
# showing BTC/ETH, which do not exist on that market (Sina returns 0 bars
# -> every timeframe "摆动未确认"). Each source has its own symbol list;
# the scan cycle uses ONLY the active source's list, and an empty list
# means an empty board (never fall back to another source's symbols).
# The four crypto sources share the same coins (a coin exists on all of
# them); the two stock sources start empty and get their own tickers.
CRYPTO_SOURCES = ("okx-swap", "okx-spot", "binance-swap", "binance-spot")
STOCK_SOURCES = ("us-stock", "cn-stock")
ALL_SOURCES = CRYPTO_SOURCES + STOCK_SOURCES


def default_watchlist():
    """Fresh per-source watchlist: [ETH] on the four crypto sources,
    empty stock lists."""
    sources = {s: ["ETH"] for s in CRYPTO_SOURCES}
    for s in STOCK_SOURCES:
        sources[s] = []
    return {"sources": sources}


def migrate_watchlist(data):
    """Normalize any watchlist.json content to the per-source format.
    Returns {"sources": {source_id: [SYMBOLS...]}} or None if the input
    is unusable. Old formats: a flat list ["BTC", "ETH"] or a dict
    {"symbols": [...]} -> that list becomes the four crypto sources'
    list; stock sources start empty. Already-new dicts are normalized
    (missing keys filled with [], symbols upper-cased)."""
    if isinstance(data, list):
        symbols = [str(s).strip().upper() for s in data if str(s).strip()]
        if not symbols:
            return None
        sources = {s: list(symbols) for s in CRYPTO_SOURCES}
        for s in STOCK_SOURCES:
            sources[s] = []
        return {"sources": sources}
    if isinstance(data, dict):
        if isinstance(data.get("sources"), dict):
            src = data["sources"]
            out = {}
            for sid in ALL_SOURCES:
                lst = src.get(sid)
                if not isinstance(lst, list):
                    lst = []
                out[sid] = [str(s).strip().upper() for s in lst
                            if str(s).strip()]
            return {"sources": out}
        if isinstance(data.get("symbols"), list):
            symbols = [str(s).strip().upper() for s in data["symbols"]
                       if str(s).strip()]
            if not symbols:
                return None
            sources = {s: list(symbols) for s in CRYPTO_SOURCES}
            for s in STOCK_SOURCES:
                sources[s] = []
            return {"sources": sources}
    return None


# ---------------------------------------------------------------- OKX fetch

def okx_fetch_page(inst_id, bar, limit=300, after=None):
    """One OKX candles request. Returns list of raw rows (newest first).
    NOTE: OKX pagination is counter-intuitive here — verified live 2026-12-03:
    `after=<ts>` returns bars OLDER than ts (next page backwards in time),
    while `before=<ts>` returns bars NEWER than ts. So older pages use `after`."""
    url = "%s?instId=%s&bar=%s&limit=%d" % (OKX_CANDLES_URL, inst_id, bar, limit)
    if after is not None:
        url += "&after=%d" % after
    req = urllib.request.Request(url, headers={"User-Agent": "fib-scanner/1.0"})
    last_err = None
    for _ in range(2):  # one retry on transient failure
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e
            time.sleep(1)
    else:
        raise RuntimeError("OKX request failed for %s %s: %s" % (inst_id, bar, last_err))
    if payload.get("code") != "0":
        raise RuntimeError("OKX error for %s %s: code=%s msg=%s"
                           % (inst_id, bar, payload.get("code"), payload.get("msg")))
    data = payload.get("data") or []
    return data


def parse_bars(rows):
    """Raw OKX rows (newest first) -> ascending list of dicts."""
    bars = []
    for r in rows:
        try:
            bars.append({
                "ts": int(r[0]),
                "open": float(r[1]), "high": float(r[2]),
                "low": float(r[3]), "close": float(r[4]),
                "vol": float(r[5]),
            })
        except (ValueError, TypeError, IndexError):
            continue
    bars.sort(key=lambda b: b["ts"])
    # dedupe by ts (pagination overlap), keep newest-first row's values on clash
    seen = {}
    for b in bars:
        seen[b["ts"]] = b
    return [seen[k] for k in sorted(seen)]


def okx_fetch_bars(inst_id, bar, target_count=300):
    """Fetch `target_count` newest bars ascending. Paginates with `after`
    (OKX's backwards-page param, see okx_fetch_page) when target_count > 300
    (needed for synthesis sources). This is the OKX adapters' fetch_bars;
    other adapters implement the same signature and return the same
    ascending [{ts, open, high, low, close, vol}] shape."""
    rows = okx_fetch_page(inst_id, bar, limit=300)
    bars = parse_bars(rows)
    while len(bars) < target_count and bars:
        oldest_ts = bars[0]["ts"]
        more = okx_fetch_page(inst_id, bar, limit=300, after=oldest_ts)
        if not more:
            break
        new_bars = parse_bars(more)
        if not new_bars or new_bars[-1]["ts"] >= oldest_ts:
            break
        merged = {b["ts"]: b for b in new_bars + bars}
        bars = [merged[k] for k in sorted(merged)]
    return bars[-target_count:] if len(bars) > target_count else bars


# ---------------------------------------------------------------- Binance fetch
# USDT-margined perpetuals (fapi). Public, no key. Verified reachable from
# serv00 2026-12-04 10:41 (Liu's curl returned 2 BTCUSDT 1h klines);
# BLOCKED from this VM (HTTP 451), so the adapter is tested by parsing
# that real sample, not by a live fetch here. Klines arrive ascending
# (oldest first); rows are arrays:
#   [open_time, open, high, low, close, volume, close_time, quote_vol,
#    trades, taker_buy_base, taker_buy_quote, ignore]
# Interval strings differ from OKX only in case: 1H->1h, 1D->1d, 1W->1w.
# limit caps at 1500; the scanner needs at most 900, so one request
# normally suffices; paginate backwards with endTime when more is needed.

BINANCE_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
BINANCE_SPOT_KLINES_URL = "https://api.binance.com/api/v3/klines"
BINANCE_INTERVAL = {"1H": "1h", "2H": "2h", "4H": "4h", "1D": "1d", "1W": "1w"}


def binance_interval(bar):
    return BINANCE_INTERVAL.get(bar, bar)


def binance_fetch_page(symbol, interval, limit=300, end_time=None,
                       base_url=None):
    """One Binance klines request. Returns a list of raw rows (ascending).
    Raises RuntimeError on HTTP/API failure. `base_url` selects the
    market: default is the fapi perpetual endpoint; the spot adapter
    passes BINANCE_SPOT_KLINES_URL. Spot klines share the fapi row
    format, so binance_parse_rows serves both."""
    url = ("%s?symbol=%s&interval=%s&limit=%d"
           % (base_url or BINANCE_KLINES_URL, symbol, interval, limit))
    if end_time is not None:
        url += "&endTime=%d" % end_time
    req = urllib.request.Request(url, headers={"User-Agent": "fib-scanner/1.0"})
    last_err = None
    for _ in range(2):  # one retry on transient failure
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e
            time.sleep(1)
    else:
        raise RuntimeError("Binance request failed for %s %s: %s"
                           % (symbol, interval, last_err))
    if isinstance(payload, dict):
        # error shape: {"code": -1121, "msg": "Invalid symbol."}
        raise RuntimeError("Binance error for %s %s: code=%s msg=%s"
                           % (symbol, interval, payload.get("code"),
                              payload.get("msg")))
    return payload


def binance_parse_rows(rows):
    """Raw Binance klines rows -> ascending [{ts, open, high, low, close, vol}]."""
    bars = []
    for r in rows:
        try:
            bars.append({
                "ts": int(r[0]),
                "open": float(r[1]), "high": float(r[2]),
                "low": float(r[3]), "close": float(r[4]),
                "vol": float(r[5]),
            })
        except (ValueError, TypeError, IndexError):
            continue
    bars.sort(key=lambda b: b["ts"])
    seen = {}
    for b in bars:
        seen[b["ts"]] = b
    return [seen[k] for k in sorted(seen)]


def binance_fetch_bars(inst_id, bar, target_count=300, base_url=None):
    """Fetch `target_count` newest bars ascending (same shape as
    okx_fetch_bars). `inst_id` is the Binance symbol (e.g. BTCUSDT);
    `bar` is the scanner's OKX-style bar string, mapped to a Binance
    interval. Paginates backwards with endTime when target_count > 1500.
    `base_url` selects perpetual (default) vs spot."""
    interval = binance_interval(bar)
    rows = binance_fetch_page(inst_id, interval,
                              limit=min(target_count, 1500),
                              base_url=base_url)
    bars = binance_parse_rows(rows)
    while len(bars) < target_count and bars:
        oldest_ts = bars[0]["ts"]
        more = binance_fetch_page(inst_id, interval, limit=1500,
                                  end_time=oldest_ts - 1,
                                  base_url=base_url)
        if not more:
            break
        new_bars = binance_parse_rows(more)
        if not new_bars or new_bars[-1]["ts"] >= oldest_ts:
            break
        merged = {b["ts"]: b for b in new_bars + bars}
        bars = [merged[k] for k in sorted(merged)]
    return bars[-target_count:] if len(bars) > target_count else bars


def binance_instrument_exists(symbol, base_url=None):
    """True if Binance lists the USDT `symbol` (e.g. BTCUSDT) on the
    given market (perpetual by default, spot when base_url is the spot
    endpoint). Probes klines with limit=1; an unknown symbol returns
    an error dict."""
    try:
        rows = binance_fetch_page(symbol, "1h", limit=1, base_url=base_url)
    except (RuntimeError, urllib.error.URLError, TimeoutError, OSError,
            ValueError):
        return False
    return isinstance(rows, list) and len(rows) > 0


# ---------------------------------------------------------------- Yahoo fetch (US stocks)
# Yahoo Finance chart API v8, public, no key — but it needs a browser
# User-Agent or it may 401/429. Verified reachable from this VM
# 2026-12-04. Response: chart.result[0] with timestamp[] (seconds) and
# indicators.quote[0] {open, high, low, close, volume} arrays (same
# length, may contain nulls — null bars are skipped). Ticker is the
# symbol itself (AAPL, TSLA, NVDA, BRK.B).
# RANGE GOTCHA (verified 2026-12-04): range=max forces Yahoo to
# downsample everything to quarterly bars (dataGranularity=3mo) no
# matter the interval — 1d/1wk/1mo all returned the same 170 quarterly
# bars. Bounded ranges keep the native granularity:
#   5m/15m/30m -> 1mo (15m gives 536 bars; 2mo is HTTP 422)
#   60m       -> 1y   (~1640 bars: covers the 900-bar 1h synthesis
#                       source and the 1200 60m bars a 4h fetch needs)
#   1d        -> 2y   (501 bars)
#   1wk       -> 10y  (523 bars)
#   1mo       -> 30y  (361 bars)
# Yahoo has no native 2h/4h: those aggregate 60m bars here (same
# aggregate_bars the scanner uses for its own 45m/3h synthesis).
# 45m/3h never reach this adapter — the scanner synthesizes them from
# 15m/1h itself. The 1w oscillator row is omitted for stocks (same as
# Binance): the weekly cache never becomes complete for non-OKX
# adapters, so run_cycle passes _bars=None for 1w.

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/%s"
YAHOO_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0 Safari/537.36"}
# scanner bar -> (Yahoo interval, Yahoo range)
YAHOO_INTERVAL = {"5m": ("5m", "1mo"), "15m": ("15m", "1mo"),
                  "30m": ("30m", "1mo"), "1H": ("60m", "1y"),
                  "2H": ("60m", "1y"), "4H": ("60m", "1y"),
                  "1D": ("1d", "2y"), "1W": ("1wk", "10y"),
                  "1M": ("1mo", "30y")}


def yahoo_fetch_result(ticker, interval, range_):
    """One Yahoo chart request. Returns chart.result[0] (dict).
    Raises RuntimeError on HTTP/API failure or empty result."""
    url = "%s?interval=%s&range=%s" % (YAHOO_CHART_URL % ticker,
                                       interval, range_)
    req = urllib.request.Request(url, headers=YAHOO_UA)
    last_err = None
    for _ in range(2):  # one retry on transient failure
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e
            time.sleep(1)
    else:
        raise RuntimeError("Yahoo request failed for %s %s: %s"
                           % (ticker, interval, last_err))
    chart = payload.get("chart") or {}
    if chart.get("error") is not None:
        raise RuntimeError("Yahoo error for %s %s: %s"
                           % (ticker, interval, chart.get("error")))
    result = chart.get("result") or []
    if not result:
        raise RuntimeError("Yahoo empty result for %s %s" % (ticker, interval))
    return result[0]


def yahoo_parse_result(res):
    """Yahoo chart result -> ascending [{ts, open, high, low, close, vol}].
    Timestamps are seconds -> ms. Bars with any null OHLC are skipped."""
    ts_list = res.get("timestamp") or []
    quotes = ((res.get("indicators") or {}).get("quote") or [{}])
    quote = quotes[0] if quotes else {}
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []
    bars = []
    for i, t in enumerate(ts_list):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            if o is None or h is None or l is None or c is None:
                continue
            v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
            bars.append({"ts": int(t) * 1000,
                         "open": float(o), "high": float(h),
                         "low": float(l), "close": float(c),
                         "vol": float(v)})
        except (IndexError, TypeError, ValueError):
            continue
    bars.sort(key=lambda b: b["ts"])
    seen = {}
    for b in bars:
        seen[b["ts"]] = b
    return [seen[k] for k in sorted(seen)]


def yahoo_fetch_bars(inst_id, bar, target_count=300):
    """Fetch `target_count` newest bars ascending (same shape as
    okx_fetch_bars). `inst_id` is the Yahoo ticker (e.g. AAPL).
    `bar` is the scanner's OKX-style bar string. 2H/4H aggregate 60m
    bars here; 45m/3h are synthesized by the scanner itself."""
    ticker = inst_id.strip().upper()
    interval, range_ = YAHOO_INTERVAL.get(bar, (None, None))
    if interval is None:
        raise RuntimeError("Yahoo: unsupported bar %s" % bar)
    if bar == "2H":
        src = yahoo_parse_result(yahoo_fetch_result(ticker, "60m", "1y"))
        src = src[-(2 * target_count):]
        bars = aggregate_bars(src, 2 * 60 * 60 * 1000)
        return bars[-target_count:] if len(bars) > target_count else bars
    if bar == "4H":
        src = yahoo_parse_result(yahoo_fetch_result(ticker, "60m", "1y"))
        src = src[-(4 * target_count):]
        bars = aggregate_bars(src, 4 * 60 * 60 * 1000)
        return bars[-target_count:] if len(bars) > target_count else bars
    res = yahoo_fetch_result(ticker, interval, range_)
    bars = yahoo_parse_result(res)
    if bar == "1M":
        # Monthly swing flips are slow (50-month lookback): a 300-month
        # window can miss both flips for a secular uptrend (AAPL 1M is
        # warming_up on the last 300 months but ok on the full 361 from
        # range=30y). Monthly history is bounded (~361 bars), so return
        # all of it instead of slicing to target_count.
        return bars
    return bars[-target_count:] if len(bars) > target_count else bars


def yahoo_ticker_exists(ticker):
    """True if Yahoo lists `ticker` (small 1d probe). An unknown ticker
    returns HTTP 404 / an empty result."""
    try:
        res = yahoo_fetch_result(ticker.strip().upper(), "1d", "5d")
    except (RuntimeError, urllib.error.URLError, TimeoutError, OSError,
            ValueError):
        return False
    return bool(res.get("timestamp"))


# ---------------------------------------------------------------- Sina fetch (A-shares)
# Sina K-line API, public, no key. Verified reachable from this VM
# 2026-12-04. CODE is sh600000 (Shanghai) or sz000001 (Shenzhen);
# lowercase it before the request (the scanner uppercases symbols).
# Response is a JSON array of {day, open, high, low, close, volume};
# day is "2026-12-04 11:30:00" (intraday, bar-end time) or "2026-12-04"
# (daily, midnight). An unknown code returns JSON null, not an error.
# scale: 5/15/30/60 minutes, 240 = daily. datalen caps tested live:
# 60m accepts 1200, 5m/15m accept 900, daily accepts 8000 (returns the
# full history, 6441 rows for sh600000 back to 1999-11-10).
# Sina has no native 2h/4h/1w/1M: 2h/4h aggregate 60m bars here;
# 1w/1M aggregate daily bars into calendar weeks (Monday) / months.
# 45m/3h never reach this adapter — the scanner synthesizes them from
# 15m/1h itself. The 1w oscillator row is omitted for stocks (same as
# Binance): the weekly cache never becomes complete for non-OKX
# adapters, so run_cycle passes _bars=None for 1w.

SINA_KLINE_URL = ("http://money.finance.sina.com.cn/quotes_service/api/"
                  "json_v2.php/CN_MarketData.getKLineData")
# scanner bar -> Sina scale (minutes); 2H/4H/1W/1M are aggregated below
SINA_SCALE = {"5m": 5, "15m": 15, "30m": 30, "1H": 60, "1D": 240}


def sina_fetch_page(code, scale, datalen):
    """One Sina K-line request. Returns the JSON array (possibly empty).
    Raises RuntimeError on HTTP failure. An unknown code returns null,
    which json.loads gives as None -> returned as [] here."""
    url = "%s?symbol=%s&scale=%d&ma=no&datalen=%d" % (
        SINA_KLINE_URL, code.lower(), scale, datalen)
    req = urllib.request.Request(url, headers={"User-Agent": "fib-scanner/1.0"})
    last_err = None
    for _ in range(2):  # one retry on transient failure
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e
            time.sleep(1)
    else:
        raise RuntimeError("Sina request failed for %s scale=%s: %s"
                           % (code, scale, last_err))
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise RuntimeError("Sina unexpected response for %s scale=%s: %r"
                           % (code, scale, payload)[:200])
    return payload


def sina_parse_rows(rows):
    """Sina K-line rows -> ascending [{ts, open, high, low, close, vol}].
    Day strings are parsed as CST (Asia/Shanghai)."""
    bars = []
    for r in rows:
        try:
            day = r.get("day") or ""
            if " " in day:
                dt = datetime.strptime(day, "%Y-%m-%d %H:%M:%S")
            else:
                dt = datetime.strptime(day, "%Y-%m-%d")
            dt = dt.replace(tzinfo=CST)
            bars.append({
                "ts": int(dt.timestamp() * 1000),
                "open": float(r["open"]), "high": float(r["high"]),
                "low": float(r["low"]), "close": float(r["close"]),
                "vol": float(r.get("volume") or 0),
            })
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    bars.sort(key=lambda b: b["ts"])
    seen = {}
    for b in bars:
        seen[b["ts"]] = b
    return [seen[k] for k in sorted(seen)]


def aggregate_calendar_days(daily_bars, kind):
    """Aggregate ascending daily bars into calendar weeks ("week", ISO
    Monday) or months ("month"). open=first day, high=max, low=min,
    close=last day, vol=sum, ts=first day's ts. Only full trading days
    exist, so every group is a real bar."""
    groups = {}
    order = []
    for b in daily_bars:
        dt = datetime.fromtimestamp(b["ts"] / 1000.0, tz=CST)
        if kind == "week":
            iso = dt.isocalendar()
            key = (iso[0], iso[1])
        else:
            key = (dt.year, dt.month)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(b)
    out = []
    for key in order:
        g = groups[key]
        out.append({
            "ts": g[0]["ts"],
            "open": g[0]["open"],
            "high": max(x["high"] for x in g),
            "low": min(x["low"] for x in g),
            "close": g[-1]["close"],
            "vol": sum(x["vol"] for x in g),
        })
    return out


def sina_fetch_bars(inst_id, bar, target_count=300):
    """Fetch `target_count` newest bars ascending (same shape as
    okx_fetch_bars). `inst_id` is the Sina code (e.g. sh600000, case
    insensitive). `bar` is the scanner's OKX-style bar string. 2H/4H
    aggregate 60m bars; 1W/1M aggregate daily bars; 45m/3h are
    synthesized by the scanner itself."""
    code = inst_id.strip().lower()
    if bar == "1W":
        daily = sina_parse_rows(sina_fetch_page(code, 240, 2000))
        bars = aggregate_calendar_days(daily, "week")
        return bars[-target_count:] if len(bars) > target_count else bars
    if bar == "1M":
        daily = sina_parse_rows(sina_fetch_page(code, 240, 8000))
        bars = aggregate_calendar_days(daily, "month")
        # Same as Yahoo 1M: monthly flips are slow (50-month lookback),
        # so return all available months (~313 for the oldest A-shares)
        # instead of slicing to target_count.
        return bars
    if bar == "2H":
        src = sina_parse_rows(sina_fetch_page(code, 60, 2 * target_count))
        bars = aggregate_bars(src, 2 * 60 * 60 * 1000)
        return bars[-target_count:] if len(bars) > target_count else bars
    if bar == "4H":
        src = sina_parse_rows(sina_fetch_page(code, 60, 4 * target_count))
        bars = aggregate_bars(src, 4 * 60 * 60 * 1000)
        return bars[-target_count:] if len(bars) > target_count else bars
    scale = SINA_SCALE.get(bar)
    if scale is None:
        raise RuntimeError("Sina: unsupported bar %s" % bar)
    rows = sina_fetch_page(code, scale, target_count)
    bars = sina_parse_rows(rows)
    return bars[-target_count:] if len(bars) > target_count else bars


def sina_code_exists(code):
    """True if Sina lists `code` (small daily probe). An unknown code
    returns JSON null -> empty list."""
    try:
        rows = sina_fetch_page(code.strip().lower(), 240, 5)
    except (RuntimeError, urllib.error.URLError, TimeoutError, OSError,
            ValueError):
        return False
    return isinstance(rows, list) and len(rows) > 0


# ---------------------------------------------------------------- UTC-week cache (oscillator 1w)
# The 1w oscillator values are only correct on UTC-aligned weekly bars
# with FULL history (Liu 2026-12-03: OKX native 1W aligns to Beijing time
# — Sunday 16:00 UTC open — while his chart's 1W aligns to UTC, Monday
# 00:00 UTC; zero overlapping timestamps, so native 1W gives wrong values:
# bull avg 3.21 vs chart 8.09. Bull avg needs ~120 weeks warmup; the RSI
# MA ma_len mode needs full history — 181w gave mode 24 / RSI MA 40.40
# vs chart 30.33, full 363w gives mode 10 / 30.32).
# The stateless 5-min scanner cannot rebuild full-history weeklies every
# cycle, so they live in a cache file per (source, coin):
#   weekly_cache_<source>_<coin>.json
#   {"source", "inst_id", "coin", "complete", "weeks": [...], "updated_at"}
# weeks are ascending UTC-week bars (Monday 00:00 UTC ts). complete=True
# means OKX history is exhausted (a probe page older than the first week
# returned nothing). Incremental update each cycle: fetch the newest 300
# 1h bars (1 request), re-aggregate, merge by ts (refreshes the forming
# week, finalizes the previous one on rollover). Backfill: while the cache
# is incomplete, fetch up to WEEKLY_BACKFILL_PAGES_PER_CYCLE pages of
# history-candles older than the oldest cached week per cycle and prepend.
# Until complete, the 1w osc_status is OMITTED (never shown from truncated
# history — 150 weeks even flips the BTC 1w RSI state). A source switch or
# a new coin starts an empty cache (cold start, backfill only, never
# alerts — osc never alerts at all). Cache files are ~50KB; atomic writes.

def weekly_cache_path(base_dir, source_id, coin):
    return os.path.join(base_dir, "weekly_cache_%s_%s.json"
                        % (source_id, coin))


def load_weekly_cache(base_dir, source_id, coin):
    data = load_json(weekly_cache_path(base_dir, source_id, coin), None)
    if isinstance(data, dict) and isinstance(data.get("weeks"), list):
        return data
    return None


def save_weekly_cache(base_dir, source_id, coin, cache):
    cache["updated_at"] = now_iso()
    atomic_write(weekly_cache_path(base_dir, source_id, coin),
                 json.dumps(cache, ensure_ascii=False, indent=1))


def okx_history_candles_page(inst_id, bar, limit, after):
    """One /market/history-candles request (older data than `after`).
    OKX history-candles caps limit at 100. Returns raw rows (newest first)."""
    url = ("%s?instId=%s&bar=%s&limit=%d&after=%d"
           % (OKX_HISTORY_CANDLES_URL, inst_id, bar, limit, after))
    req = urllib.request.Request(url, headers={"User-Agent": "fib-scanner/1.0"})
    last_err = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e
            time.sleep(1)
    else:
        raise RuntimeError("OKX history-candles failed for %s %s: %s"
                           % (inst_id, bar, last_err))
    if payload.get("code") != "0":
        raise RuntimeError("OKX history error for %s %s: code=%s msg=%s"
                           % (inst_id, bar, payload.get("code"),
                              payload.get("msg")))
    return payload.get("data") or []


def refresh_weekly_cache(base_dir, adapter, symbol, inst_id, source_id,
                         log):
    """Update the UTC-week cache for one coin; return (weeks, complete).
    Never raises — on any failure returns the previously cached weeks
    (possibly None) so the cycle continues; the 1w status is skipped
    when there are no usable weeks. Backfill runs only for OKX adapters
    (history-candles is an OKX endpoint); other adapters get the
    incremental path only and stay incomplete."""
    cache = load_weekly_cache(base_dir, source_id, symbol)
    if cache is None:
        cache = {"source": source_id, "inst_id": inst_id, "coin": symbol,
                 "complete": False, "weeks": []}
    weeks = cache.get("weeks") or []
    complete = bool(cache.get("complete"))
    try:
        # --- incremental: newest 300 1h bars -> re-aggregate -> merge ---
        fresh_1h = adapter["fetch_bars"](inst_id, "1H", 300)
        if fresh_1h:
            new_weeks = osc_mod.aggregate_utc_weeks(fresh_1h)
            if new_weeks:
                # gap check: fresh data must reach back to (or overlap)
                # the cached weeks; otherwise weeks are missing between
                # the cache and the fresh window (scanner was down > 12d).
                # Gap-fill uses OKX history-candles, so OKX adapters only.
                if (weeks and adapter["id"].startswith("okx-")
                        and new_weeks[0]["ts"] > weeks[-1]["ts"] + osc_mod.WEEK_MS):
                    log("WARN weekly %s: gap between cache (last %s) and "
                        "fresh 1h (first week %s); filling with history "
                        "pages" % (symbol,
                                   iso_from_ts_ms(weeks[-1]["ts"]),
                                   iso_from_ts_ms(new_weeks[0]["ts"])))
                    cursor = new_weeks[0]["ts"]
                    for _ in range(20):
                        rows = okx_history_candles_page(
                            inst_id, "1H", 100, cursor)
                        if not rows:
                            break
                        old = parse_bars(rows)
                        if not old or old[-1]["ts"] >= cursor:
                            break
                        fill = osc_mod.aggregate_utc_weeks(old)
                        merged = {w["ts"]: w for w in weeks}
                        for w in fill:
                            merged[w["ts"]] = w
                        weeks = [merged[k] for k in sorted(merged)]
                        cursor = old[0]["ts"]
                        if old[0]["ts"] <= weeks[0]["ts"]:
                            break
                        time.sleep(WEEKLY_BACKFILL_PAGE_SLEEP_SECS)
                merged = {w["ts"]: w for w in weeks}
                for w in new_weeks:
                    merged[w["ts"]] = w
                weeks = [merged[k] for k in sorted(merged)]
        # --- backfill: older pages while incomplete (OKX only) ---
        if not complete and adapter["id"].startswith("okx-"):
            oldest = weeks[0]["ts"] if weeks else int(time.time() * 1000)
            cursor = oldest
            fetched_any = False
            for _ in range(WEEKLY_BACKFILL_PAGES_PER_CYCLE):
                rows = okx_history_candles_page(inst_id, "1H", 100, cursor)
                if not rows:
                    complete = True
                    log("weekly %s: history exhausted, cache complete "
                        "(%d weeks)" % (symbol, len(weeks)))
                    break
                fetched_any = True
                old = parse_bars(rows)
                if not old:
                    break
                fill = [w for w in osc_mod.aggregate_utc_weeks(old)
                        if w["ts"] < oldest]
                if fill:
                    merged = {w["ts"]: w for w in fill + weeks}
                    weeks = [merged[k] for k in sorted(merged)]
                    oldest = weeks[0]["ts"]
                new_cursor = old[0]["ts"]
                if new_cursor >= cursor:
                    break
                cursor = new_cursor
                time.sleep(WEEKLY_BACKFILL_PAGE_SLEEP_SECS)
            if fetched_any and not complete:
                log("weekly %s: backfill in progress (%d weeks so far, "
                    "oldest %s)" % (symbol, len(weeks),
                                    iso_from_ts_ms(weeks[0]["ts"])))
        cache["weeks"] = weeks
        cache["complete"] = complete
        save_weekly_cache(base_dir, source_id, symbol, cache)
    except Exception as e:  # cache failure must never break the cycle
        log("WARN weekly %s: refresh failed (%s); using cached %d weeks, "
            "complete=%s" % (symbol, e, len(weeks), complete))
    return weeks, complete


# ---------------------------------------------------------------- synthesis

def aggregate_bars(source_bars, period_ms):
    """Aggregate ascending source bars into `period_ms` bars, aligned to UTC
    period boundaries. open=first open, high=max, low=min, close=last close,
    vol=sum, ts=first bar's ts. The leading partial group (fetch window cut
    it off) is dropped; the trailing partial group is the current unclosed
    bar and is kept."""
    groups = {}
    order = []
    for b in source_bars:
        key = (b["ts"] // period_ms) * period_ms
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(b)
    out = []
    for idx, key in enumerate(order):
        g = groups[key]
        is_first = (idx == 0)
        # a leading group with fewer bars than a full period is a cut-off
        # fragment, not a real bar -> drop it
        if is_first and len(g) * (source_bars[1]["ts"] - source_bars[0]["ts"]
                                  if len(source_bars) > 1 else period_ms) < period_ms:
            # only drop if the group is genuinely short AND it is not also
            # the only/current group
            if len(order) > 1:
                continue
        out.append({
            "ts": g[0]["ts"],
            "open": g[0]["open"],
            "high": max(x["high"] for x in g),
            "low": min(x["low"] for x in g),
            "close": g[-1]["close"],
            "vol": sum(x["vol"] for x in g),
        })
    return out


# ---------------------------------------------------------------- Fib core

def compute_fib(bars, tf, modes=None):
    """Swing state machine (lookback 50), faithful to wrun-fib-v26-final.txt
    lines 917-944 — the contract (§1) names wrun as the authority where its
    own text is ambiguous, and the repeated-confirmation case is exactly
    such a case:
    modes: {"live": bool, "confirmed": bool} — paused modes never win
    the chosen range (Liu 2026-12-05 pause feature); None -> both on.
    With one mode paused the chosen range is the other mode's; with both
    paused the chosen range is still computed (levels only) but the
    caller skips building any framework from it.
    - at bar i>=50, candidate j=i-50: high[j] > max(high[i-49..i]) -> state 0,
      low[j] < min(low[i-49..i]) -> state 1; high checked first (if/elif).
    - topRun/bottomRun are reset ONLY on a state TRANSITION (1->0 sets
      topRun=high[j], 0->1 sets bottomRun=low[j]). A confirmation arriving
      while already in that state does NOT reset the run — tested 2026-12-03:
      the literal "reset on every confirmation" reading gave a 4h top of
      2530.51 (a months-old high) that the indicator never shows, while the
      transition reading gives 1845.28, matching the indicator's run logic.
    - run extremes extend on every later bar (wrun: unconditional max/min).
    - ok iff BOTH a top transition and a bottom transition occurred inside
      this window (cold-start state unknown otherwise -> warming_up).
    swing_id = ts of the swing-point bar (j) of the latest transition.
    end_anchor_ts = ts of the later run-extreme bar (the indicator's
    fibEndAnchor, wrun-fib-v30-final.txt line 1140). Touch detection must
    use end_anchor_ts, NOT swing_id (see swing_state_from_bars).
    Returns dict with status ok|warming_up (+ levels)."""
    result = {"tf": tf, "status": "warming_up", "bars": len(bars)}
    if modes is None:
        modes = {"live": True, "confirmed": True}
    if len(bars) < MIN_BARS:
        result["reason"] = "only %d bars (< %d)" % (len(bars), MIN_BARS)
        return result
    L = LOOKBACK
    state = -1  # -1 unknown, 0 swing-high state, 1 swing-low state
    top_run = None
    bottom_run = None
    top_run_idx = -1
    bottom_run_idx = -1
    last_flip_ts = None      # ts of the swing-point bar (j) of latest transition
    last_flip_kind = None
    saw_top_flip = False
    saw_bottom_flip = False
    for i in range(len(bars)):
        h = bars[i]["high"]
        l = bars[i]["low"]
        if i >= L:
            j = i - L
            h_back = bars[j]["high"]
            l_back = bars[j]["low"]
            s_highest = max(b["high"] for b in bars[i - L + 1:i + 1])
            s_lowest = min(b["low"] for b in bars[i - L + 1:i + 1])
            new_state = state
            if h_back > s_highest:
                new_state = 0
            elif l_back < s_lowest:
                new_state = 1
            if new_state != state:
                if new_state == 0 and state == 1:
                    top_run = h_back
                    top_run_idx = j
                    last_flip_ts = bars[j]["ts"]
                    last_flip_kind = "top"
                    saw_top_flip = True
                elif new_state == 1 and state == 0:
                    bottom_run = l_back
                    bottom_run_idx = j
                    last_flip_ts = bars[j]["ts"]
                    last_flip_kind = "bottom"
                    saw_bottom_flip = True
                state = new_state
        # run extremes extend on every bar (wrun behaviour)
        if top_run is not None and h > top_run:
            top_run = h
            top_run_idx = i
        if bottom_run is not None and l < bottom_run:
            bottom_run = l
            bottom_run_idx = i
    # End anchor (indicator wrun-fib-v30-final.txt line 1140): the LATER
    # of the two run-extreme times. The indicator only counts touches on
    # bars AFTER this time (line 1178: tj <= fibEndAnchor breaks the
    # scan). Touch detection must use this, NOT the swing flip ts
    # (swing_id): the flip ts is an earlier cutoff and counted pre-anchor
    # touches the indicator excludes (OKX 15m 78.6%, Liu 2026-12-03).
    end_anchor_ts = None
    if top_run_idx >= 0 and bottom_run_idx >= 0:
        end_anchor_ts = max(bars[top_run_idx]["ts"],
                            bars[bottom_run_idx]["ts"])
    # ---- Live range (real-time, unconfirmed) — added 2026-12-05 ----
    # The confirmed range only switches on a 50-bar swing confirmation,
    # so price can touch a level of the NEW range before the new extreme
    # is confirmed (BTC 5m 2026-12-05: touched 78.6% @ 45381 at 13:20,
    # low 43039 not confirmed until 14:05; scanner was still on the old
    # range [46079, 41540] at 13:25 and missed the framework until
    # 14:10). The live range uses the current run extreme plus the
    # unconfirmed extreme of the ongoing retracement:
    #   state 0 (down from high): live_top = top_run,
    #     live_bottom = lowest low since top_run_idx.
    #   state 1 (up from low): live_bottom = bottom_run,
    #     live_top = top_run (NOT the highest high since the bottom —
    #     that is only a retracement high; see NOTE below).
    # The framework is detected on the live range so it appears at the
    # touch (13:25 scan), not at confirmation (14:10). Once confirmed,
    # the live range equals the confirmed range and the framework is
    # fixed (seamless). top/bottom below stay the CONFIRMED range (for
    # reference); levels / start / end / end_anchor use the live range.
    live_top = None
    live_bottom = None
    live_top_idx = -1
    live_bottom_idx = -1
    if state == 0 and top_run is not None and top_run_idx >= 0:
        live_top = top_run
        live_top_idx = top_run_idx
        for k in range(top_run_idx, len(bars)):
            if live_bottom is None or bars[k]["low"] < live_bottom:
                live_bottom = bars[k]["low"]
                live_bottom_idx = k
    elif state == 1 and bottom_run is not None and bottom_run_idx >= 0 and top_run is not None and top_run_idx >= 0:
        # NOTE (2026-12-05, fix to the first live-range draft): the live
        # top here must be top_run (the swing high), NOT the highest high
        # since the bottom. The highest high since the bottom is only a
        # retracement high — lower than the swing high — and using it
        # shrinks the range to [retracement_high, bottom], which flips
        # the framework when the state flips (BTC 5m 14:10: live range
        # became [45238, 43039] and the framework jumped 78.6% -> 50%,
        # breaking the "seamless after confirmation" requirement).
        # top_run already extends on every new high (h > top_run), so it
        # is the running max high; taking max() with the since-bottom
        # high is a no-op in practice but keeps the intent explicit.
        live_bottom = bottom_run
        live_bottom_idx = bottom_run_idx
        live_top = top_run
        live_top_idx = top_run_idx
        for k in range(bottom_run_idx, len(bars)):
            if bars[k]["high"] > live_top:
                live_top = bars[k]["high"]
                live_top_idx = k
    # Effective range for Fib levels / framework: live range if valid
    # (exists and span > 0), else the confirmed range. When the live
    # range equals the confirmed range the result is identical, so
    # behaviour is unchanged in that case.
    use_live = (live_top is not None and live_bottom is not None
                and live_top != live_bottom)
    if use_live:
        eff_top, eff_bottom = live_top, live_bottom
        eff_top_idx, eff_bottom_idx = live_top_idx, live_bottom_idx
    else:
        eff_top, eff_bottom = top_run, bottom_run
        eff_top_idx, eff_bottom_idx = top_run_idx, bottom_run_idx
    eff_end_anchor_ts = None
    if eff_top_idx >= 0 and eff_bottom_idx >= 0:
        eff_end_anchor_ts = max(bars[eff_top_idx]["ts"],
                                bars[eff_bottom_idx]["ts"])
    result.update({
        "top": top_run, "bottom": bottom_run,
        "top_run_index": top_run_idx, "bottom_run_index": bottom_run_idx,
        "end_anchor_ts": eff_end_anchor_ts,
        "swing_id": str(last_flip_ts) if last_flip_ts is not None else None,
        "last_flip_kind": last_flip_kind,
        "state": state,
        "live_top": live_top, "live_bottom": live_bottom,
        "live_top_index": live_top_idx,
        "live_bottom_index": live_bottom_idx,
        "live_range": bool(use_live),
    })
    if not (saw_top_flip and saw_bottom_flip):
        result["reason"] = ("missing flip in window: top=%s bottom=%s"
                            % (saw_top_flip, saw_bottom_flip))
        return result
    if top_run is None or bottom_run is None:
        result["reason"] = "top/bottom run not set"
        return result
    # ---- Choose the range for levels / framework (fallback logic) ----
    # 2026-12-05 fix (1w regression): the live range must NOT replace a
    # confirmed range that ALREADY has a framework. The live range is
    # only a fallback for when the confirmed range has NO framework yet
    # (price touched a level of the new, unconfirmed range — BTC 5m
    # 13:20). So: compute levels for BOTH ranges, check which one has a
    # framework touch (78.6%/61.8%/50% within tolerance, after its end
    # anchor); prefer the confirmed range if it has one, else the live
    # range if it has one, else the confirmed range (default). The chosen
    # range supplies top/bottom/start/end/levels/end_anchor consistently.
    def _levels_for(r_top, r_bottom, r_top_idx, r_bottom_idx):
        if r_top_idx <= r_bottom_idx:
            s_price, e_price = r_top, r_bottom
        else:
            s_price, e_price = r_bottom, r_top
        sp = e_price - s_price
        lvls = []
        for _name in LEVEL_NAMES:
            lvls.append({"name": _name,
                         "price": s_price + sp * LEVEL_FACTORS[_name]})
        _sorted = sorted(lv["price"] for lv in lvls)
        for lv in lvls:
            _p = lv["price"]
            _nb = [q for q in _sorted if q != _p]
            lv["tol"] = (min(abs(_p - q) for q in _nb) / 2.0
                         if _nb else 0.0)
        _anchor = None
        if r_top_idx >= 0 and r_bottom_idx >= 0:
            _anchor = max(bars[r_top_idx]["ts"], bars[r_bottom_idx]["ts"])
        return s_price, e_price, lvls, _anchor

    def _deepest_touch_info(lvls, anchor_ts):
        # (deepest_name, first_touch_ts) for 78.6%/61.8%/50% after anchor,
        # deepest-first; (None, None) if none touched. Mirrors the
        # deepest-first selection in swing_state_from_bars.
        if anchor_ts is None:
            return None, None
        _by = {lv["name"]: lv for lv in lvls}
        for _name in ("78.6%", "61.8%", "50%"):
            _lv = _by.get(_name)
            if _lv is None:
                continue
            _lo, _hi = _lv["price"] - _lv["tol"], _lv["price"] + _lv["tol"]
            for b in bars:
                if b["ts"] <= anchor_ts:
                    continue
                if b["low"] <= _hi and b["high"] >= _lo:
                    return _name, b["ts"]
        return None, None

    conf_anchor_ts = None
    if top_run_idx >= 0 and bottom_run_idx >= 0:
        conf_anchor_ts = max(bars[top_run_idx]["ts"],
                             bars[bottom_run_idx]["ts"])
    conf_start, conf_end, conf_levels, _ = _levels_for(
        top_run, bottom_run, top_run_idx, bottom_run_idx)
    live_start, live_end, live_levels, live_anchor_ts = _levels_for(
        eff_top, eff_bottom, eff_top_idx, eff_bottom_idx)
    # Choose by depth first, then by touch recency: the live range wins
    # only if its framework is DEEPER than the confirmed one (BTC 5m
    # 13:25: live 78.6% beats confirmed 61.8%), or if the confirmed one
    # has none. Same depth -> the later touch wins. This keeps 1w on the
    # confirmed range (live has no framework) while letting the timely
    # live framework surface on 5m.
    conf_deepest, conf_touch_ts = _deepest_touch_info(
        conf_levels, conf_anchor_ts)
    live_deepest, live_touch_ts = (None, None)
    if use_live:
        live_deepest, live_touch_ts = _deepest_touch_info(
            live_levels, live_anchor_ts)
    _rank = {"50%": 1, "61.8%": 2, "78.6%": 3}
    # Pause (Liu 2026-12-05): a paused mode never wins the chosen range —
    # its framework is treated as absent, so the choice falls through to
    # the other mode (or the confirmed default when neither has one).
    if not modes.get("live", True):
        live_deepest = None
    if not modes.get("confirmed", True):
        conf_deepest = None
    conf_rank = _rank.get(conf_deepest, 0)
    live_rank = _rank.get(live_deepest, 0)
    use_live_levels = False
    if live_deepest is not None and (
            conf_deepest is None or live_rank > conf_rank
            or (live_rank == conf_rank and live_touch_ts is not None
                and conf_touch_ts is not None
                and live_touch_ts > conf_touch_ts)):
        use_live_levels = True
    if use_live_levels:
        start_price, end_price = live_start, live_end
        levels = live_levels
        end_anchor_ts = live_anchor_ts
        chosen_top, chosen_bottom = eff_top, eff_bottom
        chosen_top_idx, chosen_bottom_idx = eff_top_idx, eff_bottom_idx
    else:
        start_price, end_price = conf_start, conf_end
        levels = conf_levels
        end_anchor_ts = conf_anchor_ts
        chosen_top, chosen_bottom = top_run, bottom_run
        chosen_top_idx, chosen_bottom_idx = top_run_idx, bottom_run_idx
    # midpoint tolerance: half distance to nearest neighbouring level price
    # (already set by _levels_for; kept here only as a no-op guard)
    prices_sorted = sorted(lv["price"] for lv in levels)
    for lv in levels:
        p = lv["price"]
        neighbours = [q for q in prices_sorted if q != p]
        if "tol" not in lv:
            lv["tol"] = min(abs(p - q) for q in neighbours) / 2.0 if neighbours else 0.0
    # Expected rebound profit % for the three focus levels (Liu 2026-12-03):
    #   MAX = to the final boundary 23.6% (largest space, same for all three)
    #   MIN = to the first rebound target (78.6%->50%, 61.8%->38.2%,
    #         50%->23.6%, so for 50% min == max).
    # Profit % = |target price - level price| / level price (entry at the
    # level). Reverse convention already applied above; do NOT "correct".
    # Profit % for BOTH ranges' levels (Liu 2026-12-05 mode toggle):
    # the dashboard can switch between confirmed and live frameworks,
    # so each range's levels need their own fixed profit values.
    # `levels` (chosen) is one of conf_levels/live_levels by reference,
    # so this covers it too.
    for _lvls in (conf_levels, live_levels):
        _pb = {lv["name"]: lv["price"] for lv in _lvls}
        _p236 = _pb["23.6%"]
        for lv in _lvls:
            if lv["name"] in FOCUS_LEVELS:
                lv["profit_max_pct"] = (abs(_p236 - lv["price"]) / lv["price"]
                                        if lv["price"] else 0.0)
                first = FIRST_TARGET[lv["name"]]
                lv["profit_min_pct"] = (abs(_pb[first] - lv["price"])
                                        / lv["price"] if first and lv["price"]
                                        else None)
    result.update({
        "status": "ok",
        "top": chosen_top, "bottom": chosen_bottom,
        "top_run_index": chosen_top_idx,
        "bottom_run_index": chosen_bottom_idx,
        "end_anchor_ts": end_anchor_ts,
        "start_price": start_price, "end_price": end_price,
        "levels": levels,
        "price": bars[-1]["close"],
        "price_time": iso_from_ts_ms(bars[-1]["ts"]),
        # Mode toggle (Liu 2026-12-05): both ranges' frameworks.
        # `levels`/`top`/`bottom` above stay the CHOSEN range (live
        # preference, unchanged); the per-mode fields let the dashboard
        # switch without refetching.
        "levels_confirmed": conf_levels,
        "levels_live": live_levels,
        "top_confirmed": top_run, "bottom_confirmed": bottom_run,
        "top_live": eff_top, "bottom_live": eff_bottom,
        "start_confirmed": conf_start, "end_confirmed": conf_end,
        "start_live": live_start, "end_live": live_end,
        "end_anchor_confirmed": conf_anchor_ts,
        "end_anchor_live": live_anchor_ts,
    })
    return result


def detect_touches(fib):
    """Return list of level names whose midpoint-tolerance band holds the price."""
    if fib.get("status") != "ok":
        return []
    price = fib["price"]
    return [lv["name"] for lv in fib["levels"]
            if abs(price - lv["price"]) <= lv["tol"]]


# ---------------------------------------------------------------- swing opportunities (sequential-touch logic)
# Liu 2026-12-03: touches within one swing are SEQUENTIAL. Price touches a
# deep level first (the opportunity), then rebounds through shallower levels.
# A shallower touch during the rebound is REALIZATION, not a new opportunity.
# Per (symbol, tf, swing) track ONE active opportunity: the DEEPEST label
# touched so far. Only a touch of a DEEPER label is a new opportunity.

def level_band(level):
    """(lo, hi) midpoint-tolerance band for a level dict."""
    return (level["price"] - level["tol"], level["price"] + level["tol"])


def bar_touched_levels(bar, levels):
    """Level names whose tolerance band intersects bar [low, high].
    Returned deepest-first (levels are stored deepest-first)."""
    lo_b, hi_b = bar["low"], bar["high"]
    out = []
    for lv in levels:
        lo, hi = level_band(lv)
        if lo_b <= hi and hi_b >= lo:
            out.append(lv["name"])
    return out


def swing_state_from_bars(bars, fib, base_dir=None):
    """Reconstruct swing opportunity state from bar history.

    bars: ascending bars used for the Fib computation. fib: compute_fib
    result (status ok). Only bars STRICTLY AFTER the end anchor
    (fib["end_anchor_ts"], the later run-extreme time, per the indicator
    wrun-fib-v30-final.txt lines 1140/1178) belong to the retracement;
    earlier bars are structure formation, not retracement touches. The
    swing flip ts (swing_id) is a different, earlier cutoff and must NOT
    be used here -- it counted pre-anchor touches the indicator excludes
    (OKX 15m 78.6%, Liu 2026-12-03).
    Simulates the sequential-touch state machine over the bars in time
    order: the deepest label touched so far is the active opportunity; a
    shallower touch after the deepest is realization (farthest level
    reached toward 23.6%); a same-level touch is a retest (no change).
    Touch price for a backfilled deepest touch = the level price (the exact
    intra-bar touch price is unknowable); touch time = first bar ts that
    intersected the deepest level's band.

    CURRENT-LEG RULE (Liu 2026-12-03 reconstruction fix): the price returns
    to the deepest level many times, starting a NEW rebound leg each time.
    farthest/realized must reflect ONLY the current leg -- the rebound since
    the LAST touch of the deepest level. A level reached in an earlier leg
    (before the latest return to the deepest level) does NOT count toward
    farthest/realized. So this is two passes: (1) find the deepest level
    and the LAST time it was touched (leg start); (2) measure farthest
    from the leg-start bar onward (band intersection, same as a touch).
    Returns dict or None if no level was touched in the swing yet.
    """
    if fib.get("status") != "ok":
        return None
    swing_id = fib.get("swing_id")
    if swing_id is None:
        return None
    try:
        flip_ts = int(swing_id)
    except (ValueError, TypeError):
        return None
    # Touch cutoff: the indicator's end anchor (see docstring). Strictly
    # after it (tj <= fibEndAnchor breaks the indicator's scan). Fall
    # back to flip_ts only if end_anchor_ts is missing (defensive;
    # status ok always carries it).
    end_anchor_ts = fib.get("end_anchor_ts")
    if end_anchor_ts is not None:
        cutoff_ts = int(end_anchor_ts)
        cutoff_strict = True
    else:
        if base_dir is not None:
            log_line(base_dir, "WARN %s end_anchor_ts missing; falling "
                     "back to flip_ts for touch cutoff" % fib.get("tf", "?"))
        cutoff_ts = flip_ts
        cutoff_strict = False
    levels = fib["levels"]
    price_by_name = {lv["name"]: lv["price"] for lv in levels}
    p236 = price_by_name.get("23.6%")
    # Pass 1: deepest level (first touch time) + last touch time per level.
    deepest_rank = 0
    deepest_name = None
    deepest_touch_price = None
    deepest_touch_time = None
    deepest_touch_ts = None
    last_touch_ts = {}
    for bar in bars:
        if bar["ts"] < cutoff_ts or (cutoff_strict
                                     and bar["ts"] == cutoff_ts):
            continue
        touched = bar_touched_levels(bar, levels)
        if not touched:
            continue
        for lv in touched:
            last_touch_ts[lv] = bar["ts"]
        bar_deepest = touched[0]
        bar_deepest_rank = DEPTH_RANK[bar_deepest]
        if bar_deepest_rank > deepest_rank:
            deepest_rank = bar_deepest_rank
            deepest_name = bar_deepest
            deepest_touch_price = price_by_name[bar_deepest]
            deepest_touch_time = iso_from_ts_ms(bar["ts"])
            deepest_touch_ts = bar["ts"]
    if deepest_name is None:
        return None
    # FRAMEWORK LEVELS RULE (Liu 2026-12-03 13:55: "38.2%是不是不算?" --
    # YES, 38.2% does NOT count; my earlier "38.2% counts" answer was
    # wrong). The indicator source wrun-fib-v30-final.txt lines 1168-1224
    # is the authority and is unambiguous: tolerances are computed ONLY
    # for tol786/tol618/tol50 (no tol382/tol236), touch detection ONLY
    # checks touched786/touched618/touched50 (no touched382/touched236),
    # and deepest-first selection ONLY considers those three (78.6% ->
    # 61.8% -> 50%); if none is touched fibReachFound stays false and NO
    # rectangle is drawn. 38.2% appears ONLY as a rebound TARGET
    # (fibReachDst: 78.6% -> 50%/38.2%, 61.8% -> 38.2%), and 23.6% is
    # the rectangle's far edge, not a source. So ONLY 78.6%/61.8%/50%
    # can be the framework level. This supersedes the 13:50 narrow
    # "deepest == 23.6%" degenerate-rectangle check (BTC 1d: deepest
    # 23.6% = 62716.73, rectangle [23.6%, 23.6%] a single point) --
    # generalized: deepest 38.2% or 23.6% -> NO framework. General rule
    # for every coin/timeframe, not a BTC 1d special case. Return None
    # so the dashboard shows 暂无框架.
    if deepest_name not in ("78.6%", "61.8%", "50%"):
        return None
    # Framework touch count (Liu 2026-12-03 13:30 CORRECTION -- count BARS,
    # not visits: \"按照完整K线根数算\" (12:37) and his ETH 1w evidence
    # (13:30, OpenMarket chart): ETH 1w framework is 78.6% = 1841.60
    # (NOT 61.8% = 2437.27 -- that was my error; both levels happen to
    # have 11 bars, but the framework line is 78.6%), touched by 11
    # weekly bars after the end anchor (2026-02-02, 02-23, 06-01, 06-15,
    # 07-13, 07-20, 07-27, 08-03, 11-09, 11-16, 11-23); Liu says
    # \"不止6次\" -- 11 bars fits, the visit count (6) does not. A bar
    # counts ONLY if its raw [low, high] actually contains the EXACT
    # framework line price (low <= line_price <= high). No tolerance
    # expansion for the touch itself (Liu 13:19: \"不是，碰到那条线才算
    # 啊\"). Each bar counts separately, even consecutive ones -- NO
    # grouping into visits (the distinct-visit counting was wrong and is
    # removed). Only bars strictly after the end anchor count. The last
    # bar IS counted even though it is still forming (Liu 2026-12-03
    # 13:44: "btc1周那根可以算上，虽然没收线，但是，就算它收线的时候，
    # 也一样是会算上的"): a bar's [low, high] only expands before close,
    # so once it touches the line it cannot un-touch -- it will count
    # when it closes anyway. This closes the BTC 1w gap: 61.8% =
    # 57739.49 is touched by 3 bars (Nov 16, Nov 23, Nov 30 forming),
    # matching Liu's "almost 3". The
    # rectangle start (first bar within the tolerance band) is a separate
    # concept -- tolerance IS used there (Liu 13:12), but NOT for counting
    # touches. Verified 2026-12-03: ETH 1w 78.6% = 11 bars; BTC 1w
    # 61.8% = 3 bars (incl. forming); BTC 15m 78.6% = 1 bar at the time
    # Liu said \"15分才碰了1次\" (12:45; the 13:00 bar was still forming
    # then, and it counts now that it has closed).
    deepest_level = [lv for lv in levels if lv["name"] == deepest_name][0]
    fw_price = deepest_level["price"]
    framework_touch_count = 0
    for bar in bars:
        if bar["ts"] < cutoff_ts or (cutoff_strict
                                     and bar["ts"] == cutoff_ts):
            continue
        if bar["low"] <= fw_price <= bar["high"]:
            framework_touch_count += 1
    # Current rebound leg starts at the LAST touch of the deepest level:
    # a return to the deepest level ends the previous leg and starts a new
    # one, so earlier legs' maxima must not count toward farthest.
    leg_start_ts = last_touch_ts.get(deepest_name)
    # Pass 2: farthest (shallowest) level touched in the current leg only.
    farthest_rank = deepest_rank
    farthest_name = deepest_name
    for bar in bars:
        if bar["ts"] < leg_start_ts:
            continue
        # End-anchor cutoff (redundant by construction: leg_start_ts is a
        # post-anchor touch time, but explicit so both passes use it).
        if bar["ts"] < cutoff_ts or (cutoff_strict
                                     and bar["ts"] == cutoff_ts):
            continue
        touched = bar_touched_levels(bar, levels)
        if not touched:
            continue
        bar_shallowest = touched[-1]
        bar_shallowest_rank = DEPTH_RANK[bar_shallowest]
        if bar_shallowest_rank < farthest_rank:
            farthest_rank = bar_shallowest_rank
            farthest_name = bar_shallowest
    farthest_price = price_by_name[farthest_name]
    if p236 is None or deepest_touch_price is None:
        realized = 0.0
    elif p236 == deepest_touch_price:
        realized = 1.0
    else:
        realized = (farthest_price - deepest_touch_price) / (p236 - deepest_touch_price)
        realized = max(0.0, min(1.0, realized))
    # Movement description (Liu 2026-12-03 12:50, for dashboard display):
    # "从 {deepest} 出发，{最高/最低}到 {farthest}，现价在 {nearest} 附近".
    # Direction compares farthest vs deepest level prices; if the price
    # has not left the deepest level yet, "还没离开" replaces the 到-clause.
    # Nearest level = Fib level whose price is closest to the current price.
    # Touch count is NOT included.
    current_price = fib.get("price")
    if current_price is not None:
        nearest_level = min(
            levels, key=lambda lv: abs(lv["price"] - current_price))["name"]
    else:
        nearest_level = deepest_name
    if farthest_price > deepest_touch_price:
        move_clause = "最高到 %s" % farthest_name
    elif farthest_price < deepest_touch_price:
        move_clause = "最低到 %s" % farthest_name
    else:
        move_clause = "还没离开"
    movement_desc = ("从 %s 出发，%s，现价在 %s 附近"
                     % (deepest_name, move_clause, nearest_level))
    # Price path for the dashboard chart (Liu 2026-12-03 14:13, approved
    # demo fib-path-demo.html -- the vertical ladder demo was rejected:
    # "我什么都没看懂啊" -- he wants the JOURNEY: where it starts, to
    # which point, from where it reverses, to where it is now). Close-price
    # series from the framework start (first touch of the deepest level,
    # = rectangle left edge) to the latest bar, forming bar included.
    # Capped at 120 points, downsampled evenly, first and last kept.
    # Only written when a framework exists (this function returns None
    # otherwise). Dashboard draws the polyline from it.
    path_bars = [b for b in bars if b["ts"] >= deepest_touch_ts]
    if len(path_bars) > 120:
        n_path = len(path_bars)
        path_idx = sorted({round(i * (n_path - 1) / 119)
                           for i in range(120)})
        path_bars = [path_bars[i] for i in path_idx]
    path = [[b["ts"], round(b["close"], 2)] for b in path_bars]
    return {
        "deepest_level": deepest_name,
        "deepest_touch_price": deepest_touch_price,
        "deepest_touch_time": deepest_touch_time,
        "deepest_level_price": price_by_name[deepest_name],
        "framework_touched": framework_touch_count > 0,
        "framework_touch_count": framework_touch_count,
        "farthest_level": farthest_name,
        "farthest_level_price": farthest_price,
        "movement_desc": movement_desc,
        "path": path,
        "realized_pct": realized,
        "realization": ("fresh" if realized < REALIZED_FRESH_MAX else
                        ("partial" if realized < REALIZED_ALMOST_MIN else "almost")),
        "status": "completed" if realized >= 1.0 else "active",
        "max_target": p236,
        "leg_start_time": (iso_from_ts_ms(leg_start_ts)
                           if leg_start_ts else None),
    }


def _mode_swing(bars, fib_mode, base_dir, generated_at):
    """Display-only framework for one mode (confirmed or live).

    Reuses swing_state_from_bars on a mode-specific fib dict (that
    mode's levels + end anchor), then builds the same display fields
    as the chosen swing record (deepest level, profit %, path, ...).
    No alert state, no osc row — alerts keep using the CHOSEN
    framework (live preference) and osc is mode-independent.
    Returns None when the mode's range has no framework.
    """
    recon = swing_state_from_bars(bars, fib_mode, base_dir)
    if recon is None:
        return None
    levels = fib_mode["levels"]
    lvl_price = {lv["name"]: lv["price"] for lv in levels}
    p236 = lvl_price.get("23.6%")
    deepest = recon["deepest_level"]
    touched_now = detect_touches(fib_mode)
    if deepest in touched_now:
        touch_price = fib_mode.get("price")
        touch_time = generated_at
    else:
        touch_price = recon["deepest_touch_price"]
        touch_time = recon["deepest_touch_time"]
    min_target_name = FIRST_TARGET.get(deepest)
    min_target = lvl_price.get(min_target_name) if min_target_name else None
    deepest_lv = next((lv for lv in levels if lv["name"] == deepest), None)
    if deepest_lv is not None and deepest_lv.get("profit_max_pct") is not None:
        profit_max = deepest_lv["profit_max_pct"]
        profit_min = deepest_lv["profit_min_pct"]
    else:
        dl_price = lvl_price[deepest]
        profit_max = (abs(p236 - dl_price) / dl_price if dl_price else 0.0)
        profit_min = (abs(min_target - dl_price) / dl_price
                      if min_target is not None and dl_price else None)
    return {
        "deepest_level": deepest,
        "deepest_touch_price": touch_price,
        "deepest_touch_time": touch_time,
        "deepest_level_price": lvl_price[deepest],
        "framework_touched": recon["framework_touched"],
        "framework_touch_count": recon["framework_touch_count"],
        "farthest_level": recon["farthest_level"],
        "farthest_level_price": recon["farthest_level_price"],
        "movement_desc": recon["movement_desc"],
        "path": recon["path"],
        "max_target": p236,
        "min_target": min_target,
        "min_target_level": min_target_name,
        "current_price": fib_mode.get("price"),
        "profit_max_pct": profit_max,
        "profit_min_pct": profit_min,
    }


def realization_pct(deepest_touch_price, farthest_level_price, p236):
    """Fraction of the move deepest-touch-price -> 23.6% price already
    covered by reaching farthest_level_price. Clamped to [0, 1]."""
    if deepest_touch_price is None or p236 is None:
        return 0.0
    if p236 == deepest_touch_price:
        return 1.0
    r = (farthest_level_price - deepest_touch_price) / (p236 - deepest_touch_price)
    return max(0.0, min(1.0, r))


def realization_band(realized):
    """fresh <25%, partial 25-80%, almost >=80% (Liu: almost = mostly done,
    NOT a fresh entry)."""
    return ("fresh" if realized < REALIZED_FRESH_MAX else
            ("partial" if realized < REALIZED_ALMOST_MIN else "almost"))


# ---------------------------------------------------------------- cycle

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def compute_judgment(timeframes):
    """Per-coin comprehensive judgment (Liu 2026-12-04).
    Three lines only, rendered at the top of the coin's section:
      上升趋势框架：N 个（tf, ...）
      下降趋势框架：N 个（tf, ...）
      综合趋势：大周期<下降/上升>，小周期<上升/下降>。
    A framework's trend is the direction it displays: from its framework
    level price to its max target (23.6%). Only 78.6% / 61.8% / 50% can
    be a framework level. Large = 15m and above; small = 5m (the scalp
    timeframe). Large trend = majority of large frameworks; small trend =
    the 5m framework's trend. Returns None when no framework is shown.
    """
    order = [t[0] for t in TIMEFRAMES]
    fw = []
    for tf_e in timeframes:
        sw = tf_e.get("swing") or {}
        dl = sw.get("deepest_level")
        if dl not in ("78.6%", "61.8%", "50%"):
            continue
        lv = sw.get("deepest_level_price")
        mt = sw.get("max_target")
        if lv is None or mt is None:
            continue
        trend = "up" if mt > lv else ("down" if mt < lv else None)
        if trend is None:
            continue
        fw.append((tf_e.get("tf"), trend))
    if not fw:
        return None
    fw.sort(key=lambda x: order.index(x[0]) if x[0] in order else 99)
    up_tfs = [t for t, tr in fw if tr == "up"]
    down_tfs = [t for t, tr in fw if tr == "down"]
    large = [(t, tr) for t, tr in fw if t != "5m"]
    small = [(t, tr) for t, tr in fw if t == "5m"]
    large_trend = None
    if large:
        n_up = sum(1 for _, tr in large if tr == "up")
        n_down = len(large) - n_up
        large_trend = "up" if n_up > n_down else ("down" if n_down > n_up else None)
    small_trend = small[0][1] if small else None
    return {
        "up_count": len(up_tfs),
        "up_tfs": up_tfs,
        "down_count": len(down_tfs),
        "down_tfs": down_tfs,
        "large_trend": large_trend,
        "small_trend": small_trend,
    }


def run_cycle(base_dir, dry_run=False, log=True):
    started = time.time()
    gen_dt = datetime.now(CST)
    generated_at = gen_dt.isoformat(timespec="seconds")
    next_dt = gen_dt + timedelta(seconds=POLL_INTERVAL_SECS)

    def emit(msg):
        if log:
            if dry_run:
                print("%s %s" % (now_iso(), msg), flush=True)
            else:
                log_line(base_dir, msg)

    # Active data source (Liu 2026-12-03 15:07): read fresh every cycle
    # from datasource.json (the dashboard's set-source action writes it).
    source_id = load_datasource(base_dir)
    adapter = get_adapter(source_id)
    # Framework modes enabled this cycle (Liu 2026-12-05 pause feature):
    # modes.json, written by the dashboard's pause checkboxes via the
    # setmodes action. A paused mode is not computed at all.
    modes = load_modes(base_dir)

    # Per-source watchlist (Liu 2026-12-04): this cycle scans ONLY the
    # active source's symbols. An empty list means an empty board for
    # this source — never fall back to another source's symbols.
    watchlist_path = os.path.join(base_dir, "watchlist.json")
    watchlist = load_json(watchlist_path, None)
    migrated = migrate_watchlist(watchlist)
    if migrated is None:
        migrated = default_watchlist()
        if not dry_run:
            atomic_write(watchlist_path,
                         json.dumps({**migrated, "updated_at": generated_at},
                                    ensure_ascii=False, indent=2))
            emit("watchlist.json missing/empty; created default [ETH] "
                 "(crypto sources)")
    elif not (isinstance(watchlist, dict)
              and isinstance(watchlist.get("sources"), dict)):
        # Old format (flat list or {"symbols": [...]}): persist the
        # per-source migration once so the file converges.
        if not dry_run:
            atomic_write(watchlist_path,
                         json.dumps({**migrated, "updated_at": generated_at},
                                    ensure_ascii=False, indent=2))
            emit("watchlist.json migrated to per-source format")
    symbols_raw = migrated["sources"].get(source_id, [])
    state_path = os.path.join(base_dir, "state.json")
    state = load_json(state_path, {}) if not dry_run else load_json(state_path, {})
    reported = state.get("reported", {}) if isinstance(state, dict) else {}
    swings_state = state.get("swings", {}) if isinstance(state, dict) else {}
    # Per-swing opportunity records (sequential-touch logic, Liu 2026-12-03):
    # keyed by "{symbol}|{tf}", ONE active opportunity per swing (the
    # DEEPEST label touched). Rebound crossings are realization, not entries.
    swing_opps = state.get("swing_opps", {}) if isinstance(state, dict) else {}
    if not isinstance(swing_opps, dict):
        swing_opps = {}
    # A source switch is a different data regime (different prices and
    # swing_ids) -> treat as a cold start for alerts: drop persisted
    # swing records so old touches backfill and NEVER alert on the new
    # source. Reuses the existing cold-start path (persisted is None).
    # `reported` keys carry the old regime's swing_ids and simply never
    # match the new ones; they are harmless and kept.
    prev_source = state.get("datasource") if isinstance(state, dict) else None
    if prev_source is not None and prev_source != source_id:
        emit("datasource changed %s -> %s; resetting swing_opps "
             "(cold start, backfill only)" % (prev_source, source_id))
        swing_opps = {}

    new_opps = []
    symbols_out = []
    last_error = None
    osc_time = [0.0]   # seconds spent computing osc statuses this cycle
    osc_count = [0]    # framework timeframes that got a status row
    rk_time = [0.0]    # seconds spent computing radius_keltner snapshots
    rk_count = [0]     # timeframes that got a radius_keltner snapshot
    # cache native bars per symbol so 45m/3h reuse 15m/1H fetches
    for raw_symbol in symbols_raw:
        symbol, inst_id = normalize_symbol(raw_symbol, adapter)
        sym_entry = {"symbol": symbol, "instId": inst_id, "status": "ok",
                     "source": source_id,
                     "exchange": adapter["exchange"],
                     "instrument_type": adapter["instrument_type"],
                     "price": None, "price_time": generated_at,
                     "timeframes": []}
        # UTC-week cache for the 1w oscillator status (one refresh per
        # symbol per cycle: 1 extra 1h fetch when warm, plus backfill
        # pages while incomplete). Dry-run reads the cache read-only and
        # writes nothing. A refresh failure never breaks the cycle.
        weekly_weeks, weekly_complete = [], False
        try:
            if dry_run:
                _c = load_weekly_cache(base_dir, source_id, symbol)
                if _c is not None:
                    weekly_weeks = _c.get("weeks") or []
                    weekly_complete = bool(_c.get("complete"))
            else:
                weekly_weeks, weekly_complete = refresh_weekly_cache(
                    base_dir, adapter, symbol, inst_id, source_id, emit)
        except Exception as e:
            emit("WARN weekly %s: %s" % (symbol, e))
        native_cache = {}
        try:
            for tf, native_bar, period_ms, src_tf in TIMEFRAMES:
                tf_entry = {"tf": tf, "status": "error", "updated_at": generated_at}
                try:
                    if src_tf is not None:
                        if src_tf not in native_cache:
                            src_bar = NATIVE_BAR[src_tf]
                            # Deep fetch for synthesis: 900 source bars
                            # -> 300 synthesized bars (both flips in-window).
                            native_cache[src_tf] = adapter["fetch_bars"](
                                inst_id, src_bar,
                                target_count=SYNTH_SOURCE_FETCH)
                        bars = aggregate_bars(native_cache[src_tf], period_ms)
                    else:
                        if tf not in native_cache:
                            if tf in SYNTH_SOURCE.values():
                                # Synthesis source: fetch deep, but compute
                                # its OWN Fib on the last 360 bars only
                                # (unchanged window -> no re-alerts).
                                native_cache[tf] = adapter["fetch_bars"](
                                    inst_id, native_bar,
                                    target_count=SYNTH_SOURCE_FETCH)
                            else:
                                native_cache[tf] = adapter["fetch_bars"](
                                    inst_id, native_bar,
                                    target_count=OSC_WINDOW)
                        if tf in SYNTH_SOURCE.values():
                            bars = native_cache[tf][-SYNTH_SOURCE_WINDOW:]
                        else:
                            bars = native_cache[tf]
                    # Fib keeps its 300-bar window (frameworks unchanged);
                    # the osc below uses the full fetched history.
                    fib = compute_fib(bars[-FIB_WINDOW:], tf, modes)
                    tf_entry["bars"] = len(bars)
                    # ---- 白线+月湾 snapshot (Liu 2026-12-04, v4 demo
                    # approved '算是可以') ----
                    # Keltner basis (white line) + Radius band (moon bay)
                    # for EVERY timeframe, framework or not. Uses the same
                    # bars as the Fib — no extra network, no new dependency.
                    # A failure here only drops this TF's snapshot.
                    # rk_mod is None when radius_keltner.py is missing
                    # (old update.sh) — then snapshots are skipped, never
                    # a crash.
                    try:
                        if rk_mod is not None:
                            _rk0 = time.time()
                            _rk = rk_mod.compute_radius_keltner(bars)
                            if _rk is not None:
                                tf_entry["radius_keltner"] = _rk
                                rk_count[0] += 1
                            rk_time[0] += time.time() - _rk0
                    except Exception as e:
                        emit("WARN rk %s %s: %s" % (symbol, tf, e))
                    if fib["status"] == "ok":
                        touched = detect_touches(fib)
                        tf_entry.update({
                            "status": "ok",
                            "top": fib["top"], "bottom": fib["bottom"],
                            "start_price": fib["start_price"],
                            "end_price": fib["end_price"],
                            "levels": fib["levels"],
                            "touched": touched,
                            "swing_id": fib["swing_id"],
                            "updated_at": generated_at,
                        })
                        if tf == "5m":
                            sym_entry["price"] = fib["price"]
                            sym_entry["price_time"] = fib["price_time"]
                        # ---- sequential-touch swing opportunity (Liu 2026-12-03) ----
                        # ONE active opportunity per (symbol, tf, swing): the
                        # DEEPEST label touched so far. A shallower touch is
                        # REALIZATION, not a new opportunity. Only a DEEPER
                        # touch alerts. Reconstruct from bar history so
                        # touches from before the scanner started are
                        # recovered (backfilled, not re-alerted).
                        swing_key = "%s|%s" % (symbol, tf)
                        persisted = swing_opps.get(swing_key)
                        # Pause (Liu 2026-12-05): with BOTH modes paused
                        # there is no chosen framework at all — skip the
                        # reconstruction (and its alerts) for this tf.
                        recon = (swing_state_from_bars(bars, fib, base_dir)
                                 if (modes.get("live", True)
                                     or modes.get("confirmed", True))
                                 else None)
                        swing_rec = None
                        if recon is not None:
                            lvl_price = {l["name"]: l["price"]
                                         for l in fib["levels"]}
                            p236 = lvl_price["23.6%"]
                            deepest = recon["deepest_level"]
                            d_rank = DEPTH_RANK[deepest]
                            # Touch price/time: live if the current price is
                            # touching the deepest level right now, else the
                            # backfilled values from reconstruction.
                            if deepest in touched:
                                touch_price = fib["price"]
                                touch_time = generated_at
                            else:
                                touch_price = recon["deepest_touch_price"]
                                touch_time = recon["deepest_touch_time"]
                            # Prefer a previously recorded live touch price for
                            # this exact level+swing (migration accuracy).
                            old_key = "%s|%s|%s|%s" % (symbol, tf, deepest,
                                                      fib["swing_id"])
                            if (old_key in reported
                                    and isinstance(reported[old_key], dict)):
                                prev = reported[old_key]
                                if prev.get("price"):
                                    touch_price = prev["price"]
                                if prev.get("time"):
                                    touch_time = prev["time"]
                            farthest = recon["farthest_level"]
                            farthest_price = lvl_price[farthest]
                            realized = realization_pct(touch_price,
                                                       farthest_price, p236)
                            # Profit space FIXED to the framework line (Liu
                            # 2026-12-03 14:38): the space is a property of
                            # the framework, used to judge whether it is
                            # worth acting on — it must NOT move with the
                            # current price. Max = deepest level -> 23.6%;
                            # min = deepest level -> FIRST_TARGET[deepest]
                            # (78.6%->50%, 61.8%->38.2%, 50%->23.6%),
                            # fixed, no switching, no chain fallback. These
                            # are the per-level values compute_fib already
                            # wrote into fib["levels"].
                            current_price = fib["price"]
                            min_target_name = FIRST_TARGET.get(deepest)
                            min_target = (lvl_price.get(min_target_name)
                                          if min_target_name else None)
                            deepest_lv = next(
                                (l for l in fib["levels"]
                                 if l["name"] == deepest), None)
                            if (deepest_lv is not None
                                    and deepest_lv.get("profit_max_pct")
                                    is not None):
                                profit_max = deepest_lv["profit_max_pct"]
                                profit_min = deepest_lv["profit_min_pct"]
                            else:
                                # Fallback (deepest not a focus level):
                                # same fixed formula from the line price.
                                dl_price = lvl_price[deepest]
                                profit_max = (abs(p236 - dl_price) / dl_price
                                              if dl_price else 0.0)
                                profit_min = (
                                    abs(min_target - dl_price) / dl_price
                                    if min_target is not None and dl_price
                                    else None)
                            # Opportunity? (Liu 2026-12-03): a focus level
                            # touched AND realization < 80% (still meaningful
                            # space). No focus touch, or >=80% realized, is
                            # NOT an opportunity.
                            has_opportunity = (
                                deepest in FOCUS_LEVELS
                                and realized < REALIZED_ALMOST_MIN)
                            is_cold_start = persisted is None
                            is_new_swing = (
                                persisted is not None
                                and persisted.get("swing_id") != fib["swing_id"])
                            if is_cold_start:
                                # No persisted record for this tf at all:
                                # backfill only, NEVER alert old touches.
                                base_alerted = None
                                first_seen = generated_at
                            elif is_new_swing:
                                # Fresh Fib range; alerted rank resets to 0
                                # (nothing alerted yet in this swing).
                                base_alerted = 0
                                first_seen = generated_at
                            else:
                                base_alerted = persisted.get(
                                    "alerted_deepest_rank", 0)
                                first_seen = persisted.get("first_seen",
                                                           generated_at)
                            # Snapshot swing record (Liu 2026-12-03 10:50):
                            # display carries ONLY the framework (deepest
                            # level) + profit % — opportunity/realization
                            # judgments were removed pending re-deliberation.
                            # realized/has_opportunity are still computed
                            # above (alert gating) but not written out.
                            swing_rec = {
                                "symbol": symbol, "tf": tf,
                                "swing_id": fib["swing_id"],
                                "deepest_level": deepest,
                                "deepest_touch_price": touch_price,
                                "deepest_touch_time": touch_time,
                                "deepest_level_price": lvl_price[deepest],
                                "framework_touched": recon["framework_touched"],
                                "framework_touch_count": recon["framework_touch_count"],
                                "farthest_level": farthest,
                                "farthest_level_price": farthest_price,
                                "movement_desc": recon["movement_desc"],
                                "path": recon["path"],
                                "max_target": p236,
                                "min_target": min_target,
                                "min_target_level": min_target_name,
                                "current_price": current_price,
                                "profit_max_pct": profit_max,
                                "profit_min_pct": profit_min,
                                "backfilled": bool(is_cold_start),
                                "alerted_deepest_rank": d_rank,
                                "first_seen": first_seen,
                                "last_updated": generated_at,
                            }
                            # ---- oscillator/RSI status row (Liu 2026-12-03
                            # 17:14 approved the v4 demo) ----
                            # Display only, on framework cards: 震荡波 | RSI
                            # 均线 | 资金流. No reversal, no divergence.
                            # Never alerts; never touches the Fib or alert
                            # logic above. 1w uses the cached UTC weeks
                            # (full history, complete cache only — truncated
                            # history gives wrong values); other TFs use the
                            # last OSC_WINDOW bars of the Fib window (v4
                            # demo parity). A failure here only drops this
                            # cycle's row for this timeframe.
                            # 2026-12-04: 1w osc row was missing on
                            # non-OKX sources (e.g. Binance) because the
                            # weekly cache is OKX-only. Binance native 1w
                            # bars are UTC-aligned (Monday 00:00 UTC),
                            # unlike OKX's (Beijing time), so non-OKX
                            # sources use their native 1w bars directly.
                            # OKX still requires the complete weekly cache.
                            try:
                                _ot0 = time.time()
                                if tf == "1w":
                                    if weekly_complete and weekly_weeks:
                                        _bars = weekly_weeks
                                    elif not adapter["id"].startswith("okx-"):
                                        _full = native_cache.get(tf, bars)
                                        _bars = _full[-OSC_WINDOW:]
                                    else:
                                        _bars = None
                                else:
                                    # Use the FULL fetched bars, not the
                                    # Fib-sliced `bars`: 15m/1H are
                                    # synthesis sources, so `bars` was cut
                                    # to 360 above, but the osc needs the
                                    # whole 900-bar history to converge to
                                    # the chart's averages. Synthesized TFs
                                    # (45m/3h) have no native cache entry
                                    # and fall back to their aggregated bars.
                                    _full = native_cache.get(tf, bars)
                                    _bars = _full[-OSC_WINDOW:]
                                _st = (osc_mod.compute_osc_status(_bars)
                                       if _bars else None)
                                if _st is not None:
                                    swing_rec["osc_status"] = _st
                                    osc_count[0] += 1
                                osc_time[0] += time.time() - _ot0
                            except Exception as e:
                                emit("WARN osc %s %s: %s"
                                     % (symbol, tf, e))
                            # ---- alert decision ----
                            do_alert = False
                            if is_cold_start:
                                do_alert = False  # backfill only
                            elif d_rank > base_alerted:
                                if realized < REALIZED_ALMOST_MIN:
                                    # Genuinely new DEEPER touch, still a real
                                    # opportunity (<80% realized) -> alert.
                                    do_alert = True
                                # else: mostly/fully realized already -> record
                                # it as seen (alerted rank = d_rank) but do
                                # not alert; not a real opportunity anymore.
                            if do_alert:
                                alert_key = "%s|%s|%s|%s" % (
                                    symbol, tf, deepest, fib["swing_id"])
                                if alert_key not in reported:
                                    opp = {
                                        "id": "%s|%s|%s" % (
                                            symbol, tf, fib["swing_id"]),
                                        "symbol": symbol, "tf": tf,
                                        "level": deepest, "price": touch_price,
                                        "level_price": lvl_price[deepest],
                                        "time": touch_time,
                                        "swing_id": fib["swing_id"],
                                        "status": "new",
                                        "max_target": p236,
                                        "min_target": min_target,
                                        "min_target_level": min_target_name,
                                        "current_price": current_price,
                                        "profit_max_pct": profit_max,
                                        "profit_min_pct": profit_min,
                                        "has_opportunity": has_opportunity,
                                        "farthest_level": farthest,
                                        "farthest_level_price": farthest_price,
                                        "realized_pct": realized,
                                        "realization":
                                            realization_band(realized),
                                        "swing_status": (
                                            "completed" if realized >= 1.0
                                            else "active"),
                                    }
                                    reported[alert_key] = opp
                                    new_opps.append(opp)
                            else:
                                # No alert: keep the alerted rank at the
                                # level we have already covered (cold start
                                # and fully-realized cases mark the deepest as
                                # seen; same-swing non-deeper touches keep the
                                # previous rank).
                                if is_cold_start:
                                    swing_rec["alerted_deepest_rank"] = d_rank
                                elif d_rank > base_alerted:
                                    swing_rec["alerted_deepest_rank"] = d_rank
                                else:
                                    swing_rec["alerted_deepest_rank"] = base_alerted
                            swing_opps[swing_key] = swing_rec
                        else:
                            # No touch in this swing yet. If the swing
                            # changed, reset the record so the old swing's
                            # opportunity does not linger on the dashboard.
                            if (persisted is not None
                                    and persisted.get("swing_id")
                                    != fib["swing_id"]):
                                swing_opps[swing_key] = {
                                    "symbol": symbol, "tf": tf,
                                    "swing_id": fib["swing_id"],
                                    "deepest_level": None,
                                    "deepest_touch_price": None,
                                    "deepest_touch_time": None,
                                    "deepest_level_price": None,
                                    "farthest_level": None,
                                    "farthest_level_price": None,
                                    "movement_desc": None,
                                    "path": None,
                                    "max_target": None, "min_target": None,
                                    "min_target_level": None,
                                    "current_price": None,
                                    "profit_max_pct": None,
                                    "profit_min_pct": None,
                                    "backfilled": False,
                                    "alerted_deepest_rank": 0,
                                    "first_seen": generated_at,
                                    "last_updated": generated_at,
                                }
                        tf_entry["swing"] = swing_rec
                        # ---- mode frameworks (Liu 2026-12-05 mode toggle) ----
                        # The dashboard has a mode dropdown: 实时 (live,
                        # faster than the chart) vs 确认 (confirmed,
                        # synchronized with the chart). Store BOTH
                        # frameworks so the page can switch without
                        # refetching. The chosen `swing` above stays the
                        # live-preference one (alerts + backward compat).
                        # Pause (Liu 2026-12-05): a paused mode is not
                        # computed — its snapshot fields are null, so the
                        # dashboard can tell "paused" from "no framework".
                        try:
                            _fib_c = {"status": "ok",
                                      "levels": fib.get("levels_confirmed")
                                      or fib["levels"],
                                      "end_anchor_ts": fib.get(
                                          "end_anchor_confirmed"),
                                      "swing_id": fib.get("swing_id"),
                                      "price": fib.get("price")}
                            _fib_l = {"status": "ok",
                                      "levels": fib.get("levels_live")
                                      or fib["levels"],
                                      "end_anchor_ts": fib.get(
                                          "end_anchor_live"),
                                      "swing_id": fib.get("swing_id"),
                                      "price": fib.get("price")}
                            if modes.get("confirmed", True):
                                tf_entry["swing_confirmed"] = _mode_swing(
                                    bars, _fib_c, base_dir, generated_at)
                                tf_entry["levels_confirmed"] = (
                                    _fib_c["levels"])
                                tf_entry["top_confirmed"] = fib.get(
                                    "top_confirmed")
                                tf_entry["bottom_confirmed"] = fib.get(
                                    "bottom_confirmed")
                            else:
                                tf_entry["swing_confirmed"] = None
                                tf_entry["levels_confirmed"] = None
                                tf_entry["top_confirmed"] = None
                                tf_entry["bottom_confirmed"] = None
                            if modes.get("live", True):
                                tf_entry["swing_live"] = _mode_swing(
                                    bars, _fib_l, base_dir, generated_at)
                                tf_entry["levels_live"] = _fib_l["levels"]
                                tf_entry["top_live"] = fib.get("top_live")
                                tf_entry["bottom_live"] = fib.get(
                                    "bottom_live")
                            else:
                                tf_entry["swing_live"] = None
                                tf_entry["levels_live"] = None
                                tf_entry["top_live"] = None
                                tf_entry["bottom_live"] = None
                        except Exception as e:
                            emit("WARN modeswing %s %s: %s"
                                 % (symbol, tf, e))
                        # ---- 白线/月湾快照：框架起点蓝点 + 蓝→红时长
                        # (Liu 2026-12-05) ----
                        # Blue dot = framework start (first touch of the
                        # deepest level = rectangle left edge = path[0]);
                        # red dot = current price (last bar). fw_start_idx
                        # is the framework-start bar's index inside the
                        # radius_keltner 120-bar window; fw_age_h is the
                        # hours from framework start to the last bar
                        # (kept for compatibility); fw_age_min is the
                        # same span in exact integer minutes (Liu
                        # 2026-12-05: hours alone are too coarse on 5m,
                        # show hours+minutes below 48h).
                        # Uses recon's deepest_touch_time (the FIRST
                        # touch), NOT swing_rec's — swing_rec's is "now"
                        # when the price is currently touching the level.
                        # The start bar is the first bar with ts >= the
                        # framework-start ts (same rule as path[0]), so
                        # the two charts' blue dots always agree. Only
                        # when a framework exists and the start falls
                        # inside the window; otherwise null.
                        if (tf_entry.get("radius_keltner") is not None
                                and swing_rec is not None
                                and recon is not None):
                            try:
                                _fw_ts = None
                                _tt = recon.get("deepest_touch_time")
                                if _tt:
                                    _fw_ts = int(datetime.fromisoformat(
                                        _tt).timestamp() * 1000)
                                _rk = tf_entry["radius_keltner"]
                                if _fw_ts is not None and bars:
                                    _win0 = max(0, len(bars) - 120)
                                    _bi = None
                                    for _i in range(_win0, len(bars)):
                                        if bars[_i]["ts"] >= _fw_ts:
                                            _bi = _i
                                            break
                                    _rk["fw_start_idx"] = (
                                        _bi - _win0
                                        if _bi is not None else None)
                                    _rk["fw_age_h"] = round(
                                        (bars[-1]["ts"] - _fw_ts)
                                        / 3600000.0, 1)
                                    _rk["fw_age_min"] = int(round(
                                        (bars[-1]["ts"] - _fw_ts)
                                        / 60000.0))
                                else:
                                    _rk["fw_start_idx"] = None
                                    _rk["fw_age_h"] = None
                                    _rk["fw_age_min"] = None
                            except Exception as e:
                                emit("WARN fw %s %s: %s"
                                     % (symbol, tf, e))
                    else:
                        tf_entry["status"] = "warming_up"
                        tf_entry["reason"] = fib.get("reason")
                    # persist swing debug state
                    swings_state.setdefault(symbol, {})[tf] = {
                        "swing_id": fib.get("swing_id"),
                        "topRun": fib.get("top"), "bottomRun": fib.get("bottom"),
                        "topRunIndex": fib.get("top_run_index"),
                        "bottomRunIndex": fib.get("bottom_run_index"),
                        "status": fib["status"],
                        "bars": len(bars),
                    }
                except Exception as e:  # one timeframe failing must not abort
                    tf_entry["status"] = "error"
                    tf_entry["reason"] = str(e)
                    last_error = "%s %s: %s" % (symbol, tf, e)
                    emit("ERROR %s" % last_error)
                sym_entry["timeframes"].append(tf_entry)
            if sym_entry["price"] is None:
                # fall back to any ok timeframe's price (5m fetch failed)
                for tf_e in sym_entry["timeframes"]:
                    if tf_e.get("status") == "ok":
                        sym_entry["price"] = None
                        break
            if all(t.get("status") == "error" for t in sym_entry["timeframes"]):
                sym_entry["status"] = "invalid"
            elif any(t.get("status") == "error" for t in sym_entry["timeframes"]):
                sym_entry["status"] = "partial"
        except Exception as e:  # one symbol failing must not abort the cycle
            sym_entry["status"] = "invalid"
            last_error = "%s: %s" % (symbol, e)
            emit("ERROR %s" % last_error)
        # Comprehensive judgment (Liu 2026-12-04): per-coin trend counts.
        try:
            sym_entry["judgment"] = compute_judgment(sym_entry["timeframes"])
        except Exception:
            sym_entry["judgment"] = None
        # Mode judgments (Liu 2026-12-05 mode toggle): the same three
        # lines, computed from each mode's frameworks, so the dashboard
        # can switch them with the mode. A timeframe with no framework
        # in that mode simply does not count (no fallback to the chosen
        # swing — that would show a framework the mode does not have).
        # Pause (Liu 2026-12-05): a paused mode's judgment is null.
        try:
            _tfs_live = [{**t, "swing": t.get("swing_live")}
                         for t in sym_entry["timeframes"]]
            _tfs_conf = [{**t, "swing": t.get("swing_confirmed")}
                         for t in sym_entry["timeframes"]]
            sym_entry["judgment_live"] = (
                compute_judgment(_tfs_live)
                if modes.get("live", True) else None)
            sym_entry["judgment_confirmed"] = (
                compute_judgment(_tfs_conf)
                if modes.get("confirmed", True) else None)
        except Exception:
            sym_entry["judgment_live"] = None
            sym_entry["judgment_confirmed"] = None
        symbols_out.append(sym_entry)

    # Opportunities list REMOVED from the snapshot (Liu 2026-12-03 10:50):
    # display keeps ONLY the framework (deepest level) + profit % per
    # timeframe; opportunity/realization judgments are pending
    # re-deliberation. The hook alert path (new_opps ->
    # alerts_pending.json) is unchanged.
    all_opps = []

    snapshot = {
        "generated_at": generated_at,
        "generated_at_ts": int(gen_dt.timestamp() * 1000),
        "scanner": {"status": "ok" if last_error is None else "partial",
                    "last_check": generated_at,
                    "next_check": next_dt.isoformat(timespec="seconds"),
                    "last_error": last_error,
                    "poll_interval_secs": POLL_INTERVAL_SECS},
        "watchlist": [normalize_symbol(s, adapter)[0] for s in symbols_raw],
        "datasource": {"source": source_id,
                       "exchange": adapter["exchange"],
                       "instrument_type": adapter["instrument_type"],
                       "display_name": adapter["display_name"]},
        "modes": modes,
        "symbols": symbols_out,
        "opportunities": all_opps,
    }
    elapsed = time.time() - started
    emit("cycle done in %.1fs: %d symbol(s), %d new opportunit(ies), "
         "osc_status %d row(s) in %.1fs, radius_keltner %d snapshot(s) "
         "in %.1fs, error=%s"
         % (elapsed, len(symbols_out), len(new_opps),
            osc_count[0], osc_time[0], rk_count[0], rk_time[0], last_error))
    if dry_run:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        print("DRY-RUN: no files written. new opportunities: %d" % len(new_opps))
        return {"snapshot": snapshot, "new_opportunities": new_opps,
                "state": state, "elapsed": elapsed}

    # persist: state.json (reported + swings + swing_opps + opportunities),
    # snapshot, pending
    new_state = {
        "reported": reported,
        "swings": swings_state,
        "swing_opps": swing_opps,
        "opportunities": all_opps,
        "datasource": source_id,
        "last_success": generated_at,
        "last_run": generated_at,
    }
    atomic_write(state_path, json.dumps(new_state, ensure_ascii=False, indent=2))
    atomic_write(os.path.join(base_dir, "dashboard_snapshot.json"),
                 json.dumps(snapshot, ensure_ascii=False, indent=2))
    if new_opps:
        pending_path = os.path.join(base_dir, "alerts_pending.json")
        pending = load_json(pending_path, [])
        if not isinstance(pending, list):
            pending = []
        have = {p.get("id") for p in pending}
        pending.extend([o for o in new_opps if o["id"] not in have])
        atomic_write(pending_path,
                     json.dumps(pending, ensure_ascii=False, indent=2))
    else:
        # ensure the file exists for the hook to read
        pending_path = os.path.join(base_dir, "alerts_pending.json")
        if not os.path.exists(pending_path):
            atomic_write(pending_path, "[]")
    if elapsed > CYCLE_TIMEOUT_SECS:
        emit("WARNING cycle took %.1fs (> %ds budget)"
             % (elapsed, CYCLE_TIMEOUT_SECS))
    return {"snapshot": snapshot, "new_opportunities": new_opps,
            "state": new_state, "elapsed": elapsed}


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Fib scanner (stdlib only; pluggable data-source adapters)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--base-dir", default=None,
                    help="directory holding watchlist/state/snapshot "
                         "(default: script directory; test-only)")
    args = ap.parse_args(argv)
    base_dir = args.base_dir or os.path.dirname(os.path.abspath(__file__))
    os.makedirs(base_dir, exist_ok=True)
    if args.loop:
        while True:
            start = time.time()
            try:
                run_cycle(base_dir, dry_run=args.dry_run)
            except Exception as e:
                log_line(base_dir, "ERROR cycle aborted: %s" % e)
            time.sleep(max(0, POLL_INTERVAL_SECS - (time.time() - start)))
    else:
        run_cycle(base_dir, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
