#!/usr/bin/env python3
"""Synthetic browser orchestration checks. No process, database, HTTP listener or browser is started."""
import copy
import io
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request

import browser53 as adapter

NAMES = adapter.contract.required_check_names()
SERVERS = [
    dict(pid=10, workers=[11, 12, 13, 14], upload=2097152, post=8388608),
    dict(pid=20, workers=[21, 22, 23, 24], upload=65536, post=8388608),
]
ENV = dict(GITHUB_ACTIONS='true', DBPORT='3306', DBHOST='127.0.0.1', DBUSER='unit', DBPASS='private-canary',
           DBTYPE='mariadb')


def green_report():
    return dict(tier='BROWSER', dbtype='mariadb', status='PASS', required_checks=NAMES, servers=SERVERS,
                early_exits=dict.fromkeys(adapter.EARLY, 0),
                checks={k: dict(status='PASS', reason='actors.private.json private-canary') for k in NAMES},
                config='config.php', actors='private-canary')


def files(core):
    web = core / 'public'
    for path in ('admin/cli/install_database.php', 'lib/setup.php', 'public/login/index.php',
                 'public/local/kbacompany/version.php', 'public/local/kbacorporate/version.php'):
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        (core / path).touch()
    (web / 'config.php').write_text("<?php require __DIR__ . '/../config.php';")
    return web


