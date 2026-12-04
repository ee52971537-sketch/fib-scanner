<?php
// Web refresh trigger for the Fib dashboard.
// serv00 PHP disables shell_exec/exec, so queue a trigger file for the
// 1-min cron checker. PHP runs as the web user (not walterh), so the
// trigger goes in /tmp (world-writable); the checker tracks the last
// processed timestamp instead of deleting the file (sticky-bit /tmp).
header('Content-Type: application/json');
$cmd = 'nohup sh /home/walterh/fib-scanner/refresh_scan.sh >> /dev/null 2>&1 &';
if (function_exists('exec')) {
    @exec($cmd);
    echo json_encode(['status' => 'triggered', 'method' => 'exec']);
} elseif (function_exists('shell_exec')) {
    @shell_exec($cmd);
    echo json_encode(['status' => 'triggered', 'method' => 'shell_exec']);
} else {
    $trigger = '/tmp/fib-refresh-walterh.request';
    $ok = @file_put_contents($trigger, (string)time()) !== false;
    echo json_encode(['status' => $ok ? 'queued' : 'failed', 'method' => 'trigger']);
}
