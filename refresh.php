<?php
// Trigger a fresh Fib scan on serv00; return immediately.
// The dashboard page (fib.html) polls dashboard_snapshot.json until
// generated_at advances. The scan runs in the background (~30s).
// Pipeline = the same as the 5-min cron: scan -> notify -> copy snapshot.
header('Content-Type: application/json');
$cmd = 'nohup sh /home/walterh/fib-scanner/refresh_scan.sh >> /dev/null 2>&1 &';
@shell_exec($cmd);
echo json_encode(['status' => 'triggered']);
