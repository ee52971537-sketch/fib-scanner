#!/usr/bin/env python3
"""Telegram notifier for the Fib scanner (serv00 standalone).

Reads alerts_pending.json, sends each pending opportunity via the
Telegram Bot API, then moves sent ones to alerts_sent.jsonl and clears
them from the pending file (same consume pattern as the Muse hook).

Config: telegram.json next to this script:
    {"bot_token": "<bot token from @BotFather>", "chat_id": "<your id>"}
The token lives only on this machine; never paste it in a chat.

Usage:
    python notify.py            # send pending alerts (silent if none)
    python notify.py --test     # send one test message, touch nothing else

Stdlib only. Exit code is always 0 so a cron chain never breaks.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
PENDING = os.path.join(BASE, "alerts_pending.json")
SENT = os.path.join(BASE, "alerts_sent.jsonl")
CONFIG = os.path.join(BASE, "telegram.json")


def log(msg):
    print("[%s] %s" % (
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), msg),
        flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def fmt_msg(o):
    # Same three elements as the WhatsApp alerts + realization
    # (Liu 2026-12-03: keep the alert wording as-is).
    def pct(v):
        if v is None:
            return "-"
        return "%.2f%%" % (v * 100.0)

    price = o.get("level_price", o.get("price"))
    try:
        price_s = "%.2f" % float(price)
    except (TypeError, ValueError):
        price_s = str(price)
    return (
        "\U0001f514 %s %s \u89e6\u78b0 %s @ %s\n"
        "\u76c8\u5229\u7a7a\u95f4\uff1a\u6700\u5927 %s\uff0c\u6700\u5c0f %s | "
        "\u5b9e\u73b0\u5ea6 %s"
        % (o.get("symbol"), o.get("tf"), o.get("level"), price_s,
           pct(o.get("profit_max_pct")), pct(o.get("profit_min_pct")),
           o.get("realization", "-"))
    )


def send_message(token, chat_id, text):
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    body = json.dumps(
        {"chat_id": chat_id, "text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok")), data
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode("utf-8"))
        except Exception:
            data = {"error": "HTTP %s" % e.code}
        return False, data
    except Exception as e:
        return False, {"error": str(e)}


def main():
    cfg = load_json(CONFIG, {})
    token = (cfg.get("bot_token") or "").strip()
    chat_id = str(cfg.get("chat_id") or "").strip()
    if not token or not chat_id:
        log("telegram.json missing bot_token/chat_id, skip")
        return 0

    if "--test" in sys.argv:
        ok, data = send_message(
            token, chat_id,
            "\u2705 Telegram \u63d0\u9192\u5df2\u63a5\u901a\uff0cFib \u626b\u63cf\u5668\u6709\u65b0\u673a\u4f1a\u4f1a\u63a8\u9001\u5230\u8fd9\u91cc\u3002")
        log("test send: ok=%s %s" % (ok, data))
        return 0

    pending = load_json(PENDING, [])
    if not isinstance(pending, list):
        pending = []
    if not pending:
        return 0

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sent, failed = [], []
    for opp in pending:
        ok, data = send_message(token, chat_id, fmt_msg(opp))
        if ok:
            rec = dict(opp)
            rec["delivered_at"] = now
            sent.append(rec)
            log("sent %s" % opp.get("id"))
        else:
            failed.append(opp)
            log("FAILED %s: %s" % (opp.get("id"), data))

    if sent:
        with open(SENT, "a", encoding="utf-8") as f:
            for rec in sent:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    atomic_write(PENDING, json.dumps(failed, ensure_ascii=False, indent=2))
    log("done: sent=%d failed=%d" % (len(sent), len(failed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
