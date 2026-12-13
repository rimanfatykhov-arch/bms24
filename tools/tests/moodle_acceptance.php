<?php
/** Disposable full Moodle install/upgrade acceptance. No remote/server targets. */
declare(strict_types=1);

function required_env(string $name): string {
    $value = getenv($name);
    if ($value === false || $value === '') { throw new RuntimeException('Missing environment: ' . $name); }
    return $value;
}
function inside(string $path, string $parent): bool {
    return strpos($path, rtrim($parent, DIRECTORY_SEPARATOR) . DIRECTORY_SEPARATOR) === 0;
}
function write_json(string $path, array $data): void {
    file_put_contents($path, json_encode($data, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR) . "\n");
}
function command(array $args, string $cwd, string $log): int {
    $started = microtime(true);
    $cpu = getrusage(1);
    $process = proc_open($args, [0 => ['file', '/dev/null', 'r'],
        1 => ['file', $log, 'w'], 2 => ['redirect', 1]], $pipes, $cwd);
    if (!is_resource($process)) { throw new RuntimeException('Cannot start test process'); }
    $code = proc_close($process);
    $after = getrusage(1);
    $seconds = static function(array $r): float {
        return ($r['ru_utime.tv_sec'] + $r['ru_stime.tv_sec']) +
            ($r['ru_utime.tv_usec'] + $r['ru_stime.tv_usec']) / 1000000;
    };
    // Labels only: command arguments can contain synthetic passwords.
    file_put_contents(dirname($log) . '/timings.jsonl', json_encode([
        'label'=>basename($log), 'started_epoch'=>$started, 'wall_seconds'=>microtime(true)-$started,
        'child_cpu_seconds'=>$seconds($after)-$seconds($cpu), 'exit_code'=>$code,
        'dbtype'=>getenv('DBTYPE'), 'sha'=>getenv('GITHUB_SHA') ?: null,
    ], JSON_THROW_ON_ERROR) . "\n", FILE_APPEND | LOCK_EX);
    if ($code !== 0 && is_file($log)) {
        echo 'FAIL log tail: ' . basename($log) . "\n";
        $lines = file($log);
        echo implode('', array_slice($lines, -80));
    }
    return $code;
}
function must_command(array $args, string $cwd, string $log): void {
    if (command($args, $cwd, $log) !== 0) { throw new RuntimeException('Command failed; see ' . basename($log)); }
}

$runner = realpath(required_env('RUNNER_TEMP'));
$testroot = realpath(required_env('TEST_ROOT'));
if (!$runner || !$testroot || !inside($testroot, $runner) || is_link(required_env('TEST_ROOT')) ||
        required_env('DBHOST') !== '127.0.0.1' || !in_array(required_env('DBTYPE'), ['mariadb', 'mysqli'], true)) {
    throw new RuntimeException('Unsafe acceptance environment');
}
$mode = $argv[1] ?? '';

