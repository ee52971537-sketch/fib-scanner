<?php
// Long-poll endpoint for the Fib dashboard (fib.html).
// Holds one request open until dashboard_snapshot.json has a newer
// generated_at than the caller's `since`, then returns the full snapshot.
// Returns {"changed": false} on timeout (no new snapshot within ~85s).
// The scanner writes the snapshot atomically (temp file + rename), so a
// read here never sees a half-written file.
// Wait is capped at ~85s to stay under Cloudflare's ~100s proxy timeout
// (and serv00's 180s PHP limit).
header('Content-Type: application/json');
header('Cache-Control: no-store, no-cache, must-revalidate');

$snapFile = __DIR__ . '/dashboard_snapshot.json';
$since = isset($_GET['since']) ? (string)$_GET['since'] : '';
$deadline = time() + 85;

while (true) {
    $raw = @file_get_contents($snapFile);
    $gen = null;
    if ($raw !== false) {
        $snap = json_decode($raw, true);
        if (is_array($snap) && isset($snap['generated_at'])) {
            $gen = $snap['generated_at'];
            if ($gen !== $since) {
                echo $raw;
                exit;
            }
        }
    }
    if (time() >= $deadline) {
        echo json_encode(array('changed' => false, 'generated_at' => $gen));
        exit;
    }
    sleep(2);
}
