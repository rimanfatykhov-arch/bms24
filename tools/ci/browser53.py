#!/usr/bin/env python3
"""Moodle 5.3 adapter for the existing BROWSER scenarios. Only a fixed-schema receipt leaves the runner."""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.request

from moodle53 import Job, PROBE, copy_plugins, identity
from moodle53_contract import ENGINES, SUITES, database, digest, require, sha

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'browser'))
import contract  # noqa: E402

CONTRACT = 'f776aec3b158b9339dab46e913cbc0673df26836b84957e2da16b3794bd8dddc'
REQUIRED = '32c79a0617b56a92e96f74671244018e0f53f7d14dd4d26e8fdb982e37b76f99'
EARLY = ('task_tabs', 'attachments', 'db_state', 'access_same_session', 'oversize', 'db_state_oversize')
WEB_PROBE = b"""<?php
if (PHP_SAPI !== 'cli-server' || $_SERVER['REMOTE_ADDR'] !== '127.0.0.1') { exit; }
echo json_encode([getmypid(), ini_parse_quantity(ini_get('upload_max_filesize')), ini_parse_quantity(ini_get('post_max_size'))]);
"""


def layout(core, candidate, root, runner):
    """public/config.php is Moodle's bridge. Only the parent config.php is generated."""
    web = core / 'public'
    require(candidate == web and core.parent == runner and root == runner / 'site', 'wrong disposable paths')
    require(os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('DBPORT') == '3306'
            and os.environ.get('DBHOST') == '127.0.0.1', 'isolated CI only')
    require(not (core / 'config.php').exists() and not (core / 'config.php').is_symlink(), 'reused config')
    for path in (core / 'admin/cli/install_database.php', core / 'lib/setup.php', web / 'config.php',
                 web / 'login/index.php', *(web / 'local' / p / 'version.php' for p in SUITES)):
        require(path.is_file() and path.resolve() == path, 'wrong Moodle 5.3 layout')
    require("__DIR__ . '/../config.php'" in (web / 'config.php').read_text(), 'missing native configuration bridge')
    return web


def observe_server(web, pid):
    # Query the running cli-server, not PHP CLI defaults. Remove the transient loopback-only
    # diagnostic before any browser scenario. No Moodle, plugin or fixture file is modified.
    with tempfile.NamedTemporaryFile(dir=web, suffix='.php') as probe:
        probe.write(WEB_PROBE)
        probe.flush()
        with urllib.request.urlopen('http://127.0.0.1:8080/' + Path(probe.name).name, timeout=5) as response:
            served, upload, post = json.load(response)
    workers = [int(x) for x in Path(f'/proc/{pid}/task/{pid}/children').read_text().split()]
    require(served in [pid, *workers] and all(os.getpgid(p) == pid for p in [pid, *workers]),
            'response is outside the PHP process group')
    return {'pid': pid, 'workers': workers, 'upload': upload, 'post': post}


def server_proof(servers):
    require(len(servers) == 2, 'missing initial or restarted server')
    seen = set()
    result = []
    for entry in servers:
        pids = [entry['pid'], *entry['workers']]
        require(all(type(p) is int and p > 0 for p in pids) and len(pids) == len(set(pids)) == 5
                and seen.isdisjoint(pids), 'requires a fresh process group with four workers')
        seen.update(pids)
        require(all(type(entry[k]) is int and 0 < entry[k] <= 2**31 for k in ('upload', 'post')), 'invalid limits')
        result.append(dict(workers=4, upload_bytes=entry['upload'], post_bytes=entry['post']))
    require(servers[0]['upload'] > 65536 and servers[1]['upload'] == 65536 and servers[1]['post'] == 8 * 1024**2,
            'upload limit did not change to 64 KiB with an 8 MiB POST limit')
    return result


def unique(pairs):
    require(len(pairs) == len(dict(pairs)), 'duplicate evidence field')
    return dict(pairs)


def early_ok(exits):
    return set(exits) == set(EARLY) and all(type(v) is int and v == 0 for v in exits.values())


def verdict(raw, engine, code):
    expected = contract.required_check_names()
    require(len(expected) == len(set(expected)) == 146 and digest(expected) == REQUIRED
            and sha((HERE / 'browser/contract.py').read_bytes()) == CONTRACT,
            'review changed browser contract before updating the baseline')
    data = json.loads(raw, object_pairs_hook=unique)
    require(data['tier'] == 'BROWSER' and data['dbtype'] == ENGINES[engine][0]
            and data['required_checks'] == expected and set(data['checks']) == set(expected), 'wrong browser coverage')
    # Never copy raw reasons, URLs, paths, observations or other producer-controlled text into an artifact.
    statuses = {k: data['checks'][k]['status'] for k in expected}
    require(all(v in ('PASS', 'FAIL', 'NOT RUN') for v in statuses.values()), 'unknown result')
    exits = data.get('early_exits', {})
    ok = (code == 0 and data['status'] == 'PASS' and 'error' not in data and early_ok(exits)
          and all(v == 'PASS' for v in statuses.values()))
    return {'checks': statuses, 'required_checks': expected, 'required_checks_sha256': REQUIRED,
            'early_exits': {k: exits[k] for k in EARLY if type(exits.get(k)) is int and -255 <= exits[k] <= 255},
            'servers': server_proof(data['servers']) if ok else [], 'complete': ok}