// Child processes load only the scratch config created by the parent driver.
if (in_array($mode, ['seed', 'verify', 'snapshot', 'corporate-seed', 'corporate-verify'], true)) {
    $core = realpath($argv[2] ?? '');
    $output = $argv[3] ?? '';
    if (!$core || !inside($core, $testroot) || !inside($output, $testroot)) {
        throw new RuntimeException('Unsafe scratch path');
    }
    define('CLI_SCRIPT', true);
    require $core . '/config.php';
    if ($CFG->dbhost !== '127.0.0.1' || !preg_match('/^bmsci_[a-f0-9]{10}_[a-z0-9]+$/D', $CFG->dbname)) {
        throw new RuntimeException('Refusing non-disposable database');
    }
    if (strpos($mode, 'corporate-') === 0) {
        require_once(__DIR__ . '/adr0005_data.php');
        if ($mode === 'corporate-seed') {
            adr0005_seed();
            write_json($output, adr0005_data_digest());
        } else {
            $expected = json_decode(file_get_contents($output), true, 512, JSON_THROW_ON_ERROR);
            if ($expected !== adr0005_data_digest()) { throw new RuntimeException('Corporate rows/counts changed'); }
        }
        echo "PASS Corporate all-table row counts and content hashes; synthetic two-company data\n";
        exit(0);
    }
    if ($mode === 'snapshot') {
        $tables = [];
        foreach (['kbacompany', 'kbacorporate'] as $plugin) {
            $xml = simplexml_load_file($core . '/local/' . $plugin . '/db/install.xml');
            foreach ($xml->TABLES->TABLE as $table) {
                $name = (string)$table['NAME'];
                $columns = [];
                foreach ($DB->get_columns($name, false) as $field => $column) {
                    $columns[$field] = ['meta_type' => $column->meta_type, 'max_length' => $column->max_length,
                        'scale' => $column->scale, 'not_null' => $column->not_null,
                        'default_value' => $column->default_value, 'auto_increment' => $column->auto_increment];
                }
                ksort($columns);
                $indexes = [];
                foreach ($DB->get_indexes($name, false) as $index) {
                    $indexes[] = ['unique' => (bool)$index['unique'], 'columns' => array_values($index['columns'])];
                }
                usort($indexes, static function($a, $b) { return strcmp(json_encode($a), json_encode($b)); });
                $tables[$name] = ['columns' => $columns, 'indexes' => $indexes];
            }
        }
        ksort($tables);
        $snapshot = ['versions' => ['local_kbacompany' => get_config('local_kbacompany', 'version'),
            'local_kbacorporate' => get_config('local_kbacorporate', 'version')], 'tables' => $tables];
        if (getenv('CORPORATE_PROFILE') === 'repaired2613') {
            require_once(__DIR__ . '/adr0005_physical.php');
            $snapshot['physical'] = adr0005_physical_snapshot();
        }
        write_json($output, $snapshot);
        echo 'PASS plugin schema snapshot: ' . count($tables) . " tables\n";
        exit(0);
    }
    if ($mode === 'seed') {
        $fixtures = [];
        $dbman = $DB->get_manager();
        $reportuuids = [];
        $versionuuids = [];
        $reporttables = array_values(array_filter(['local_kbacompany_dreport', 'local_kbacompany_dreportver',
                'local_kbacompany_dreportset', 'local_kbacompany_dreportcc'],
            static function(string $t) use ($dbman): bool { return $dbman->table_exists($t); }));
        foreach (array_merge(['local_kbacompany_task', 'local_kbacompany_deviation', 'local_kbacompany_doc',
                'local_kbacompany_member', 'local_kbacompany_empcomp'], $reporttables) as $table) {
            $columns = $DB->get_columns($table, false);
            foreach (['aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'] as $tenant) {
                $row = new stdClass();
                foreach ($columns as $name => $column) {
                    if ($column->auto_increment || !$column->not_null || $column->default_value !== null) { continue; }
                    $row->$name = in_array($column->meta_type, ['I', 'N', 'F', 'R', 'L'], true) ? 0 : '';
                }
                $row->companyuuid = $tenant;
                if (isset($columns['uuid'])) {
                    $hex = bin2hex(random_bytes(16));
                    $row->uuid = substr($hex, 0, 8) . '-' . substr($hex, 8, 4) . '-4' . substr($hex, 13, 3) .
                        '-8' . substr($hex, 17, 3) . '-' . substr($hex, 20, 12);
                }
                foreach (['starttime' => '09:15', 'duetime' => '17:20', 'executionstatus' => 'inprogress'] as $field => $value) {
                    if (isset($columns[$field])) { $row->$field = $value; }
                }
                if ($table === 'local_kbacompany_doc') {
                    $row->revision = 1;
                    $row->status = 'superseded';
                    $row->code = 'PRESERVE-' . substr($tenant, 0, 8);
                    $row->title = 'Synthetic published history';
                    $row->content = 'Original published content';
                    $row->doctype = 'procedure';
                }
                if ($table === 'local_kbacompany_dreport') {
                    $row->userid = 2;
                    $row->reportday = '2026-11-20';
                    $row->timezone = 'Europe/Moscow';
                    $row->status = 'submitted';
                    $row->revision = 1;
                    $row->timecreated = 1763625600;
                    $row->timemodified = 1763629200;
                }
                if ($table === 'local_kbacompany_dreportver' || $table === 'local_kbacompany_dreportcc') {
                    // Linked to this tenant's seeded report so the unique report/version keys stay distinct.
                    $row->reportuuid = $reportuuids[$tenant];
                }
                if ($table === 'local_kbacompany_dreportver') {
                    $row->versionno = 1;
                }
                if ($table === 'local_kbacompany_dreportcc') {
                    $row->versionuuid = $versionuuids[$tenant];
                    $row->userid = 2;
                }
                if ($table === 'local_kbacompany_empcomp') {
                    $row->currentlevel = 2;
                    $row->evidence = 'Synthetic competency evidence';
                }
                $id = $DB->insert_record($table, $row);
                if ($table === 'local_kbacompany_dreport') { $reportuuids[$tenant] = $row->uuid; }
                if ($table === 'local_kbacompany_dreportver') { $versionuuids[$tenant] = $row->uuid; }
                $actual = (array)$DB->get_record($table, ['id' => $id], '*', MUST_EXIST);
                $fixtures[] = ['table' => $table, 'id' => $id, 'row' => $actual];
                if ($table === 'local_kbacompany_doc') {
                    $row->revision = 2;
                    $row->status = 'effective';
                    $row->supersedesrevision = 1;
                    $row->content = 'Current published content';
                    $id = $DB->insert_record($table, $row);
                    $fixtures[] = ['table' => $table, 'id' => $id,
                        'row' => (array)$DB->get_record($table, ['id' => $id], '*', MUST_EXIST)];
                }
            }
        }
        write_json($output, $fixtures);
        echo 'PASS seeded ' . count($fixtures) . " synthetic task/deviation/document-history/membership/competency/daily-report rows across two tenant UUIDs; not an ACL test\n";
        exit(0);
    }
    $fixtures = json_decode(file_get_contents($output), true, 512, JSON_THROW_ON_ERROR);
    foreach ($fixtures as $fixture) {
        $actual = (array)$DB->get_record($fixture['table'], ['id' => $fixture['id']], '*', MUST_EXIST);
        foreach ($fixture['row'] as $field => $value) {
            if ($actual[$field] !== $value && !($actual[$field] !== null && $value !== null && (string)$actual[$field] === (string)$value)) {
                throw new RuntimeException('Preserved fixture changed: ' . $fixture['table'] . '.' . $field);
            }
        }
        $expected = $fixture['table'] === 'local_kbacompany_task' ? ['starttime' => '', 'duetime' => ''] :
            ($fixture['table'] === 'local_kbacompany_deviation' ? ['executionstatus' => 'pending'] : []);
        foreach ($expected as $field => $default) {
            if (!array_key_exists($field, $fixture['row']) && (!isset($actual[$field]) || $actual[$field] !== $default)) {
                throw new RuntimeException('New field default incorrect: ' . $field);
            }
        }
    }
    echo "PASS preserved synthetic two-tenant data and new-column defaults\n";
    exit(0);
}
if ($mode !== 'run') { throw new RuntimeException('Expected run|seed|verify|snapshot'); }
$profile = getenv('MOODLE_ACCEPTANCE_PROFILE') ?: 'full';
if (!in_array($profile, ['full', 'standard'], true)) { throw new RuntimeException('Unknown acceptance profile'); }
$standard = $profile === 'standard';
if ($standard && getenv('CORPORATE_PROFILE') !== 'repaired2613') {
    throw new RuntimeException('STANDARD requires the deployed repaired Corporate pair');
}
$source = realpath(required_env('MOODLE_ROOT'));
$candidate = realpath(required_env('CANDIDATE_ROOT'));
if (!$source || !$candidate || inside($testroot, $source) || inside($testroot, $candidate)) {
    throw new RuntimeException('Scratch root must be separate from source trees');
}
if (!is_file($source . '/admin/cli/install_database.php') || is_file($source . '/config.php')) {
    throw new RuntimeException('Expected unconfigured complete Moodle core checkout');
}
$logs = $testroot . '/evidence';
if (file_exists($logs)) { throw new RuntimeException('Use a new TEST_ROOT; previous run exists'); }
mkdir($logs, 0700, true);
$runid = bin2hex(random_bytes(5));
$port = filter_var(required_env('DBPORT'), FILTER_VALIDATE_INT);
if (!$port || $port < 1 || $port > 65535) { throw new RuntimeException('Invalid database port'); }
mysqli_report(MYSQLI_REPORT_ERROR | MYSQLI_REPORT_STRICT);
$connection = new mysqli('127.0.0.1', required_env('DBUSER'), required_env('DBPASS'), '', $port);
$dbversion = $connection->server_info;
$versioncomment = $connection->query('SELECT @@version_comment')->fetch_row()[0];
if ((required_env('DBTYPE') === 'mariadb') !== (stripos($dbversion, 'MariaDB') !== false)) {
    throw new RuntimeException('Actual database engine differs from requested profile');
}
if (required_env('DBTYPE') === 'mysqli' && stripos($versioncomment, 'Percona') === false) {
    throw new RuntimeException('mysqli acceptance profile requires actual Percona server');
}
$main = '740fce16db15bb3551071cc11fe584c680fd738d';
$import = 'eccc1eb221df90675067b1011e986702d96a4985';
$functional = 'd4887103c13f45c42b73b455a95dba142d7ba116';
$retained2613 = getenv('CORPORATE_PROFILE') === 'retained2613';
$repaired2613 = getenv('CORPORATE_PROFILE') === 'repaired2613';
$productionprofile = $retained2613 || $repaired2613;
$corporate2613 = '687c230595bce020fc001db91b3aac276f0fee7d';
$materialized = $testroot . '/corporate2613-repaired';
if ($repaired2613) {
    must_command(['python3', $candidate . '/tools/build_corporate2613.py', '--output', $materialized],
        $candidate, $logs . '/corporate-build.log');
    copy($materialized . '/IDENTITY.json', $logs . '/corporate-identity.json');
    foreach (glob($materialized . '/*.zip') as $artifact) { copy($artifact, $logs . '/' . basename($artifact)); }
}
$report = ['run_id' => $runid, 'php' => PHP_VERSION, 'dbtype' => required_env('DBTYPE'),
    'database_server' => $dbversion, 'database_version_comment' => $versioncomment,
    'scope' => 'isolated Moodle core plus local_kbacompany/local_kbacorporate only',
    'scenarios' => [], 'phpunit' => [], 'schema_comparison' => [],
    'not_covered' => ['browser/UI', 'production/staging deployment', 'full sibling-plugin distribution', 'backup/restore']];
