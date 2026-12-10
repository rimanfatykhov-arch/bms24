<?php
// R5c rehearsal fixture (disposable synthetic Moodle only): reminders with a 00:15 Moscow deadline and a daytime one.
// Creates its own synthetic companies and accounts; reports counters only, never user content or credentials.
//
// Modes (rehearsal.py runs them as separate processes; the registered task runs in between through the standard
// admin/cli/scheduled_task.php under faketime):
//   setup   <state> <evidence>  companies, members, calendars; the registered run inside the 00:15 window
//   count   <state> <evidence>  reminder rows (BMS) and messages (Moodle) per group
//   service <state> <evidence>  direct service calls after the task: daytime deadline, repeats
//   finish  <state> <evidence>  restores dailyreports_enabled
// Evidence goes to the dedicated new JSON file; this script prints nothing to stdout.
define('CLI_SCRIPT', true);
if (getenv('BMS_R1R2_ACCEPTANCE') !== '1') { fwrite(STDERR, "Acceptance flag required\n"); exit(2); }
$modes = ['setup', 'count', 'service', 'finish'];
if ($argc !== 5 || !in_array($argv[2], $modes, true) || $argv[4] === '' || file_exists($argv[4]) ||
        !is_dir(dirname($argv[4])) || ($argv[2] === 'setup' ? file_exists($argv[3]) : !is_file($argv[3]))) {
    fwrite(STDERR, "Usage: daily_reports_reminder_cron.php <moodle root> setup|count|service|finish <state> <new evidence>\n");
    exit(2);
}
[$mode, $statefile, $evidencefile] = [$argv[2], $argv[3], $argv[4]];
require($argv[1] . '/config.php');
if (empty($CFG->noemailever) || !in_array(parse_url($CFG->wwwroot, PHP_URL_HOST), ['127.0.0.1', 'localhost'], true)) {
    fwrite(STDERR, "Isolated loopback Moodle required\n"); exit(2);
}
require_once($CFG->dirroot . '/user/lib.php');

use local_kbacompany\local\daily_report_calendar_service as calendar;
use local_kbacompany\local\daily_report_reminder_service as reminder;
use local_kbacompany\local\identity_registry;

const REPORT_DAY = '2026-11-24';
const MOSCOW = 'Europe/Moscow';
$fail = static function(string $reason): void { fwrite(STDERR, "reminder cron: " . $reason . "\n"); exit(1); };
$write = static function(string $file, array $data) use ($fail): void {
    if (file_put_contents($file, json_encode($data, JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR), LOCK_EX) === false) {
        $fail('could not write ' . basename($file));
    }
};
$moscow = static function(string $local): int {
    return (new DateTimeImmutable($local, new DateTimeZone(MOSCOW)))->getTimestamp();
};
$admin = get_admin();
\core\session\manager::set_user($admin);
$taskclass = '\\local_kbacompany\\task\\send_daily_report_reminders';