def installation(engine, info):
    database(engine, info)
    require(re.fullmatch(r'[A-Za-z0-9._+-]{1,60}', info['version']), 'invalid version format')
    return dict(installed=info['plugins'], core=info['core'], php=info['php'], network='loopback only',
                server_version=info['version'])


class BrowserJob(Job):
    def command(self):
        uid, gid = os.getuid(), os.getgid()
        return [
            'docker', 'run', '--rm', '--network', 'container:' + self.db, '--user', f'{uid}:{gid}',
            '--cap-drop=ALL', '--security-opt=no-new-privileges', '--shm-size=1g',
            '--tmpfs', f'/work/site/evidence:rw,nosuid,nodev,mode=0700,uid={uid},gid={gid}',
            '-v', f'{self.work}:/work', '-v', f'{HERE}:/ci:ro', '-v', f'{self.core}/vendor:/work/moodle/vendor:ro',
            '-v', f'{self.core}/public/local:/work/moodle/public/local:ro',
            '-e', 'GITHUB_ACTIONS', '-e', 'BMS53_BROWSER=1', '-e', 'RUNNER_TEMP=/work', '-e', 'TEST_ROOT=/work/site',
            '-e', 'MOODLE_ROOT=/work/moodle', '-e', 'CANDIDATE_ROOT=/work/moodle/public', '-e', 'HOME=/tmp/home',
            '-e', 'DBTYPE', '-e', 'DBHOST=127.0.0.1', '-e', 'DBPORT=3306', '-e', 'DBUSER', '-e', 'DBPASS',
            self.image, 'python', '-B', '/ci/browser_acceptance.py',
        ]

    def browser(self, receipt):
        recipe = (HERE / 'moodle53.Dockerfile').read_bytes() + b'\n' + (HERE / 'browser53.Dockerfile').read_bytes()
        self.dependencies(recipe)
        receipt['source_sha256'] = digest(copy_plugins(self.core, receipt['head']))
        site = self.work / 'site'
        (site / 'evidence').mkdir(parents=True)
        self.env.update(MYSQL_DATABASE='bmsci_web', DBUSER=self.env['MYSQL_USER'], DBPASS=self.env['MYSQL_PASSWORD'])
        launch = ['docker', 'run', '-d', '--network', 'none']
        for name in ('MYSQL_USER', 'MYSQL_DATABASE', 'MYSQL_PASSWORD', 'MYSQL_ROOT_PASSWORD'):
            launch.extend(['-e', name])
        self.db = self.run('start-db', launch + [self.report['image'], '--character-set-server=utf8mb4',
                                                '--collation-server=utf8mb4_unicode_ci']).decode().strip()
        require(re.fullmatch('[a-f0-9]{64}', self.db), 'no isolated database')
        try:
            empty = """if ($db->query("SHOW TABLES")->num_rows !== 0) { throw new Exception('Expected empty site'); }"""
            self.php('ready', '-r', PROBE + empty, 'ready')
            self.run('browser', self.command(), check=False)
            report = site / 'browser-report.json'
            require(report.is_file() and not report.is_symlink(), 'missing browser report')
            receipt.update(verdict(report.read_bytes(), receipt['engine'], self.report['exit_codes']['browser']))
            # The web install uses mdl_, never the PHPUnit prefix pht_.
            info = json.loads(self.php('installed', '-r', PROBE.replace('pht_config', 'mdl_config'), 'installed'))
            receipt.update(installation(receipt['engine'], info))
            require(receipt['complete'], 'incomplete browser acceptance')
        finally:
            self.run('cleanup', ['docker', 'rm', '-fv', self.db])


def main():
    env = os.environ
    engine, head, tree = env['DB_ENGINE'], env['PR_HEAD'], env['PR_TREE']
    identity(head, tree)
    require(engine in ENGINES and env['GITHUB_ACTIONS'] == 'true' and re.fullmatch('[a-f0-9]{40}', env['PR_BASE']),
            'wrong CI context')
    temp = Path(env['RUNNER_TEMP']).resolve()
    output = temp / 'browser53-evidence'
    output.mkdir()
    receipt = dict(tier='BROWSER', status='FAIL', engine=engine, dbtype=ENGINES[engine][0],
                   image=ENGINES[engine][1], head=head, tree=tree,
                   base=env['PR_BASE'], run=int(env['GITHUB_RUN_ID']), attempt=int(env['GITHUB_RUN_ATTEMPT']),
                   moodle='5.3.2', playwright='1.49.1', contract_sha256=CONTRACT)
    try:
        # All logs, config, browser state, private actors and raw observations are ephemeral.
        with tempfile.TemporaryDirectory(dir=temp) as private:
            work = Path(private) / 'work'
            work.mkdir()
            internal = dict(engine=engine, image=ENGINES[engine][1], exit_codes={})
            BrowserJob(work, Path(private), internal).browser(receipt)
        identity(head, tree)
        receipt['status'] = 'PASS'
    finally:
        (output / 'receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
        print(engine, 'BROWSER 5.3.2', receipt['status'], flush=True)


if __name__ == '__main__':
    main()
