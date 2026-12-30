#!/usr/bin/env python3
"""BROWSER tier (RC31): HTTP + real Chromium acceptance on a disposable Moodle site in GitHub Actions.

Installs Moodle with the candidate plugins (MariaDB service, no historical upgrades), creates synthetic companies A/B,
serves the site with the PHP built-in server (outbound requests from the browser are blocked by the scenarios) and runs:
task tab keyboard focus (Pilot 01), attachments in the compact task discussion and the Communication Center incl.
file-only, double submit, CSRF and size limit (Pilot 02), and protected file download for participant / other company /
anonymous / revoked / reopened. Every expectation is evaluated here; PASS/FAIL/NOT RUN + timings to a JSON report.
Env: MOODLE_ROOT, CANDIDATE_ROOT, TEST_ROOT (under RUNNER_TEMP), DBHOST=127.0.0.1, DBPORT, DBUSER, DBPASS.
"""
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent / 'browser'
sys.path.insert(0, str(HERE))
import contract  # noqa: E402


def env(name):
    v = os.environ.get(name, '')
    if not v:
        sys.exit('missing env ' + name)
    return v


runner = Path(env('RUNNER_TEMP')).resolve(); root = Path(env('TEST_ROOT')).resolve()
if runner not in root.parents or env('DBHOST') != '127.0.0.1':
    sys.exit('refusing non-disposable configuration')
core = Path(env('MOODLE_ROOT')).resolve(); cand = Path(env('CANDIDATE_ROOT')).resolve()
public = os.environ.get('BMS53_BROWSER') == '1'
web = core
if public:
    from browser53 import EARLY, early_ok, layout, observe_server
    web = layout(core, cand, root, runner)
evidence = root / 'evidence'; logs = root / 'logs'
for d in (evidence, logs, root / 'data'):
    d.mkdir(parents=True, exist_ok=True)
report = {'tier': 'BROWSER', 'dbtype': os.environ.get('DBTYPE', 'mariadb'), 'timing_s': {}, 'checks': {}, 'scope': 'fresh Moodle 4.1.22 (MariaDB) + candidate plugins, '
          'PHP built-in server, Chromium; synthetic companies/users/files only'}
if public:
    report.update(scope='fresh Moodle 5.3.2 (%s) + Company and Corporate, synthetic data only' % report['dbtype'],
                  servers=[], early_exits={})
cienv = dict(os.environ, BMS_CI_BROWSER='1', EVIDENCE=str(evidence), MOODLE_ROOT=str(core))
server = None


def timed(key, fn):
    t = time.time()
    try:
        result = fn()
        if public and key in EARLY:
            if key in report['early_exits']:
                raise RuntimeError('duplicate browser phase')
            report['early_exits'][key] = result
        return result
    finally:
        report['timing_s'][key] = round(time.time() - t, 1)


def run(args, log, **kw):
    with open(logs / log, 'a') as out:
        return subprocess.run(args, cwd=core, stdout=out, stderr=subprocess.STDOUT, env=cienv, **kw).returncode


def check(name, ok, **detail):
    report['checks'][name] = {'status': 'PASS' if ok else 'FAIL', **detail}
    print('%-42s %s %s' % (name, 'PASS' if ok else 'FAIL', json.dumps(detail, ensure_ascii=False)[:180]), flush=True)


def load(name):
    p = evidence / name
    return json.loads(p.read_text()) if p.exists() else None


def start_server(extra=()):
    global server
    stop_server()
    with open(logs / 'php-server.log', 'a') as out:
        server = subprocess.Popen(['php', *extra, '-S', '127.0.0.1:8080', '-t', str(web)], cwd=core, stdout=out, stderr=out,
                                  env=dict(cienv, PHP_CLI_SERVER_WORKERS='4'), start_new_session=True)
    for _ in range(60):
        try:
            ready = urllib.request.urlopen('http://127.0.0.1:8080/login/index.php', timeout=5).status == 200
        except Exception:
            time.sleep(1)
            continue
        if ready:
            if public:
                report['servers'].append(observe_server(web, server.pid))
            return
    raise RuntimeError('PHP server did not start')


def stop_server():
    global server
    if server:
        # PHP_CLI_SERVER_WORKERS forks workers: stop the whole process group, then wait until the port is free.
        try: os.killpg(server.pid, signal.SIGTERM)
        except ProcessLookupError: pass
        try: server.wait(timeout=10)
        except Exception:
            try: os.killpg(server.pid, signal.SIGKILL)
            except ProcessLookupError: pass
    server = None
    for _ in range(30):
        with socket.socket() as sck:
            if sck.connect_ex(('127.0.0.1', 8080)) != 0:
                return
        time.sleep(1)
    raise RuntimeError('port 8080 still in use')


def browser(script, phase):
    return run([sys.executable, str(HERE / script), phase], 'browser-%s-%s.log' % (script, phase), timeout=900)


