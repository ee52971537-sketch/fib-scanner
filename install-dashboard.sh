#!/usr/bin/env bash
set -euo pipefail
cat > /etc/systemd/system/fib-dashboard.service <<'EOF'
[Unit]
Description=Fib dashboard static server
After=network.target
[Service]
WorkingDirectory=/root/fib-scanner
ExecStart=/usr/bin/python3 -m http.server 8080 --bind 127.0.0.1
Restart=always
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now fib-dashboard
sleep 1
curl -s -o /dev/null -w 'fib.html HTTP %{http_code}\n' http://127.0.0.1:8080/fib.html
curl -s -o /dev/null -w 'snapshot HTTP %{http_code}\n' http://127.0.0.1:8080/dashboard_snapshot.json
echo done
