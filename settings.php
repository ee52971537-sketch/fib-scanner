<?php
// Settings endpoint for the Fib dashboard (serv00).
// The page is public and PHP cannot run shell commands or write into
// ~/fib-scanner, so this only queues a JSON request in /tmp; the 1-min
// cron checker (check_settings.sh, runs as walterh) validates and applies
// it. Same pattern as refresh.php / check_refresh.sh.
header('Content-Type: application/json');

$allowed_sources = ['okx-swap', 'okx-spot', 'binance-swap', 'binance-spot', 'us-stock', 'cn-stock'];
$action = isset($_REQUEST['action']) ? (string)$_REQUEST['action'] : '';
$req = ['ts' => time(), 'action' => $action];

if ($action === 'setsource') {
    $source = isset($_REQUEST['source']) ? (string)$_REQUEST['source'] : '';
    if (!in_array($source, $allowed_sources, true)) {
        echo json_encode(['status' => 'failed', 'error' => 'bad source']);
        exit;
    }
    $req['source'] = $source;
} elseif ($action === 'addcoin' || $action === 'removecoin') {
    $coin = isset($_REQUEST['coin']) ? strtoupper(trim((string)$_REQUEST['coin'])) : '';
    // Coin/stock symbols: 2-12 letters/digits, optional dot for US tickers
    // (BTC, ETH, SOL, AAPL, BRK.B, SH600000, ...). Real existence is
    // validated server-side by apply_settings.py against the live source.
    if (!preg_match('/^[A-Z0-9.]{2,12}$/', $coin)) {
        echo json_encode(['status' => 'failed', 'error' => 'bad coin']);
        exit;
    }
    $req['coin'] = $coin;
} elseif ($action === 'setmodes') {
    // Pause switches for the two framework modes (Liu 2026-12-05):
    // live/confirmed are 0 (paused) or 1 (compute). apply_settings.py
    // writes modes.json; the scanner reads it fresh every cycle.
    $live = isset($_REQUEST['live']) ? (string)$_REQUEST['live'] : '';
    $conf = isset($_REQUEST['confirmed']) ? (string)$_REQUEST['confirmed'] : '';
    if (($live !== '0' && $live !== '1') || ($conf !== '0' && $conf !== '1')) {
        echo json_encode(['status' => 'failed', 'error' => 'bad modes']);
        exit;
    }
    $req['live'] = (int)$live;
    $req['confirmed'] = (int)$conf;
} else {
    echo json_encode(['status' => 'failed', 'error' => 'bad action']);
    exit;
}

$trigger = '/tmp/fib-settings-walterh.request';
$ok = @file_put_contents($trigger, json_encode($req)) !== false;
echo json_encode(['status' => $ok ? 'queued' : 'failed']);
