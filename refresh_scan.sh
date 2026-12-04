#!/bin/sh
# One live Fib scan + Telegram notify + copy the fresh snapshot to the web root.
# Called by refresh.php (web refresh button); safe to run manually too.
# Same pipeline as the 5-min cron, just triggered on demand.
cd /home/walterh/fib-scanner || exit 1
python scanner.py --once >> scanner.log 2>&1
python notify.py >> notify.log 2>&1
cp dashboard_snapshot.json /home/walterh/domains/walterh.serv00.net/public_html/dashboard_snapshot.json