$report['acceptance_profile'] = $profile;
$report['release_permission'] = 'NONE: owner approval and mandatory FULL remain required';
$report['corporate_profile'] = $retained2613 ? 'exact retained2613' : 'diagnostic0901';
$report['corporate_source'] = $retained2613 ? $corporate2613 : 'candidate working tree';
if ($repaired2613) {
    $report['corporate_profile'] = 'selective repaired2613';
    $report['corporate_source'] = json_decode(file_get_contents($materialized . '/IDENTITY.json'), true);
}
$self = __FILE__;
$fresh = null;
$scenarios = ['fresh' => null, 'from1645' => $main, 'from1879' => $import,
        'from0890' => 'e06cc96e2933e9142c1d51d2fcfa06b159737718',
        'from0900' => '5c59057cb7af3fd545cd661bb7c2b3daa5ae7cd9',
        'from0901' => '1146e1bc330621ffcfa7dcb3881a2188110904c8',
        'from0804' => $functional,
        'frompr530902' => '28a60d010d8c59fd301a2bf1b2df628e38fb79dc',
        'frompr560902' => '1ced6b88e5933bb8d63aa1806411ac4d8a6a5443',
        'frompr570903' => '1bfa75bf439e8cf45725c2c3bb69ca01b543fb01',
        'frompr580904' => 'd3a16c3d08b9b10ac7edc32658157aa7f237e9a0',
        'frompr590905' => '2446347adf26ebb9e1520414a65c89e930dadba2',
        'frompr650906' => '4e5482df3d5bd8fd4cc604c070ed8728e7c0fc17',
        'frompr671001' => '34763fd4b8980d36bf6de0a309a7737693e9e3dc',
        // Published source (#197 head 48eba88, ZIP SHA256 22c541a7…b4b9e, local_kbacompany 2026112301; Codex task in
        // #172, 27.11.2026): daily-report rows seeded there must survive the R5a upgrade unchanged, and the upgraded
        // schema must equal a fresh install.
        'fromprod2026112301' => '48eba88dbccf37f826e57a35636e11bdade12b32',
        // Published production source after R5a (#172 head 6cd6c35 = main 74e00c4, local_kbacompany 2026112400):
        // the R5c step 2026112400 -> 2026112401 registers only a task and a message provider; seeded rows and the
        // schema must stay unchanged, the upgraded schema must equal a fresh install, and a repeat is a no-op.
        'fromprod2026112400' => '6cd6c3553fb49958c14a73248b9cc6cbedd8b9f7'];
