#!/usr/bin/env python3
"""Apply a settings request queued by settings.php (serv00 page).

Reads /tmp/fib-settings-walterh.request (JSON: {ts, action, ...}), validates
and applies it, then queues a refresh scan so the snapshot (and the page)
reflects the change within ~2 min. Called by check_settings.sh (1-min cron).

Actions:
  setsource  {source: ...} -> datasource.json
  addcoin    {coin: BTC}  -> validate against the CURRENT source's adapter,
                            then append to THAT source's list in
                            watchlist.json (no duplicates).
  removecoin {coin: BTC}  -> remove from the CURRENT source's list only
                            (keep at least 1 symbol on that source).
  setmodes   {live: 0/1, confirmed: 0/1} -> modes.json (Liu 2026-12-05
                            pause feature): a paused mode is not computed
                            by the scanner; both paused = no frameworks.

watchlist.json is per-source (Liu 2026-12-04): {"sources":
{source_id: [symbols...]}} — each source only ever shows its own symbols.
Old formats (flat list / {"symbols": [...]}) are migrated on load (the
list becomes the four crypto sources' list; stock sources start empty).

Only the current source's adapter is used for validation, so a coin is
accepted only if it exists on the source the scanner is actually using.
Network failure during validation -> coin is NOT added (never guess).
All outcomes are logged to settings.log; nothing here raises.
"""
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import scanner  # noqa: E402  (uses scanner's adapters + load helpers)

TRIGGER = "/tmp/fib-settings-walterh.request"
REFRESH_TRIGGER = "/tmp/fib-refresh-walterh.request"
LOG_PATH = os.path.join(BASE_DIR, "settings.log")


def log(msg):
    line = "%s %s\n" % (scanner.now_iso(), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
        # keep the log bounded
        with open(LOG_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > 200:
            with open(LOG_PATH, "w", encoding="utf-8") as f:
                f.writelines(lines[-200:])
    except OSError:
        pass
    print(line, end="", flush=True)


def load_json_file(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json_file(path, data):
    scanner.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))


def queue_refresh():
    """Ask the 1-min refresh checker to run a scan, so the page shows the
    new settings quickly (otherwise the next 5-min cron cycle)."""
    try:
        with open(REFRESH_TRIGGER, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def main():
    req = load_json_file(TRIGGER, None)
    if not isinstance(req, dict) or not req.get("action"):
        return 0
    action = req["action"]
    changed = False
    if action == "setsource":
        source = req.get("source")
        if source in scanner.ADAPTERS:
            save_json_file(os.path.join(BASE_DIR, "datasource.json"),
                           {"source": source,
                            "updated_at": scanner.now_iso()})
            log("setsource -> %s" % source)
            changed = True
        else:
            log("setsource rejected: bad source %r" % (source,))
    elif action in ("addcoin", "removecoin"):
        coin = (req.get("coin") or "").strip().upper()
        # Dots allowed for US tickers (BRK.B); existence is validated
        # against the live source below, so this is only a format guard.
        if (not coin or len(coin) > 12
                or not coin.replace(".", "").isalnum()):
            log("%s rejected: bad coin %r" % (action, req.get("coin")))
            return 0
        wl_path = os.path.join(BASE_DIR, "watchlist.json")
        wl = load_json_file(wl_path, None)
        migrated = scanner.migrate_watchlist(wl)
        if migrated is None:
            migrated = scanner.default_watchlist()
        sources = migrated["sources"]
        # The CURRENT source only (the one the scanner is using).
        source_id = scanner.load_datasource(BASE_DIR)
        symbols = sources.get(source_id, [])
        if action == "addcoin":
            if coin in symbols:
                log("addcoin %s: already on %s" % (coin, source_id))
                return 0
            adapter = scanner.get_adapter(source_id)
            try:
                ok = adapter["validate"](coin)
            except Exception as e:
                log("addcoin %s: validation error (%s); not added" % (coin, e))
                return 0
            if not ok:
                log("addcoin %s: not on %s; rejected"
                    % (coin, adapter["display_name"]))
                return 0
            symbols.append(coin)
            sources[source_id] = symbols
            save_json_file(wl_path, {"sources": sources,
                                     "updated_at": scanner.now_iso()})
            log("addcoin %s (source %s)" % (coin, source_id))
            changed = True
        else:  # removecoin
            if coin not in symbols:
                log("removecoin %s: not on %s" % (coin, source_id))
                return 0
            if len(symbols) <= 1:
                log("removecoin %s: refused, at least 1 symbol must remain "
                    "on %s" % (coin, source_id))
                return 0
            sources[source_id] = [s for s in symbols if s != coin]
            save_json_file(wl_path, {"sources": sources,
                                     "updated_at": scanner.now_iso()})
            log("removecoin %s (source %s)" % (coin, source_id))
            changed = True
    elif action == "setmodes":
        live = req.get("live")
        conf = req.get("confirmed")
        if live not in (0, 1) or conf not in (0, 1):
            log("setmodes rejected: bad values %r/%r" % (live, conf))
            return 0
        save_json_file(os.path.join(BASE_DIR, "modes.json"),
                       {"live": bool(live), "confirmed": bool(conf),
                        "updated_at": scanner.now_iso()})
        log("setmodes -> live=%s confirmed=%s" % (bool(live), bool(conf)))
        changed = True
    else:
        log("unknown action %r" % (action,))
        return 0
    if changed:
        queue_refresh()
    return 0


if __name__ == "__main__":
    sys.exit(main())
