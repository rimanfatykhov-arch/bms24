#!/usr/bin/env python3
"""SAAS-W2a stage 1: Moodle LTS compatibility probe (disposable GitHub Actions runner only).

One matrix cell = one Moodle release x one plugin set. Steps, each with its own log:
  1. clean CLI install of Moodle core WITHOUT the BMS plugins (DEVELOPER debugging);
  2. copy the plugins in and install them through admin/cli/upgrade.php;
  3. repeat upgrade.php and expect "no upgrade needed";
  4. admin/cli/cron.php --keep-alive=0;
  5. PHPUnit init, then every *_test.php of the plugins in its own PHP process (JUnit per file);
  6. scan all logs for deprecated / debugging / PHP warnings.
Writes report.json and summary.md. Refuses non-local DB hosts and paths outside RUNNER_TEMP. Findings only:
nothing here changes plugin code.

Env: MOODLE_ROOT CANDIDATE_ROOT TEST_ROOT PLUGINS ("kbacompany" | "kbacompany kbacorporate") DBTYPE DBHOST DBPORT
DBUSER DBPASS CELL.
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def env(name):
    value = os.environ.get(name, '')
    if not value:
        sys.exit('missing env ' + name)
    return value


RUNNER = Path(env('RUNNER_TEMP')).resolve()
ROOT = Path(env('TEST_ROOT')).resolve()
if RUNNER not in ROOT.parents or env('DBHOST') != '127.0.0.1' or env('DBTYPE') not in ('mariadb', 'mysqli'):
    sys.exit('refusing non-disposable configuration')
CORE = Path(env('MOODLE_ROOT')).resolve()
CAND = Path(env('CANDIDATE_ROOT')).resolve()
PLUGINS = env('PLUGINS').split()
PUBLIC = CORE / 'public' if (CORE / 'public' / 'version.php').exists() else CORE  # Moodle 5.1+ moved code to public/
LOGS = ROOT / 'logs'
LOGS.mkdir(parents=True, exist_ok=True)
DB_SITE, DB_UNIT = 'lts_site', 'lts_unit'

report = {'cell': env('CELL'), 'plugins': PLUGINS, 'layout': 'public/' if PUBLIC != CORE else 'classic',
          'steps': {}, 'phpunit': {'files': {}}, 'timing_s': {}, 'versions': {}, 'noise': {}}


def sh(args, log, cwd=None, extra_env=None):
    e = dict(os.environ)
    e.update(extra_env or {})
    with open(LOGS / log, 'w') as out:
        return subprocess.run(args, cwd=cwd or CORE, stdout=out, stderr=subprocess.STDOUT, env=e).returncode


def tail(log, n=40):
    lines = (LOGS / log).read_text(errors='replace').splitlines()
    return '\n'.join(lines[-n:])


def versions():
    v = report['versions']
    v['php'] = subprocess.run(['php', '-r', 'echo PHP_VERSION;'], capture_output=True, text=True).stdout.strip()
    vp = (PUBLIC / 'version.php').read_text()
    v['moodle_release'] = re.search(r"\$release\s*=\s*'([^']+)'", vp).group(1)
    v['moodle_version'] = re.search(r"\$version\s*=\s*([0-9.]+)", vp).group(1)
    v['moodle_commit'] = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=CORE, capture_output=True, text=True).stdout.strip()
    v['candidate_commit'] = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=CAND, capture_output=True, text=True).stdout.strip()
    v['db'] = subprocess.run(['mysql', '-h127.0.0.1', '-P' + env('DBPORT'), '-u' + env('DBUSER'), '-p' + env('DBPASS'),
                              '-N', '-e', 'SELECT VERSION(), @@version_comment'], capture_output=True, text=True).stdout.strip()
    v['os'] = subprocess.run(['bash', '-c', '. /etc/os-release; echo "$PRETTY_NAME"'], capture_output=True, text=True).stdout.strip()
    for p in PLUGINS:
        pv = (CAND / 'local' / p / 'version.php').read_text()
        v['local_' + p] = '%s / %s' % (re.search(r"\$plugin->version\s*=\s*(\d+)", pv).group(1),
                                       re.search(r"\$plugin->release\s*=\s*'([^']+)'", pv).group(1))


def write_config():
    cfg = {'dbtype': env('DBTYPE'), 'dblibrary': 'native', 'dbhost': '127.0.0.1', 'dbname': DB_SITE,
           'dbuser': env('DBUSER'), 'dbpass': env('DBPASS'), 'prefix': 'mdl_',
           'dboptions': {'dbpersist': False, 'dbport': int(env('DBPORT')), 'dbsocket': '', 'dbcollation': 'utf8mb4_unicode_ci'},
           'wwwroot': 'http://127.0.0.1.invalid/lts', 'dataroot': str(ROOT / 'data'), 'admin': 'admin',
           'directorypermissions': 0o700, 'phpunit_prefix': 'pht_', 'phpunit_dataroot': str(ROOT / 'phpunitdata'),
           'phpunit_dbname': DB_UNIT, 'passwordpolicy': 0, 'noemailever': True, 'upgradekey': secrets.token_hex(16),
           'debug': 32767, 'debugdisplay': 1, 'cron_keepalive': 0}

    def php(v):
        if isinstance(v, bool):
            return 'true' if v else 'false'
        if isinstance(v, int):
            return str(v)
        if isinstance(v, dict):
            return '[' + ', '.join("'%s' => %s" % (k, php(x)) for k, x in v.items()) + ']'
        return "'" + str(v).replace('\\', '\\\\').replace("'", "\\'") + "'"
    text = "<?php\nunset($CFG);\nglobal $CFG;\n$CFG = new stdClass();\n" + ''.join(
        '$CFG->%s = %s;\n' % (k, php(v)) for k, v in cfg.items()) + "require_once(__DIR__ . '/lib/setup.php');\n"
    (CORE / 'config.php').write_text(text)
    os.chmod(CORE / 'config.php', 0o600)
    (ROOT / 'data').mkdir(mode=0o700)
    (ROOT / 'phpunitdata').mkdir(mode=0o700)
    for db in (DB_SITE, DB_UNIT):
        subprocess.run(['mysql', '-h127.0.0.1', '-P' + env('DBPORT'), '-u' + env('DBUSER'), '-p' + env('DBPASS'), '-e',
                        'CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci' % db], check=True)


def step(name, fn):
    t = time.time()
    status, detail = fn()
    report['timing_s'][name] = round(time.time() - t, 1)
    report['steps'][name] = {'status': status, 'detail': detail}
    print('%-16s %s' % (name, status), flush=True)
    return status == 'PASS'


def install_core():
    adminpass = secrets.token_urlsafe(18)  # ephemeral, never logged or stored
    code = sh(['php', 'admin/cli/install_database.php', '--agree-license', '--lang=en', '--adminuser=admin',
               '--adminpass=' + adminpass, '--adminemail=admin@example.invalid', '--fullname=LTS probe',
               '--shortname=ltsprobe'], '01-install-core.log')
    return ('PASS' if code == 0 else 'FAIL'), 'exit %d' % code + ('' if code == 0 else '\n' + tail('01-install-core.log'))


def copy_plugins():
    for p in PLUGINS:
        dst = PUBLIC / 'local' / p
        if dst.exists():
            sys.exit('core checkout already contains ' + p)
        shutil.copytree(CAND / 'local' / p, dst)


def install_plugins():
    copy_plugins()
    code = sh(['php', 'admin/cli/upgrade.php', '--non-interactive', '--allow-unstable'], '02-install-plugins.log')
    text = (LOGS / '02-install-plugins.log').read_text(errors='replace')
    installed = [p for p in PLUGINS if re.search(r'local_%s\b' % p, text)]
    ok = code == 0 and len(installed) == len(PLUGINS)
    return ('PASS' if ok else 'FAIL'), 'exit %d, mentioned: %s' % (code, installed) + ('' if ok else '\n' + tail('02-install-plugins.log'))


def plugin_versions_in_db():
    q = "SELECT plugin, value FROM mdl_config_plugins WHERE name='version' AND plugin IN (%s)" % ','.join(
        "'local_%s'" % p for p in PLUGINS)
    out = subprocess.run(['mysql', '-h127.0.0.1', '-P' + env('DBPORT'), '-u' + env('DBUSER'), '-p' + env('DBPASS'),
                          '-N', DB_SITE, '-e', q], capture_output=True, text=True).stdout.strip()
    report['installed_versions'] = out
    expected = {('local_' + p) for p in PLUGINS}
    return ('PASS' if all(e in out for e in expected) else 'FAIL'), out or 'no rows'


def repeat_upgrade():
    code = sh(['php', 'admin/cli/upgrade.php', '--non-interactive', '--allow-unstable'], '03-repeat-upgrade.log')
    text = (LOGS / '03-repeat-upgrade.log').read_text(errors='replace')
    noop = re.search(r'No upgrade needed', text, re.I)
    return ('PASS' if code == 0 and noop else 'FAIL'), 'exit %d; %s' % (code, (noop.group(0) if noop else tail('03-repeat-upgrade.log')))


def cron():
    code = sh(['php', 'admin/cli/cron.php', '--keep-alive=0'], '04-cron.log')
    text = (LOGS / '04-cron.log').read_text(errors='replace')
    failed = re.findall(r'^.*(?:Scheduled task failed|Adhoc task failed|Exception|Fatal error|Error code:).*$', text, re.M)
    ours = [f for f in failed if 'kbacompany' in f or 'kbacorporate' in f]
    ok = code == 0 and not failed
    return ('PASS' if ok else 'FAIL'), 'exit %d; failures %d (BMS-related %d)%s' % (
        code, len(failed), len(ours), ('\n' + '\n'.join(failed[:30])) if failed else '')


def bms_tasks():
    """A fresh install schedules plugin tasks in the future, so cron.php alone never runs them: force each one."""
    results, bad = {}, []
    for p in PLUGINS:
        tasks = re.findall(r"'classname'\s*=>\s*'\\?([^']+)'", (PUBLIC / 'local' / p / 'db' / 'tasks.php').read_text())
        for cls in tasks:
            cls = re.sub(r'\\+', r'\\', cls).lstrip('\\')  # '\\\\' in PHP source -> one backslash
            log = '04b-task__%s.log' % re.sub(r'\W+', '_', cls).strip('_')
            code = sh(['php', 'admin/cli/scheduled_task.php', '--execute=\\' + cls], log)
            text = (LOGS / log).read_text(errors='replace')
            ok = code == 0 and 'Scheduled task complete' in text and not re.search(r'Scheduled task failed|Exception|Fatal error', text)
            results[cls] = 'PASS' if ok else 'FAIL'
            if not ok:
                bad.append('%s: exit %d\n%s' % (cls, code, tail(log, 15)))
    report['bms_tasks'] = results
    return ('PASS' if results and not bad else 'FAIL'), '%d tasks, %d failed%s' % (
        len(results), len(bad), ('\n' + '\n'.join(bad)) if bad else '')


def phpunit():
    code = sh(['php', str((PUBLIC / 'admin/tool/phpunit/cli/init.php').relative_to(CORE))], '05-phpunit-init.log')
    if code != 0:
        report['phpunit']['init'] = 'FAIL'
        return 'FAIL', 'init exit %d\n%s' % (code, tail('05-phpunit-init.log'))
    report['phpunit']['init'] = 'PASS'
    ver = subprocess.run(['php', 'vendor/bin/phpunit', '--version'], cwd=CORE, capture_output=True, text=True).stdout.strip()
    report['versions']['phpunit'] = ver
    totals = {'files': 0, 'tests': 0, 'failures': 0, 'errors': 0, 'skipped': 0, 'assertions': 0, 'files_failed': 0,
              'files_no_junit': 0}
    junit = LOGS / 'junit'
    junit.mkdir(exist_ok=True)
    for p in PLUGINS:
        for path in sorted((PUBLIC / 'local' / p / 'tests').glob('*_test.php')):
            key = 'local_%s/%s' % (p, path.stem)
            xml = junit / ('%s__%s.xml' % (p, path.stem))
            log = 'phpunit__%s__%s.log' % (p, path.stem)
            t = time.time()
            extra = ['--display-deprecations', '--display-warnings'] if re.search(r'PHPUnit 1\d', ver) else []
            rc = sh(['php', 'vendor/bin/phpunit', '--configuration', 'phpunit.xml', *extra, '--log-junit', str(xml), str(path)], log)
            entry = {'exit': rc, 'seconds': round(time.time() - t, 1)}
            if xml.exists() and xml.stat().st_size:
                try:
                    r = ET.parse(xml).getroot()
                    s = r if r.tag == 'testsuite' else r.find('testsuite')
                    for k in ('tests', 'failures', 'errors', 'skipped', 'assertions'):
                        entry[k] = int(float(s.get(k, 0) or 0)) if s is not None else 0
                except ET.ParseError:
                    entry['junit'] = 'unparseable'
            else:
                entry['junit'] = 'missing'
                totals['files_no_junit'] += 1
            text = (LOGS / log).read_text(errors='replace')
            entry['summary'] = (re.findall(r'^(OK.*|Tests: .*|FAILURES!|ERRORS!|No tests executed!|PHP Fatal error.*|Fatal error.*)$',
                                           text, re.M) or ['no summary'])[-1][:300]
            entry['status'] = 'PASS' if rc == 0 and entry.get('tests', 0) > 0 and not entry.get('failures') and not entry.get('errors') else 'FAIL'
            if entry['status'] == 'FAIL':
                totals['files_failed'] += 1
                fails = re.findall(r'^\d+\) (.+)$', text, re.M)
                entry['failed_cases'] = fails[:40]
                entry['tail'] = tail(log, 60)
            totals['files'] += 1
            for k in ('tests', 'failures', 'errors', 'skipped', 'assertions'):
                totals[k] += entry.get(k, 0)
            report['phpunit']['files'][key] = entry
            print('  %-70s %s %s' % (key, entry['status'], entry['summary'][:80]), flush=True)
    report['phpunit']['totals'] = totals
    passed = totals['tests'] - totals['failures'] - totals['errors'] - totals['skipped']
    report['phpunit']['totals']['passed'] = passed
    ok = totals['files_failed'] == 0 and totals['tests'] > 0
    return ('PASS' if ok else 'FAIL'), 'files %(files)d (failed %(files_failed)d, no junit %(files_no_junit)d); tests %(tests)d, ' \
        'failures %(failures)d, errors %(errors)d, skipped %(skipped)d' % totals


NOISE = {
    'deprecated': re.compile(r'deprecat', re.I),
    'debugging': re.compile(r'debugging\(\)|Debug info:|Unexpected debugging', re.I),
    'php_warning_notice': re.compile(r'^(PHP )?(Warning|Notice|Strict Standards):', re.M),
    'fatal': re.compile(r'Fatal error|Uncaught', re.I),
    'mustache': re.compile(r'mustache', re.I),
}


def scan_noise():
    buckets = {}
    for log in sorted(LOGS.glob('*.log')):
        for line in log.read_text(errors='replace').splitlines():
            for name, rx in NOISE.items():
                if rx.search(line):
                    norm = re.sub(r'\d+', 'N', line.strip())[:240]
                    b = buckets.setdefault(name, {})
                    e = b.setdefault(norm, {'count': 0, 'logs': set(), 'bms': ('kbacompany' in line or 'kbacorporate' in line)})
                    e['count'] += 1
                    e['logs'].add(log.name)
    for name, b in buckets.items():
        items = sorted(b.items(), key=lambda kv: (not kv[1]['bms'], -kv[1]['count']))
        report['noise'][name] = {'unique': len(items), 'total': sum(v['count'] for _, v in items),
                                 'bms_related_unique': sum(1 for _, v in items if v['bms']),
                                 'top': [{'line': k, 'count': v['count'], 'bms': v['bms'], 'logs': sorted(v['logs'])[:5]}
                                         for k, v in items[:60]]}


def summary_md():
    r = report
    lines = ['## %s' % r['cell'], '', '| key | value |', '|---|---|']
    lines += ['| %s | %s |' % (k, v) for k, v in r['versions'].items()]
    lines += ['', '| step | status | detail |', '|---|---|---|']
    for k, v in r['steps'].items():
        lines.append('| %s | %s | %s |' % (k, v['status'], v['detail'].splitlines()[0][:200] if v['detail'] else ''))
    t = r['phpunit'].get('totals')
    if t:
        lines += ['', 'PHPUnit: files %(files)d, failed files %(files_failed)d; tests %(tests)d, passed %(passed)d, '
                  'failures %(failures)d, errors %(errors)d, skipped %(skipped)d' % t, '']
        bad = [(k, v) for k, v in r['phpunit']['files'].items() if v['status'] != 'PASS']
        if bad:
            lines += ['| failed file | summary |', '|---|---|'] + ['| %s | %s |' % (k, v['summary'].replace('|', '/')[:160]) for k, v in bad]
    lines += ['', 'Noise: ' + ', '.join('%s %d unique / %d total (BMS %d)' % (k, v['unique'], v['total'], v['bms_related_unique'])
                                         for k, v in r['noise'].items())]
    return '\n'.join(lines) + '\n'


def main():
    versions()
    write_config()
    ok = step('install_core', install_core)
    ok = ok and step('install_plugins', install_plugins)
    if ok:
        step('plugin_versions', plugin_versions_in_db)
        step('repeat_upgrade', repeat_upgrade)
        step('cron', cron)
        step('bms_tasks', bms_tasks)
    # PHPUnit uses its own fresh database, so it runs even when the site install failed.
    if not ok and not any((PUBLIC / 'local' / p).exists() for p in PLUGINS):
        copy_plugins()
    step('phpunit', phpunit)
    scan_noise()
    report['status'] = 'PASS' if all(s['status'] == 'PASS' for s in report['steps'].values()) else 'FAIL'
    (ROOT / 'report.json').write_text(json.dumps(report, indent=1, default=sorted))
    (ROOT / 'summary.md').write_text(summary_md())
    print(summary_md())
    return 0  # cell outcome is data, not a job failure; read report.json


if __name__ == '__main__':
    sys.exit(main())