if ($productionprofile) { $scenarios = ['fresh'=>null, 'fromprod1878'=>'a87252b642e5796c6d84105dd448d51d9a5b5241']; }
if ($standard) {
    $report['not_covered'][] = 'historical upgrades and full PHPUnit suites (separate mandatory FULL)';
    $scenarios = ['fresh'=>null];
}
foreach ($scenarios as $name => $historical) {
    $scenario = $testroot . '/' . $name;
    $core = $scenario . '/core';
    $entry = ['status' => 'FAIL', 'steps' => [], 'bms_source' => $historical ?? 'candidate working tree',
        'corporate_source' => in_array($historical, [$import, $functional], true) ? $main : ($historical ?? 'candidate working tree')];
    if ($retained2613) { $entry['corporate_source'] = $corporate2613; }
    if ($repaired2613) { $entry['corporate_source'] = $historical ? $corporate2613 : $report['corporate_source']; }
    if (in_array($historical, [$import, $functional], true)) {
        $entry['note'] = 'Reconstructed dependency pair: standalone BMS source uses Corporate from main1645 SHA; not live stage Corporate2613.';
    }
    try {
        mkdir($core, 0700, true);
        must_command(['cp', '-a', $source . '/.', $core], $testroot, $logs . '/' . $name . '-copy-core.log');
        foreach (['kbacompany', 'kbacorporate'] as $plugin) {
            if (file_exists($core . '/local/' . $plugin)) { throw new RuntimeException('Core source already contains candidate plugin'); }
            $ref = $plugin === 'kbacorporate' && in_array($historical, [$import, $functional], true) ? $main : $historical;
            if ($productionprofile && $plugin === 'kbacorporate') { $ref = ($retained2613 || $historical) ? $corporate2613 : null; }
            if ($ref) {
                $tar = $scenario . '/' . $plugin . '.tar';
                must_command(['git', '-C', $candidate, 'archive', '--format=tar', '--output=' . $tar, $ref,
                    'local/' . $plugin], $candidate, $logs . '/' . $name . '-' . $plugin . '-archive.log');
                must_command(['tar', '-xf', $tar, '-C', $core], $testroot, $logs . '/' . $name . '-' . $plugin . '-extract.log');
            } else {
                $pluginsource = $repaired2613 && $plugin === 'kbacorporate' ? $materialized : $candidate;
                must_command(['cp', '-a', $pluginsource . '/local/' . $plugin, $core . '/local/'], $testroot,
                    $logs . '/' . $name . '-' . $plugin . '-copy.log');
            }
        }
        $dbname = 'bmsci_' . $runid . '_' . $name;
        $phpunitname = 'bmsci_' . $runid . '_unit';
        $dbstarted = microtime(true);
        $connection->query('CREATE DATABASE `' . $dbname . '` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci');
        if ($name === 'fresh') {
            $connection->query('CREATE DATABASE `' . $phpunitname . '` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci');
        }
        file_put_contents($logs . '/timings.jsonl', json_encode([
            'label'=>$name . '-create-databases', 'started_epoch'=>$dbstarted,
            'wall_seconds'=>microtime(true)-$dbstarted, 'child_cpu_seconds'=>null,
            'dbtype'=>getenv('DBTYPE'), 'exit_code'=>0, 'sha'=>getenv('GITHUB_SHA') ?: null,
        ], JSON_THROW_ON_ERROR) . "\n", FILE_APPEND | LOCK_EX);
        mkdir($scenario . '/data', 0700);
        mkdir($scenario . '/phpunitdata', 0700);
        $config = ['dbtype' => required_env('DBTYPE'), 'dblibrary' => 'native', 'dbhost' => '127.0.0.1',
            'dbname' => $dbname, 'dbuser' => required_env('DBUSER'), 'dbpass' => required_env('DBPASS'),
            'prefix' => 'mdl_', 'dboptions' => ['dbpersist' => false, 'dbport' => $port, 'dbsocket' => '',
                'dbcollation' => 'utf8mb4_unicode_ci'], 'wwwroot' => $standard ? 'http://127.0.0.1:8080' : 'http://127.0.0.1.invalid/' . $name,
            'dataroot' => $scenario . '/data', 'admin' => 'admin', 'directorypermissions' => 0700,
            'phpunit_prefix' => 'pht_', 'phpunit_dataroot' => $scenario . '/phpunitdata',
            'phpunit_dbname' => $phpunitname, 'passwordpolicy' => 0,
            'noemailever' => true, 'upgradekey' => bin2hex(random_bytes(16))];
        $text = "<?php\nunset(\$CFG);\nglobal \$CFG;\n\$CFG = new stdClass();\n";
        foreach ($config as $key => $value) { $text .= '$CFG->' . $key . ' = ' . var_export($value, true) . ";\n"; }
        $text .= "require_once(__DIR__ . '/lib/setup.php');\n";
        file_put_contents($core . '/config.php', $text);
        chmod($core . '/config.php', 0600);
        $step = static function(string $label, array $args) use (&$entry, $core, $logs, $name): bool {
            $code = command($args, $core, $logs . '/' . $name . '-' . $label . '.log');
            $entry['steps'][$label] = ['status' => $code === 0 ? 'PASS' : 'FAIL', 'exit_code' => $code];
            echo $name . '/' . $label . ': ' . ($code === 0 ? 'PASS' : 'FAIL') . "\n";
            return $code === 0;
        };
        if (!$step('install', [PHP_BINARY, $core . '/admin/cli/install_database.php', '--agree-license',
                '--adminuser=admin', '--adminpass=' . bin2hex(random_bytes(20)), '--adminemail=ci@example.invalid',
                '--fullname=BMS isolated acceptance', '--shortname=BMSCI', '--lang=en'])) {
            throw new RuntimeException('Full Moodle installation failed');
        }
        if ($name === 'fresh') { $fresh = $core; }
        if ($retained2613 || ($repaired2613 && $historical)) {
            $step('corporate-source-before', [PHP_BINARY, $candidate . '/tools/tests/verify_corporate2613.php',
                $core . '/local/kbacorporate', $candidate . '/docs/release/corporate2613-manifest.json']);
        }
        if ($name === 'fromprod1878') {
            $step('production-schema-model', [PHP_BINARY, $candidate . '/tools/tests/production1878_schema.php',
                $core, $candidate, $logs . '/production1878-schema-model.json']);
        }
        if ($repaired2613 && $name === 'fromprod1878') {
            // Preserve the original CLI FAIL as an observation. Only the exact
            // pinned known historical output is accepted as a baseline, never as
            // a candidate result. Source and complete metadata model must PASS.
            $raw = command([PHP_BINARY, $core . '/admin/cli/check_database_schema.php'], $core,
                $logs . '/' . $name . '-historical-schema.log');
            $hash = hash_file('sha256', $logs . '/' . $name . '-historical-schema.log');
            $known = $raw === 1 && $hash === '6c4903f85dc481cf56f747600657e39c48a4e8c175f4a16d0f03f704f25c2d0d'
                && ($entry['steps']['corporate-source-before']['status'] ?? '') === 'PASS'
                && ($entry['steps']['production-schema-model']['status'] ?? '') === 'PASS';
            $entry['observations']['historical-schema'] = ['status'=>$raw === 0 ? 'PASS' : 'FAIL',
                'exit_code'=>$raw, 'sha256'=>$hash, 'meaning'=>'Known pre-upgrade defects, not candidate acceptance'];
            $entry['steps']['historical-schema-known-defects'] = ['status'=>$known ? 'PASS' : 'FAIL'];
        } else {
            $step('historical-schema', [PHP_BINARY, $core . '/admin/cli/check_database_schema.php']);
        }
        if ($repaired2613) {
            $step('corporate-seed', [PHP_BINARY, $self, 'corporate-seed', $core, $scenario . '/corporate-data.json']);
        }
        $seeded = $step('seed', [PHP_BINARY, $self, 'seed', $core, $scenario . '/fixtures.json']);
        if ($repaired2613 && $historical) {
            $step('corporate-before-snapshot', [PHP_BINARY, $self, 'snapshot', $core, $scenario . '/before-schema.json']);
        }
        if ($historical) {
            foreach (['kbacompany', 'kbacorporate'] as $plugin) {
                // The installed2613 tree must never be replaced with the0901 control.
                if ($retained2613 && $plugin === 'kbacorporate') { continue; }
                // Rename only our disposable historical copy; never delete source or user files.
                rename($core . '/local/' . $plugin, $scenario . '/historical-' . $plugin);
                $pluginsource = $repaired2613 && $plugin === 'kbacorporate' ? $materialized : $candidate;
                must_command(['cp', '-a', $pluginsource . '/local/' . $plugin, $core . '/local/'], $testroot,
                    $logs . '/' . $name . '-' . $plugin . '-candidate.log');
            }
            if (!$step('upgrade', [PHP_BINARY, $core . '/admin/cli/upgrade.php', '--non-interactive'])) {
                throw new RuntimeException('Actual Moodle upgrade failed');
            }
            if ($name === 'fromprod2026112301' || $name === 'fromprod2026112400') {
                // Safe repeat: a second upgrade run over the upgraded site must be a clean no-op.
                $step('upgrade-repeat', [PHP_BINARY, $core . '/admin/cli/upgrade.php', '--non-interactive']);
                // R5c: the reminder task is registered by the upgrade and runs through the real Moodle scheduled-task
                // runner, twice in a row. The CLI exits 0 even when a task throws, so the log must say it completed.
                foreach ([1, 2] as $run) {
                    $label = 'cron-dailyreport-reminder-' . $run;
                    $log = $logs . '/' . $name . '-' . $label . '.log';
                    $code = command([PHP_BINARY, $core . '/admin/cli/scheduled_task.php',
                        '--execute=\local_kbacompany\task\send_daily_report_reminders'], $core, $log);
                    $text = is_file($log) ? (string)file_get_contents($log) : '';
                    $ok = $code === 0 && strpos($text, 'Scheduled task complete') !== false
                        && strpos($text, 'Scheduled task failed') === false;
                    $entry['steps'][$label] = ['status' => $ok ? 'PASS' : 'FAIL', 'exit_code' => $code];
                    echo $name . '/' . $label . ': ' . ($ok ? 'PASS' : 'FAIL') . "
";
                }
            }
        }
        $step('candidate-schema', [PHP_BINARY, $core . '/admin/cli/check_database_schema.php']);
        if ($seeded) { $step('verify-data', [PHP_BINARY, $self, 'verify', $core, $scenario . '/fixtures.json']); }
        $step('snapshot', [PHP_BINARY, $self, 'snapshot', $core, $scenario . '/schema.json']);
        if ($repaired2613 && $historical && is_file($scenario . '/before-schema.json')) {
            // Full physical/logical approved-delta comparison runs below against fresh.
            copy($scenario . '/before-schema.json', $logs . '/fromprod1878-before-schema.json');
        }
        if ($repaired2613) {
            $step('corporate-data-preserved', [PHP_BINARY, $self, 'corporate-verify', $core, $scenario . '/corporate-data.json']);
        }
        $step('repeat-upgrade', [PHP_BINARY, $core . '/admin/cli/upgrade.php', '--non-interactive']);
        if ($retained2613) {
            $step('corporate-source-after', [PHP_BINARY, $candidate . '/tools/tests/verify_corporate2613.php',
                $core . '/local/kbacorporate', $candidate . '/docs/release/corporate2613-manifest.json']);
        }
        if ($repaired2613) {
            $step('corporate-repaired-source-after', ['python3', $candidate . '/tools/build_corporate2613.py',
                '--verify', $core . '/local/kbacorporate']);
        }
        if ($seeded) { $step('verify-repeat', [PHP_BINARY, $self, 'verify', $core, $scenario . '/fixtures.json']); }
        if ($repaired2613) {
            $step('corporate-repeat-data-preserved', [PHP_BINARY, $self, 'corporate-verify', $core, $scenario . '/corporate-data.json']);
        }
        $step('repeat-snapshot', [PHP_BINARY, $self, 'snapshot', $core, $scenario . '/schema-repeat.json']);
        if (is_file($scenario . '/schema.json') && is_file($scenario . '/schema-repeat.json')) {
            $entry['steps']['repeat-schema-equality'] = ['status' =>
                file_get_contents($scenario . '/schema.json') === file_get_contents($scenario . '/schema-repeat.json') ? 'PASS' : 'FAIL'];
        }
        $entry['status'] = count(array_filter($entry['steps'], static function($s) { return $s['status'] !== 'PASS'; })) ? 'FAIL' : 'PASS';
    } catch (Throwable $e) {
        $entry['error'] = $e->getMessage();
        echo $name . ': FAIL (see report/logs)' . "\n";
    }
    $report['scenarios'][$name] = $entry;
    foreach (['schema.json', 'schema-repeat.json', 'fixtures.json', 'corporate-data.json'] as $artifact) {
        if (is_file($scenario . '/' . $artifact)) { copy($scenario . '/' . $artifact, $logs . '/' . $name . '-' . $artifact); }
    }
    write_json($logs . '/report.json', $report);
}