if ($mode === 'setup') {
    $out = ['version' => (int)get_config('local_kbacompany', 'version'),
        'enabled_before' => (bool)get_config('local_kbacompany', 'dailyreports_enabled')];
    if ($out['version'] !== 2026112401) { $fail('unexpected plugin version ' . $out['version']); }
    $task = \core\task\manager::get_scheduled_task($taskclass);
    $out['task_registered'] = !empty($task);
    if (!$out['task_registered']) { $fail('scheduled task is not registered'); }
    $out['schedule'] = implode(' ', [$task->get_minute(), $task->get_hour(), $task->get_day(), $task->get_month(),
        $task->get_day_of_week()]);
    $out['provider_registered'] = $DB->record_exists('message_providers', ['component' => 'local_kbacompany',
        'name' => reminder::KIND]);
    if (!$out['provider_registered']) { $fail('message provider is not registered'); }

    set_config('dailyreports_enabled', 1, 'local_kbacompany');
    $nonce = bin2hex(random_bytes(5));
    $company = static function(string $label, int $members) use ($DB, $CFG, $nonce): array {
        $cid = \local_kbacorporate\local\repository::save_company((object)['name' => 'R5c rehearsal ' . $label . ' ' . $nonce,
            'active' => 1]);
        $users = [];
        for ($i = 1; $i <= $members; $i++) {
            $users[] = synthetic_user($label . $i, $nonce, $cid);
        }
        return [identity_registry::company_uuid($cid), $users];
    };
    // A: deadline 00:15 Moscow (the owner finding). D: the usual 12:00. C: calendar switched off. Outsider: no company.
    [$a, $out['a']] = $company('a', 2);
    [$d, $out['d']] = $company('d', 2);
    [$c, $out['c']] = $company('c', 1);
    $out['outsider'] = synthetic_user('x1', $nonce, 0);
    $out['admin'] = (int)$admin->id;
    calendar::save_settings($a, (int)$admin->id, true, '1111100', 15, 0);
    calendar::save_settings($d, (int)$admin->id, true, '1111100', 720, 0);
    calendar::save_settings($c, (int)$admin->id, false, '1111100', 15, 0);
    // Same fixture step as the PHPUnit test: the calendars are in force from before the report day.
    foreach ([$a, $d, $c] as $uuid) {
        $DB->set_field('local_kbacompany_rptcalendar', 'enabledfrom', '2026-01-01', ['companyuuid' => $uuid]);
    }
    $out['companies'] = ['a' => $a, 'd' => $d, 'c' => $c];
    $cal = calendar::settings($a);
    $deadline = calendar::deadline($a, REPORT_DAY, MOSCOW);
    if ($deadline !== $moscow('2026-11-25 00:15')) { $fail('unexpected 00:15 deadline'); }
    $start = $deadline - HOURSECS;
    // The run of the registered schedule (server time zone) that falls inside the window.
    $run = $task->get_next_scheduled_time($start - 1);
    if ($run < $start || $run >= $deadline) { $fail('no registered run inside the 00:15 window'); }
    if (reminder::window($a, $cal, MOSCOW, $run) !== [REPORT_DAY, $deadline] ||
            reminder::window($a, $cal, MOSCOW, $deadline) !== null || reminder::window($a, $cal, MOSCOW, $start - 1) !== null) {
        $fail('00:15 window is not [deadline - 60 min, deadline)');
    }
    $out += ['report_day' => REPORT_DAY, 'deadline' => $deadline, 'window_start' => $start, 'registered_run' => $run,
        'server_timezone' => \core_date::get_server_timezone(), 'status' => 'PASS'];
    $write($statefile, $out);
    $write($evidencefile, $out);
    exit(0);
}

$state = json_decode((string)file_get_contents($statefile), true, 16, JSON_THROW_ON_ERROR);
if ($mode === 'count') {
    $groups = ['a' => $state['a'], 'd' => $state['d'], 'c' => $state['c'], 'outsider' => [$state['outsider']],
        'admin' => [$state['admin']]];
    $out = [];
    foreach ($groups as $name => $ids) {
        [$in, $params] = $DB->get_in_or_equal(array_map('intval', $ids), SQL_PARAMS_NAMED);
        $out[$name] = ['notifications' => $DB->count_records_select('local_kbacompany_commnotif',
                "kind = :k AND userid {$in}", ['k' => reminder::KIND] + $params),
            'messages' => $DB->count_records_select('notifications',
                "component = 'local_kbacompany' AND eventtype = :k AND useridto {$in}", ['k' => reminder::KIND] + $params)];
    }
    $write($evidencefile, $out);
} else if ($mode === 'service') {
    // After the registered task: the usual 12:00 deadline on Wednesday morning, repeats, and A again inside its window.
    $morning = $moscow('2026-11-25 09:00');
    $out = ['daytime_run1' => reminder::run_due($morning), 'daytime_run2' => reminder::run_due($morning),
        'daytime_later' => reminder::run_due($morning + 7200), 'a_window_again' => reminder::run_due((int)$state['deadline'] - 300)];
    $write($evidencefile, $out);
} else {
    set_config('dailyreports_enabled', $state['enabled_before'] ? 1 : 0, 'local_kbacompany');
    $write($evidencefile, ['enabled_restored' => (bool)get_config('local_kbacompany', 'dailyreports_enabled') ===
        (bool)$state['enabled_before']]);
}
exit(0);

/** A synthetic employee in Moscow time, a member of $cid (none for 0). */
function synthetic_user(string $label, string $nonce, int $cid): int {
    global $DB, $CFG;
    $username = 'r5crehearsal' . $nonce . $label;
    $uid = (int)user_create_user((object)['username' => $username, 'password' => 'R5c!' . bin2hex(random_bytes(16)) . 'a9',
        'auth' => 'manual', 'confirmed' => 1, 'mnethostid' => $CFG->mnet_localhost_id, 'firstname' => 'Synthetic',
        'lastname' => $label, 'email' => $username . '@example.invalid', 'lang' => 'en', 'timezone' => MOSCOW,
        'maildisplay' => 0], true, false);
    if ($cid > 0) {
        $DB->insert_record('local_kbacorp_member', (object)['companyid' => $cid, 'userid' => $uid, 'membertype' => 'employee',
            'isemployee' => 1, 'ismanager' => 0, 'isdepartmentmanager' => 0, 'ishr' => 0,
            'timecreated' => time(), 'timemodified' => time()]);
    }
    return $uid;
}
