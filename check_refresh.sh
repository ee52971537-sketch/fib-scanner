#!/bin/sh
# 1-min checker (cron): if a web refresh was requested, run one live scan now.
# The trigger lives in /tmp (PHP runs as the web user, not walterh, and
# cannot write to the scanner dir; /tmp is sticky-bit, so the checker
# tracks the last processed timestamp instead of deleting the trigger).
cd /home/walterh/fib-scanner || exit 1
TRIGGER=/tmp/fib-refresh-walterh.request
LAST=.refresh_last
[ -f "$TRIGGER" ] || exit 0
T=$(cat "$TRIGGER" 2>/dev/null)
case "$T" in ''|*[!0-9]*) exit 0;; esac
P=0
[ -f "$LAST" ] && P=$(cat "$LAST" 2>/dev/null)
case "$P" in ''|*[!0-9]*) P=0;; esac
NOW=$(date +%s)
# Ignore stale requests (older than 5 min) and already-processed ones.
[ $((NOW - T)) -gt 300 ] && exit 0
[ "$T" -le "$P" ] && exit 0
echo "$T" > "$LAST"
sh refresh_scan.sh >> check_refresh.log 2>&1
