#!/bin/sh
# 1-min checker (cron): if a settings change was requested from the web
# page, validate and apply it. The request lives in /tmp (PHP runs as the
# web user, not walterh, and cannot write to the scanner dir; /tmp is
# sticky-bit, so the checker tracks the last processed timestamp instead
# of deleting the request).
cd /home/walterh/fib-scanner || exit 1
TRIGGER=/tmp/fib-settings-walterh.request
LAST=.settings_last
[ -f "$TRIGGER" ] || exit 0
# The request is JSON; its "ts" field is the dedupe key. Extract it with
# a plain grep/sed (no jq dependency).
T=$(sed -n 's/.*"ts"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$TRIGGER" | head -1)
case "$T" in ''|*[!0-9]*) exit 0;; esac
P=0
[ -f "$LAST" ] && P=$(cat "$LAST" 2>/dev/null)
case "$P" in ''|*[!0-9]*) P=0;; esac
NOW=$(date +%s)
# Ignore stale requests (older than 5 min) and already-processed ones.
[ $((NOW - T)) -gt 300 ] && exit 0
[ "$T" -le "$P" ] && exit 0
echo "$T" > "$LAST"
python apply_settings.py >> settings.log 2>&1
