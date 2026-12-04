#!/bin/sh
# 1-min checker (cron): if a web refresh was requested, run one live scan now.
# Exits immediately when nothing was requested (cheap: no OKX calls, no scan).
cd /home/walterh/fib-scanner || exit 1
[ -f .refresh_request ] || exit 0
rm -f .refresh_request
sh refresh_scan.sh >> check_refresh.log 2>&1