class Browser53Test(unittest.TestCase):
    def test_native_layout_and_negative_controls(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ENV):
            root = Path(tmp).resolve()
            core = root / 'moodle'
            web = files(core)
            self.assertEqual(adapter.layout(core, web, root / 'site', root), web)
            for wrong in (core, web / 'public'):
                with self.assertRaises(ValueError):
                    adapter.layout(core, wrong, root / 'site', root)
            for path in ['admin/cli/install_database.php', 'lib/setup.php', 'public/config.php',
                         'public/local/kbacompany/version.php', 'public/local/kbacorporate/version.php']:
                original = core / path
                wrong = web / path if not path.startswith('public/') else core / path[7:]
                wrong.parent.mkdir(parents=True, exist_ok=True)
                original.rename(wrong)
                with self.subTest(path=path), self.assertRaises(ValueError):
                    adapter.layout(core, web, root / 'site', root)
                wrong.rename(original)
            (web / 'config.php').write_text('not a bridge')
            with self.assertRaises(ValueError):
                adapter.layout(core, web, root / 'site', root)

    def test_both_real_runner_command_plans_with_mocked_io(self):
        for public in (False, True):
            with self.subTest(public=public), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp).resolve()
                core = root / 'moodle'
                web = files(core)
                if not public:
                    # The original install copies the two plugin trees to core/local.
                    (web / 'config.php').unlink()
                env = dict(ENV, RUNNER_TEMP=str(root), TEST_ROOT=str(root / 'site'), MOODLE_ROOT=str(core),
                           CANDIDATE_ROOT=str(web), BMS53_BROWSER='1' if public else '0')
                stack.enter_context(patch.dict(os.environ, env, clear=True))
                stack.enter_context(patch.object(sys, 'path', sys.path.copy()))
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(patch.object(urllib.request, 'urlopen', return_value=SimpleNamespace(status=200)))
                sock = stack.enter_context(patch.object(socket, 'socket'))
                sock.return_value.__enter__.return_value.connect_ex.return_value = 1
                kill = stack.enter_context(patch.object(os, 'killpg', create=True))
                spawn = stack.enter_context(patch.object(subprocess, 'Popen'))
                spawn.side_effect = [SimpleNamespace(pid=x['pid'], wait=lambda timeout: 0) for x in SERVERS]
                probe = stack.enter_context(patch.object(adapter, 'observe_server', side_effect=SERVERS))
                fake_exits = {('task_tabs.py', 'ci'): 1, ('attachments.py', 'verify'): 2,
                              ('ci_state.php', 'verify'): 3, ('access.py', 'all'): 4,
                              ('attachments.py', 'oversize'): 5, ('ci_state.php', 'oversize'): 6}

                def simulate(cmd, **kwargs):
                    return SimpleNamespace(returncode=fake_exits.get((Path(cmd[1]).name, cmd[-1]), 0))

                run = stack.enter_context(patch.object(subprocess, 'run', side_effect=simulate))
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(adapter.HERE / 'browser_acceptance.py'), run_name='__main__')
                # Missing observations must never yield a successful run.
                self.assertEqual(result.exception.code, 1)
                report = json.loads((root / 'site/browser-report.json').read_text(encoding='utf-8'))
                self.assertNotIn('error', report)
                self.assertEqual(set(report['checks']), set(NAMES))
                if public:
                    self.assertEqual(report['early_exits'], dict(zip(adapter.EARLY, range(1, 7))))
                else:
                    self.assertNotIn('early_exits', report)
                self.assertEqual(probe.call_count, 2 if public else 0)
                self.assertEqual([x.args for x in kill.call_args_list], [(10, signal.SIGTERM), (20, signal.SIGTERM)])
                self.assertEqual(spawn.call_count, 2)
                for i, call in enumerate(spawn.call_args_list):
                    limits = ['-d', 'upload_max_filesize=64K', '-d', 'post_max_size=8M'] if i else []
                    self.assertEqual(call.args[0], ['php', *limits, '-S', '127.0.0.1:8080', '-t', str(web if public else core)])
                    self.assertTrue(call.kwargs['start_new_session'])
                    self.assertEqual(call.kwargs['env']['PHP_CLI_SERVER_WORKERS'], '4')
                cmds = [call.args[0] for call in run.call_args_list]
                self.assertEqual(sum(cmd[0] == 'mysql' for cmd in cmds), int(not public))
                self.assertEqual(sum(cmd[1] == 'admin/cli/install_database.php' for cmd in cmds), 1)
                self.assertEqual([cmd[2] for cmd in cmds if cmd[1].endswith(('ci_fixtures.php', 'ci_state.php'))],
                                 [str(core)] * 3)
                self.assertTrue(all(call.kwargs['env']['MOODLE_ROOT'] == str(core)
                                    for call in run.call_args_list if call.args[0][0] != 'mysql'))
                cfg = (core / 'config.php').read_text()
                self.assertIn('$CFG->noemailever = true', cfg)
                if public:
                    self.assertNotIn('private-canary', cfg)
                    self.assertIn('curlsecurityblockedhosts', cfg)
                    self.assertIn('../config.php', (web / 'config.php').read_text())

    def test_worker_count_group_and_web_limit(self):
        self.assertEqual(adapter.server_proof(SERVERS)[1]['upload_bytes'], 65536)
        for key, value in [('pid', 10), ('workers', [21, 22, 23]), ('workers', [11, 22, 23, 24]),
                           ('upload', 2097152), ('post', 65536)]:
            bad = copy.deepcopy(SERVERS)
            bad[-1][key] = value
            with self.assertRaises(ValueError):
                adapter.server_proof(bad)
        with self.assertRaises(ValueError):
            adapter.server_proof(SERVERS[:1])

    def test_loopback_probe_rejects_another_group_and_removes_its_file(self):
        response = b'[11,2097152,8388608]'
        for group in (10, 90):
            with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                web = Path(tmp)
                get = stack.enter_context(patch.object(urllib.request, 'urlopen', return_value=io.BytesIO(response)))
                stack.enter_context(patch.object(Path, 'read_text', return_value='11 12 13 14'))
                stack.enter_context(patch.object(os, 'getpgid', return_value=group, create=True))
                if group == 10:
                    self.assertEqual(adapter.observe_server(web, 10), SERVERS[0])
                else:
                    with self.assertRaises(ValueError):
                        adapter.observe_server(web, 10)
                self.assertTrue(get.call_args.args[0].startswith('http://127.0.0.1:8080/'))
                self.assertEqual(list(web.iterdir()), [])

    def test_container_only_shares_the_isolated_db_network(self):
        for engine in ('mariadb', 'percona'):
            job = adapter.BrowserJob(Path('/work'), Path('/private'), {'engine': engine})
            job.db = 'a' * 64
            with patch.object(os, 'getuid', return_value=1001, create=True), \
                    patch.object(os, 'getgid', return_value=1001, create=True):
                cmd = job.command()
            self.assertEqual(cmd[cmd.index('--network') + 1], 'container:' + job.db)
            self.assertEqual(cmd[-3:], ['python', '-B', '/ci/browser_acceptance.py'])
            self.assertTrue(cmd[cmd.index('--tmpfs') + 1].startswith('/work/site/evidence:'))
            for forbidden in ('--publish', '-p', '--privileged', 'MYSQL_ROOT_PASSWORD', job.env['MYSQL_PASSWORD']):
                self.assertNotIn(forbidden, cmd)

    def test_contract_coverage_and_no_private_text(self):
        data = green_report()
        raw = json.dumps(data)
        result = adapter.verdict(raw, 'mariadb', 0)
        self.assertTrue(result['complete'])
        self.assertEqual(len(result['checks']), 146)
        self.assertNotRegex(json.dumps(result), 'private|config|actors')
        self.assertFalse(adapter.verdict(raw, 'mariadb', 1)['complete'])
        with self.assertRaises(ValueError):
            adapter.verdict(raw, 'percona', 0)
        with self.assertRaises(ValueError):
            adapter.verdict('{"status":"FAIL",' + raw[1:], 'mariadb', 0)
        for status in ('FAIL', 'NOT RUN'):
            data['checks']['oversize_php_limit_effective']['status'] = status
            self.assertFalse(adapter.verdict(json.dumps(data), 'mariadb', 0)['complete'])
        del data['checks'][NAMES[-1]]
        with self.assertRaises(ValueError):
            adapter.verdict(json.dumps(data), 'mariadb', 0)

    def test_correct_json_cannot_hide_early_process_failure(self):
        for key in adapter.EARLY:
            data = green_report()
            data['early_exits'][key] = 17
            with self.subTest(key=key):
                result = adapter.verdict(json.dumps(data), 'mariadb', 0)
                self.assertEqual(result['early_exits'][key], 17)
                self.assertFalse(result['complete'])
                del data['early_exits'][key]
                self.assertFalse(adapter.verdict(json.dumps(data), 'mariadb', 0)['complete'])

    def test_installed_server_and_core(self):
        for engine, version, comment in [('percona', '8.4.13-13', 'Percona Server (GPL)'),
                                         ('mariadb', '11.4.14-MariaDB-ubu2404', 'mariadb.org')]:
            info = dict(version=version, comment=comment, interfaces=['lo'], php='8.3.38', core='2026100502',
                        plugins={'local_kbacompany': '2026112401', 'local_kbacorporate': '2026111100'})
            approved = adapter.installation(engine, info)
            self.assertEqual(approved['server_version'], version)
            self.assertEqual(approved['core'], info['core'])
            self.assertEqual(approved['installed'], info['plugins'])
            for change in (dict(core='2026100501'), dict(interfaces=['lo', 'eth0']), dict(plugins={})):
                with self.assertRaises(ValueError):
                    adapter.installation(engine, {**info, **change})


if __name__ == '__main__':
    unittest.main()
