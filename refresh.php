<?php
// Web refresh trigger for the Fib dashboard.
// serv00 PHP disables shell_exec, so try exec() first; if no shell
// function is available, queue a trigger file for the 1-min cron checker.
header('Content-Type: application/json');
$cmd = 'nohup sh /home/walterh/fib-scanner/refresh_scan.sh >> /dev/null 2>&1 &';
if (function_exists('exec')) {
    @exec($cmd);
    echo json_encode(['status' => 'triggered', 'method' => 'exec']);
} elseif (function_exists('shell_exec')) {
    @shell_exec($cmd);
    echo json_encode(['status' => 'triggered', 'method' => 'shell_exec']);
} else {
    $ok = @file_put_contents('/home/walterh/fib-scanner/.refresh_request', (string)time()) !== false;
    echo json_encode(['status' => $ok ? 'queued' : 'failed', 'method' => 'trigger']);
}