foreach (array_diff(array_keys($scenarios), ['fresh']) as $name) {
    $a = $testroot . '/fresh/schema.json';
    $b = $testroot . '/' . $name . '/schema.json';
    if ($repaired2613) {
        $result = command(['python3', $candidate . '/tools/adr0005_schema_policy.py',
            '--fresh', $a, '--before', $logs . '/fromprod1878-before-schema.json', '--after', $b,
            '--model', $logs . '/production1878-schema-model.json', '--output', $logs . '/adr0005-policy.json'],
            $candidate, $logs . '/adr0005-policy.log');
        $report['schema_comparison'][$name] = $result === 0 ? 'PASS' : 'FAIL';
    } else {
        $report['schema_comparison'][$name] = !is_file($a) || !is_file($b) ? 'NOT RUN' :
            (file_get_contents($a) === file_get_contents($b) ? 'PASS' : 'FAIL');
    }
}

// Independent from historical upgrade results. Initialization uses a fourth database.
if ($fresh) {
    $code = command([PHP_BINARY, $fresh . '/admin/tool/phpunit/cli/init.php'], $fresh, $logs . '/phpunit-init.log');
    $report['phpunit']['init'] = $code === 0 ? 'PASS' : 'FAIL';
    // Reproduce the pinned PR67 renderer failure in disposable Moodle, then restore
    // candidate bytes before every focused/full test. Expected RED is evidence only.
    $report['manager_workspace_reproduction'] = ['status'=>'NOT RUN'];
    if ($code === 0) {
        $relative = 'local/kbacompany/classes/local/task_ui_service.php';
        $target = $fresh . '/' . $relative;
        $original = file_get_contents($target);
        $baseline = $logs . '/manager-workspace-baseline.php';
        $baselinejunit = $logs . '/manager-workspace-baseline.xml';
        $basesha = '34763fd4b8980d36bf6de0a309a7737693e9e3dc';
        try {
            must_command(['git', '-C', $candidate, 'show', $basesha . ':' . $relative], $candidate, $baseline);
            if (file_put_contents($target, file_get_contents($baseline)) === false) {
                throw new RuntimeException('Cannot install reproduction renderer');
            }
            $red = command([PHP_BINARY, $fresh . '/vendor/bin/phpunit', '--configuration', $fresh . '/phpunit.xml',
                '--filter', '::test_non_manager_never_receives_manager_workspace$',
                '--log-junit', $baselinejunit,
                $fresh . '/local/kbacompany/tests/task_manager_workspace1853_test.php'], $fresh,
                $logs . '/manager-workspace-baseline.log');
            $xml = is_file($baselinejunit) ? simplexml_load_file($baselinejunit) : false;
            $cases = $xml ? $xml->xpath('//testcase') : [];
            $expectedred = $red === 1 && count($cases) === 1 && isset($cases[0]->failure)
                && !isset($cases[0]->error) && !isset($cases[0]->skipped)
                && strpos((string)$cases[0]->failure, 'display=manager') !== false;
            $report['manager_workspace_reproduction'] = ['status'=>$expectedred ? 'PASS' : 'FAIL',
                'meaning'=>'Pinned baseline must fail the unchanged non-manager assertion',
                'source_sha'=>$basesha, 'renderer_sha256'=>hash_file('sha256', $baseline), 'exit_code'=>$red];
        } finally {
            if (file_put_contents($target, $original) === false || hash_file('sha256', $target) !== hash('sha256', $original)) {
                throw new RuntimeException('Candidate renderer restoration failed');
            }
        }
    }
    // Run focused files in separate PHP processes before broad legacy discovery.
    $focused = ['schema_parity_2026110890_test', 'ordered_index_2026110900_test', 'pr48_tenant_isolation_test',
        'privacy_provider_test', 'kbacorporate_impl_task_provider_test', 'membership_revocation_test'];
    foreach (glob($fresh . '/local/kbacompany/tests/communication*_test.php') as $file) {
        $focused[] = basename($file, '.php');
    }
    foreach (['task_manager_workspace1853_test', 'task_manager_access_regression_test', 'task_execution_analytics_test',
            'battle_plan_management_overview_service_test', 'indicator_registry_service_test', 'market_model_service_test', 'task_rc30_acceptance1864_test', 'task_rc30_cli_response1866_test',
            'task_rc30_report_comparison1867_test', 'competency_review_queue_test',
            'employee_development_courses_test', 'employee_competency_profile_service_test',
            'role_intelligence_service_test', 'role_readiness_view_test', 'company_core_test',
            'deviation_service_test', 'task_service_test', 'battle_plan_service_test',
            'task_batch_actions1842_test', 'task_deadlines1843_test', 'task_membership_regression_test',
            'task_kanban1846_test', 'task_kanban1850_test',
            'design_service_test', 'document_service_test', 'semantic_service_test', 'company_employee_sync_service_test',
            'rc30_integrated_access_test'] as $test) {
        $focused[] = $test;
    }
    if ($standard) {
        // Fixed benchmark allowlist; never user-supplied filters or automatic security skips.
        $focused = ['communication_service_test', 'communication_center_service_test',
            'communication_live_service_test', 'task_service_test',
            'membership_revocation_test', 'pr48_tenant_isolation_test',
            'task_manager_workspace1853_test', 'task_manager_access_regression_test',
            // ADR-0009 R0: daily reports navigation and the updated recurring-route order contract.
            'bms_daily_reports_navigation_test', 'bms_recurring_navigation_test',
            // ADR-0009 R1: saved drafts, idempotent immutable submissions, snapshots, reviewer, isolation.
            'daily_report_store_service_test', 'daily_report_service_test',
            // ADR-0009 R2: version-bound decisions, ratings, rework, reassignment, no self review.
            'daily_report_review_service_test',
            // ADR-0005 fresh default (PR #124 finding P1).
            'corporate_member_default_adr0005_test',
            // ADR-0010: reviewer by org chart, self review at the top, manager visibility, copies.
            'daily_report_reviewer_service_test',
            // R4 (#168): team for the day, scope, filters, revoked members, drafts closed.
            'daily_report_team_service_test',
            // ADR-0011 block 1: monthly summary for managers, read-only, company-scoped.
            'daily_report_summary_service_test',
            // R5a: reporting calendar, exceptions, absences (owner decisions K1-K6).
            'daily_report_calendar_service_test',
            // DOC-W2 Office workspace (the "Incoming" link) and DOC-W3 incoming register.
            'office_workspace_service_test', 'office_incoming_service_test',
            // DOC-W3 review #196: regressions for the six Codex findings (revocation while waiting, stale form,
            // registered date, calendars, identical create key and file uploader in privacy).
            'office_incoming_regression_test',
            // R5b: due states, "due by" and the schedule filter (owner decisions K3, K5).
            'daily_report_due_test',
            // R5c: morning reminder task (owner decision K4).
            'daily_report_reminder_test'];
    }
    foreach ($focused as $test) {
        if ($code !== 0) { $report['phpunit'][$test] = 'NOT RUN'; continue; }
        $exit = command([PHP_BINARY, $fresh . '/vendor/bin/phpunit', '--configuration', $fresh . '/phpunit.xml',
            '--log-junit', $logs . '/' . $test . '-junit.xml',
            $fresh . '/local/kbacompany/tests/' . $test . '.php'], $fresh, $logs . '/' . $test . '.log');
        if ($standard && $exit === 0) {
            $junit = is_file($logs . '/' . $test . '-junit.xml') ?
                simplexml_load_file($logs . '/' . $test . '-junit.xml') : false;
            $cases = $junit ? $junit->xpath('//testcase') : [];
            if (!$cases || $junit->xpath('//skipped|//failure|//error')) { $exit = 1; }
        }
        $report['phpunit'][$test] = $exit === 0 ? 'PASS' : 'FAIL';
        echo $test . ': ' . $report['phpunit'][$test] . "\n";
    }
    foreach ($standard ? [] : ['local_kbacompany', 'local_kbacorporate'] as $component) {
        if ($code !== 0) { $report['phpunit'][$component] = 'NOT RUN'; continue; }
        $exit = command([PHP_BINARY, $fresh . '/vendor/bin/phpunit', '--configuration', $fresh . '/phpunit.xml',
            '--testsuite', $component . '_testsuite', '--log-junit', $logs . '/' . $component . '-junit.xml'],
            $fresh, $logs . '/' . $component . '-phpunit.log');
        $report['phpunit'][$component] = $exit === 0 ? 'PASS' : 'FAIL';
        echo $component . '/phpunit: ' . $report['phpunit'][$component] . "\n";
        // A discovery fatal must not hide all other files. Keep the suite FAIL;
        // these independent runs are additional diagnostic evidence, not a waiver.
        if ($exit !== 0 && !is_file($logs . '/' . $component . '-junit.xml')) {
            $directory = $fresh . '/local/' . substr($component, 6) . '/tests';
            foreach (glob($directory . '/*_test.php') as $file) {
                $label = $component . '-' . basename($file, '.php');
                $result = command([PHP_BINARY, $fresh . '/vendor/bin/phpunit',
                    '--configuration', $fresh . '/phpunit.xml', '--log-junit',
                    $logs . '/' . $label . '-junit.xml', $file], $fresh, $logs . '/' . $label . '.log');
                $report['diagnostic_files'][$component][basename($file)] = $result === 0 ? 'PASS' : 'FAIL';
                echo $label . ': ' . ($result === 0 ? 'PASS' : 'FAIL') . "\n";
            }
        }
    }
} else {
    $report['phpunit'] = ['init' => 'NOT RUN', 'reason' => 'Fresh Moodle installation failed'];
}
$failed = false;
$failed = ($report['manager_workspace_reproduction']['status'] ?? 'NOT RUN') !== 'PASS';
foreach ($report['scenarios'] as $scenario) { $failed = $failed || $scenario['status'] !== 'PASS'; }
foreach ($report['schema_comparison'] as $status) { $failed = $failed || $status !== 'PASS'; }
foreach ($report['phpunit'] as $status) { $failed = $failed || $status !== 'PASS'; }
$report['status'] = $failed ? 'FAIL' : 'PASS';
write_json($logs . '/report.json', $report);
echo json_encode($report, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR) . "\n";
echo ucfirst($profile) . ' isolated acceptance: ' . $report['status'] . "\n";
exit($failed ? 1 : 0);
