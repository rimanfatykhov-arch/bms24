<?php
// R5c rehearsal step (disposable synthetic Moodle only): the reminder cron must remind once and never twice.
// Creates its own synthetic company and accounts; reports counters only, never user content or credentials.
// Evidence goes to the dedicated JSON file argv[2] (must not exist yet). Stdout is left to Moodle: mtrace() of the task
// writes straight to STDOUT with fwrite(), which ob_start() does not capture (lib/moodlelib.php), so stdout is not JSON.
define('CLI_SCRIPT', true);
if (getenv('BMS_R1R2_ACCEPTANCE') !== '1') { fwrite(STDERR, "Acceptance flag required\n"); exit(2); }
if ($argc !== 3 || $argv[2] === '' || file_exists($argv[2]) || !is_dir(dirname($argv[2]))) {
    fwrite(STDERR, "Usage: daily_reports_reminder_cron.php <moodle root> <new evidence file>\n"); exit(2);
}
$evidencefile = $argv[2];
require($argv[1] . '/config.php');
if (empty($CFG->noemailever) || !in_array(parse_url($CFG->wwwroot, PHP_URL_HOST), ['127.0.0.1', 'localhost'], true)) {
    fwrite(STDERR, "Isolated loopback Moodle required\n"); exit(2);
}
require_once($CFG->dirroot . '/user/lib.php');

use local_kbacompany\local\daily_report_calendar_service as calendar;
use local_kbacompany\local\daily_report_reminder_service as reminder;
use local_kbacompany\local\identity_registry;

$fail = static function(string $reason): void { fwrite(STDERR, "reminder cron: " . $reason . "\n"); exit(1); };
$admin = get_admin();
\core\session\manager::set_user($admin);
$out = ['version' => (int)get_config('local_kbacompany', 'version'),
    'enabled_before' => (bool)get_config('local_kbacompany', 'dailyreports_enabled')];
if ($out['version'] !== 2026112401) { $fail('unexpected plugin version ' . $out['version']); }

$task = \core\task\manager::get_scheduled_task('\\local_kbacompany\\task\\send_daily_report_reminders');
$out['task_registered'] = $task !== false && $task !== null;
if (!$out['task_registered']) { $fail('scheduled task is not registered'); }
$out['provider_registered'] = $DB->record_exists('message_providers', ['component' => 'local_kbacompany',
    'name' => reminder::KIND]);
if (!$out['provider_registered']) { $fail('message provider is not registered'); }

// Synthetic company with two employees in Moscow time and a non-member site administrator.
set_config('dailyreports_enabled', 1, 'local_kbacompany');
$nonce = bin2hex(random_bytes(5));
$cid = \local_kbacorporate\local\repository::save_company((object)['name' => 'R5c rehearsal ' . $nonce, 'active' => 1]);
$company = identity_registry::company_uuid($cid);
$users = [];
foreach (['one', 'two'] as $label) {
    $username = 'r5crehearsal' . $nonce . $label;
    $uid = user_create_user((object)['username' => $username, 'password' => 'R5c!' . bin2hex(random_bytes(16)) . 'a9',
        'auth' => 'manual', 'confirmed' => 1, 'mnethostid' => $CFG->mnet_localhost_id, 'firstname' => 'Synthetic',
        'lastname' => $label, 'email' => $username . '@example.invalid', 'lang' => 'en', 'timezone' => 'Europe/Moscow',
        'maildisplay' => 0], true, false);
    $DB->insert_record('local_kbacorp_member', (object)['companyid' => $cid, 'userid' => $uid, 'membertype' => 'employee',
        'isemployee' => 1, 'ismanager' => 0, 'isdepartmentmanager' => 0, 'ishr' => 0,
        'timecreated' => time(), 'timemodified' => time()]);
    $users[] = (int)$uid;
}
calendar::save_settings($company, (int)$admin->id, true, '1111100', 720, 0);
// Same fixture step as the PHPUnit test: the calendar is in force from before the report day.
$DB->set_field('local_kbacompany_rptcalendar', 'enabledfrom', '2026-01-01', ['companyuuid' => $company]);

$count = static function() use ($DB, $users, $admin): array {
    [$in, $params] = $DB->get_in_or_equal(array_merge($users, [(int)$admin->id]), SQL_PARAMS_NAMED);
    return ['notifications' => $DB->count_records_select('local_kbacompany_commnotif',
            "kind = :k AND userid {$in}", ['k' => reminder::KIND] + $params),
        'messages' => $DB->count_records_select('notifications',
            "component = 'local_kbacompany' AND eventtype = :k AND useridto {$in}", ['k' => reminder::KIND] + $params),
        'admin' => $DB->count_records('local_kbacompany_commnotif', ['kind' => reminder::KIND, 'userid' => (int)$admin->id])];
};
// Wednesday 25.11.2026 09:00 Moscow: inside the window of Tuesday's report (deadline 12:00).
$morning = (new DateTimeImmutable('2026-11-25 09:00', new DateTimeZone('Europe/Moscow')))->getTimestamp();
$out['before'] = $count();
$out['run1'] = reminder::run_due($morning);
$out['after_run1'] = $count();
$out['run2'] = reminder::run_due($morning);
$out['run3_later_same_morning'] = reminder::run_due($morning + 7200);
$out['after_repeats'] = $count();
// The registered scheduled task itself, executed twice at real time: the second run adds nothing.
// Its two mtrace() counter lines are the only stdout; the rehearsal checks them strictly.
$task->execute();
$out['after_task1'] = $count();
$task->execute();
$out['after_task2'] = $count();
set_config('dailyreports_enabled', $out['enabled_before'] ? 1 : 0, 'local_kbacompany');

$sent = count($users);
if ($out['run1']['sent'] !== $sent || $out['run1']['failed'] !== 0) { $fail('first run did not remind each member once'); }
if ($out['after_run1']['notifications'] - $out['before']['notifications'] !== $sent ||
        $out['after_run1']['messages'] - $out['before']['messages'] !== $sent) { $fail('first run rows/messages mismatch'); }
if ($out['run2']['sent'] !== 0 || $out['run3_later_same_morning']['sent'] !== 0) { $fail('repeated run sent again'); }
if ($out['after_repeats'] !== $out['after_run1']) { $fail('repeated run changed notifications or messages'); }
if ($out['after_task2'] !== $out['after_task1']) { $fail('second scheduled task execution duplicated'); }
if ($out['after_task2']['admin'] !== 0) { $fail('a non-member administrator was reminded'); }
$out['status'] = 'PASS';
if (file_put_contents($evidencefile, json_encode($out, JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR), LOCK_EX) === false) {
    $fail('evidence file could not be written');
}