def php_state(phase):
    return run(['php', str(HERE / 'ci_state.php'), str(core), phase], 'state-%s.log' % phase, timeout=300)


try:
    def install():
        if not public:
            for plugin in ('kbacompany', 'kbacorporate'):
                shutil.copytree(cand / 'local' / plugin, core / 'local' / plugin)
        dbpass = "getenv('DBPASS')" if public else repr(env('DBPASS'))
        offline = ("$CFG->updateautocheck = false;\n$CFG->disableupdatenotifications = true;\n"
                   "$CFG->curlsecurityblockedhosts = \"0.0.0.0/0\\n::/0\";\n") if public else ''
        cfg = ("<?php\nunset($CFG);\nglobal $CFG;\n$CFG = new stdClass();\n$CFG->dbtype = '%s';\n$CFG->dblibrary = 'native';\n"
               "$CFG->dbhost = '127.0.0.1';\n$CFG->dbname = 'bmsci_web';\n$CFG->dbuser = %r;\n$CFG->dbpass = %s;\n$CFG->prefix = 'mdl_';\n"
               "$CFG->dboptions = ['dbpersist' => false, 'dbport' => %d, 'dbsocket' => '', 'dbcollation' => 'utf8mb4_unicode_ci'];\n"
               "$CFG->wwwroot = 'http://127.0.0.1:8080';\n$CFG->dataroot = %r;\n$CFG->admin = 'admin';\n$CFG->directorypermissions = 02777;\n"
               "$CFG->noemailever = true;\n$CFG->passwordpolicy = 0;\n$CFG->debugdisplay = 0;\n$CFG->cronclionly = true;\n"
               "%srequire_once(__DIR__ . '/lib/setup.php');\n") % (os.environ.get('DBTYPE', 'mariadb'), env('DBUSER'), dbpass,
                                                                  int(env('DBPORT')), str(root / 'data'), offline)
        (core / 'config.php').write_text(cfg)
        # The isolated 5.3 service has already provisioned and checked the empty database.
        if not public:
            subprocess.run(['mysql', '-h127.0.0.1', '-P' + env('DBPORT'), '-u' + env('DBUSER'), '-p' + env('DBPASS'), '-e',
                            'CREATE DATABASE bmsci_web CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci'], check=True)
        return run(['php', 'admin/cli/install_database.php', '--agree-license', '--adminuser=admin',
                    '--adminpass=' + secrets.token_hex(16) + 'Aa1!', '--adminemail=ci@example.invalid',
                    '--fullname=BMS CI browser', '--shortname=BMSCIB', '--lang=en'], 'install.log', timeout=1200)
    code = timed('moodle_install', install)
    check('moodle_install', code == 0)
    if code != 0:
        raise RuntimeError('install failed')
    code = timed('fixtures', lambda: run(['php', str(HERE / 'ci_fixtures.php'), str(core)], 'fixtures.log', timeout=300))
    check('fixtures_companies_A_B', code == 0 and (evidence / 'actors.private.json').exists())
    if code != 0:
        raise RuntimeError('fixtures failed')
    timed('server_start', start_server)

    # ---- every verdict below comes from contract.py (fail closed; same result under python -O)
    def record(results):
        for name, r in results.items():
            if public and name in report['checks']:
                raise RuntimeError('duplicate browser observation')
            report['checks'][name] = r
            print('%-52s %s %s' % (name, r['status'], r.get('reason', '')), flush=True)

    timed('task_tabs', lambda: browser('task_tabs.py', 'ci'))
    record(contract.evaluate(contract.task_tab_checks(load('pilot01-ci.json'))))
    timed('attachments', lambda: browser('attachments.py', 'verify'))
    timed('db_state', lambda: php_state('verify'))
    record(contract.evaluate(contract.attachments_checks(load('p02-browser-verify.json'), load('p02-state-verify.json'))))
    timed('access_same_session', lambda: browser('access.py', 'all'))
    record(contract.evaluate(contract.access_checks(load('p02-access.json'))))
    # Preserve evidence on failure, then fail closed on exit status AND exact observations.
    # Run before the deliberate 64 KiB server limit, and after historical ACL snapshots.
    multi_exit = timed('multiattachments', lambda: browser('multiattachments.py', 'verify'))
    record(contract.evaluate(contract.multiattachment_checks(load('multiattachment-result.json'), multi_exit)))
    # Edit/withdraw own task-discussion messages: owned+legacy, 1440+320, click+keyboard, server negatives.
    actions_exit = timed('message_actions', lambda: browser('message_actions.py', 'verify'))
    record(contract.evaluate(contract.message_action_checks(load('message-actions-result.json'), actions_exit)))
    # "User opened the task" History event: owned+legacy, 1440+320, hidden tab, concurrency, server negatives.
    open_exit = timed('task_open', lambda: browser('task_open.py', 'verify'))
    record(contract.evaluate(contract.task_open_checks(load('task-open-result.json'), open_exit)))
    # Communication Center cleanup (items 1-5): task viewer read, denial/revocation, events, replies, groups, filters.
    comm_exit = timed('communication_center', lambda: browser('communication_center.py', 'verify'))
    record(contract.evaluate(contract.communication_center_checks(load('communication-center-result.json'), comm_exit)))
    # Battle Plan discussion (Communication Center E2, Q9); reuses the synthetic viewer VA created above as plan reviewer.
    plan_exit = timed('plan_discussion', lambda: browser('plan_discussion.py', 'verify'))
    record(contract.evaluate(contract.plan_discussion_checks(load('plan-discussion-result.json'), plan_exit)))
    ux_exit = timed('communication_ux', lambda: browser('communication_ux.py', 'verify'))
    record(contract.evaluate(contract.communication_ux_checks(load('communication-ux-result.json'), ux_exit)))
    # Top bar bell + opt-in sound: new rows, read rules, A/B + roles, revocation, polling/reconnect, tabs, widths.
    bell_exit = timed('notification_bell', lambda: browser('notification_bell.py', 'verify'))
    record(contract.evaluate(contract.notification_bell_checks(load('notification-bell-result.json'), bell_exit)))
    # Daily reports R0 entry (ADR-0009): menu order/active state, tab, button, short phone labels, owned+legacy, 1440+375.
    daily_exit = timed('daily_reports_nav', lambda: browser('daily_reports_nav.py', 'verify'))
    record(contract.evaluate(contract.daily_reports_nav_checks(load('daily-reports-nav-result.json'), daily_exit)))
    # Saved daily reports R1/R2: draft, conflict, concurrent submit/decisions, CSRF, snapshot, review cycle, notifications.
    flow_exit = timed('daily_reports_flow', lambda: browser('daily_reports_flow.py', 'verify'))
    record(contract.evaluate(contract.daily_reports_flow_checks(load('daily-reports-flow-result.json'), flow_exit)))
    # Day feed -> report draft: feed of own results, add into a filled draft once, unsaved text kept, isolation, sending.
    feed_exit = timed('day_feed', lambda: browser('day_feed.py', 'verify'))
    record(contract.evaluate(contract.day_feed_checks(load('day-feed-result.json'), feed_exit)))
    # Information Centre by divisions (#190): board order, mini charts, drill-down chart controls, isolation, 1440/375.
    ic_exit = timed('infocenter', lambda: browser('infocenter.py', 'verify'))
    record(contract.evaluate(contract.infocenter_checks(load('infocenter-result.json'), ic_exit)))
    # Adaptive navigation (docs/ui/ADAPTIVE_NAVIGATION.md): owned drawer <= 860 px / sidebar, legacy, no-JS, 16 cases.
    nav_exit = timed('adaptive_nav', lambda: browser('adaptive_nav.py', 'verify'))
    record(contract.evaluate(contract.adaptive_nav_checks(load('adaptive-nav-result.json'), nav_exit)))
    # DOC-W2 Office workspace: default-off switch, counters = service, menu/planned sections, A/B isolation, revocation.
    office_exit = timed('office_workspace', lambda: browser('office_workspace.py', 'verify'))
    record(contract.evaluate(contract.office_workspace_checks(load('office-workspace-result.json'), office_exit)))
    # FIN-W2 Finance workspace: default-off switch, figures = service, menu/planned sections, financial gate, A/B, revocation.
    finance_exit = timed('finance_workspace', lambda: browser('finance_workspace.py', 'verify'))
    record(contract.evaluate(contract.finance_workspace_checks(load('finance-workspace-result.json'), finance_exit)))
    timed('server_restart_64k', lambda: start_server(['-d', 'upload_max_filesize=64K', '-d', 'post_max_size=8M']))
    timed('oversize', lambda: browser('attachments.py', 'oversize'))
    timed('db_state_oversize', lambda: php_state('oversize'))
    record(contract.evaluate(contract.oversize_checks(load('p02-browser-oversize.json'), load('p02-state-oversize.json'))))
except Exception as e:
    report['error'] = '%s: %s' % (type(e).__name__, str(e)[:300])
finally:
    stop_server()
expected = contract.required_check_names()
report['required_checks'] = expected
for k in expected:
    report['checks'].setdefault(k, {'status': 'NOT RUN'})
report['status'] = 'PASS' if all(report['checks'][k]['status'] == 'PASS' for k in expected) else 'FAIL'
if public and not early_ok(report['early_exits']):
    report['status'] = 'FAIL'
(root / 'browser-report.json').write_text(json.dumps(report, indent=1, ensure_ascii=False))
print('BROWSER', report['status'])
sys.exit(0 if report['status'] == 'PASS' else 1)
