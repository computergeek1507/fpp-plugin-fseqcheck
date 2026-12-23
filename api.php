<?php
// REST endpoints, served by FPP at /api/plugin/fpp-plugin-fseqcheck/<endpoint>
//
//   POST check        start a check  {"playlist":"Main Playlist"} or {"all":true}
//   GET  status       progress and the results so far
//   POST stop         stop a running check
//   GET  results.csv  last check as CSV
//
// Every function here is prefixed fseqcheck so it can't clash with FPP's own.

function getEndpointsfpppluginfseqcheck() {
    return array(
        array('method' => 'POST', 'endpoint' => 'check',       'callback' => 'fseqcheckApiCheck'),
        array('method' => 'GET',  'endpoint' => 'status',      'callback' => 'fseqcheckApiStatus'),
        array('method' => 'POST', 'endpoint' => 'stop',        'callback' => 'fseqcheckApiStop'),
        array('method' => 'GET',  'endpoint' => 'results.csv', 'callback' => 'fseqcheckApiResultsCsv'),
    );
}

function fseqcheckDataDir() {
    global $settings;
    $media = isset($settings['mediaDirectory']) ? $settings['mediaDirectory'] : '/home/fpp/media';
    $dir = $media . '/plugindata/fpp-plugin-fseqcheck';
    if (!is_dir($dir)) {
        @mkdir($dir, 0775, true);
    }
    return $dir;
}

// Is $pid our checker, and not something else that was given the same number?
function fseqcheckIsRunning($pid) {
    $cmdline = $pid > 0 ? @file_get_contents('/proc/' . intval($pid) . '/cmdline') : false;
    return $cmdline !== false && strpos($cmdline, 'fseqcheck.py') !== false;
}

function fseqcheckReadStatus() {
    $file = fseqcheckDataDir() . '/status.json';
    $st = is_file($file) ? json_decode(file_get_contents($file), true) : null;
    if (!is_array($st)) {
        return array('state' => 'idle');
    }
    // A check whose process is gone (reboot, kill -9) is not still running.
    if ($st['state'] == 'running' && !fseqcheckIsRunning($st['pid'])) {
        $st['state'] = 'stopped';
    }
    return $st;
}

function fseqcheckError($msg) {
    http_response_code(400);
    return json(array('status' => 'ERROR', 'message' => $msg));
}

function fseqcheckApiCheck() {
    global $settings;
    $in = json_decode(file_get_contents('php://input'), true);
    if (!is_array($in)) $in = array();

    $st = fseqcheckReadStatus();
    if ($st['state'] == 'running') {
        return fseqcheckError('A check is already running');
    }

    $port = isset($settings['HTTPPort']) ? intval($settings['HTTPPort']) : 80;
    if ($port < 1 || $port > 65535) $port = 80;
    $dir = fseqcheckDataDir();
    $args = array('-q', '--port', (string)$port,
        '--status', $dir . '/status.json', '--csv', $dir . '/results.csv');

    if (!empty($in['all'])) {
        $args[] = '--all';
    } else {
        $name = isset($in['playlist']) && is_string($in['playlist']) ? $in['playlist'] : '';
        // Only a playlist that exists, by its exact name.
        $names = array();
        foreach (@scandir($settings['playlistDirectory']) ?: array() as $f) {
            if (substr($f, -5) == '.json') $names[] = substr($f, 0, -5);
        }
        if (!in_array($name, $names, true)) {
            return fseqcheckError('Choose a playlist');
        }
        $args[] = '--';     // a playlist name may start with a dash
        $args[] = $name;
    }

    @unlink($dir . '/results.csv');
    @unlink($dir . '/status.json');
    $cmd = 'python3 ' . escapeshellarg(__DIR__ . '/scripts/fseqcheck.py');
    foreach ($args as $arg) {
        $cmd .= ' ' . escapeshellarg($arg);
    }
    $log = $settings['logDirectory'] . '/plugin-fpp-plugin-fseqcheck.log';
    $cmd = 'PYTHONUTF8=1 nohup ' . $cmd . ' >> ' . escapeshellarg($log) . ' 2>&1 & echo $!';
    // Detach so the check outlives this request.
    exec($cmd, $out);
    $pid = isset($out[0]) ? intval($out[0]) : 0;

    // Wait for the first status file, so the page sees "running" straight away.
    for ($i = 0; $i < 50; $i++) {
        usleep(100000);
        if (is_file($dir . '/status.json')) {
            return json(array('status' => 'OK', 'pid' => $pid));
        }
        if (!file_exists("/proc/$pid")) break;
    }
    return fseqcheckError('The check did not start; see plugin-fpp-plugin-fseqcheck.log');
}

function fseqcheckApiStatus() {
    return json(fseqcheckReadStatus());
}

function fseqcheckApiStop() {
    $st = fseqcheckReadStatus();
    if ($st['state'] == 'running') {
        exec('kill ' . intval($st['pid']));
    }
    return json(array('status' => 'OK'));
}

function fseqcheckApiResultsCsv() {
    $file = fseqcheckDataDir() . '/results.csv';
    if (!is_file($file)) {
        http_response_code(404);
        return json(array('status' => 'ERROR', 'message' => 'No results yet'));
    }
    header('Content-Type: text/csv; charset=utf-8');
    header('Content-Disposition: attachment; filename="fseqcheck-' . date('Ymd-His', filemtime($file)) . '.csv"');
    readfile($file);
    exit(0);
}
?>
