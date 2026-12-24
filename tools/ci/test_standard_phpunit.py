#!/usr/bin/env python3
"""Exercise the STANDARD report with synthetic files and no external processes."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import standard_phpunit as runner  # noqa: E402

GOOD = (0, 'OK (2 tests, 3 assertions)')
BAD = (1, 'FAILURES!')
NAME = 'communication_service_test'


def simulate(names, replies, init=0):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        core, source, work = root / 'core', root / 'source', root / 'work'
        core.mkdir()
        tests = source / 'local/kbacompany/tests'
        tests.mkdir(parents=True)
        (source / 'local/kbacorporate').mkdir()
        for name in names:
            if name != 'missing_test':
                (tests / (name + '.php')).touch()
        env = dict(RUNNER_TEMP=temp, TEST_ROOT=str(work), MOODLE_ROOT=str(core), CANDIDATE_ROOT=str(source),
                   DBTYPE='mariadb', DBHOST='127.0.0.1', DBPORT='3306', DBUSER='fake', DBPASS='fake')
        report = root / 'report.json'
        calls = []

        def fake_run(args, **kwargs):
            if args[0] == 'mysql':
                return SimpleNamespace(returncode=0)
            if args[:2] == ['php', 'admin/tool/phpunit/cli/init.php']:
                return SimpleNamespace(returncode=init)
            if args[:2] != ['php', 'vendor/bin/phpunit']:
                raise AssertionError('unexpected command')
            code, summary = replies[len(calls)]
            calls.append(Path(args[-1]).stem)
            kwargs['stdout'].write('run %d\n%s\n' % (len(calls), summary))
            Path(args[args.index('--log-junit') + 1]).write_text('<testsuite name="run%d"/>' % len(calls))
            return SimpleNamespace(returncode=code)

        argv = ['standard_phpunit.py', '--tests', ' '.join(names), '--report', str(report)]
        with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', argv), \
                patch.object(runner.subprocess, 'run', fake_run), patch.object(runner.secrets, 'token_hex', return_value='fake'), \
                redirect_stdout(io.StringIO()):
            code = runner.main()
        files = {f.name: f.read_text() for f in (work / 'logs').iterdir() if f.name != 'phpunit-init.log'}
        return code, json.loads(report.read_text()), calls, files


class StandardReportTest(unittest.TestCase):
    def test_duplicates_keep_first_error_and_each_result(self):
        for replies in ([BAD, GOOD], [GOOD, BAD], [GOOD, GOOD], [BAD, (1, 'ERRORS!'), GOOD]):
            with self.subTest(replies=replies):
                plan = [NAME] * len(replies)
                code, report, calls, files = simulate(plan, replies)
                self.assertEqual(calls, plan)
                self.assertEqual(code, int(BAD in replies))
                expected = 'FAIL' if BAD in replies else 'PASS'
                self.assertEqual(report['status'], expected)
                self.assertEqual(report['phpunit'], {'init': 'PASS', NAME: expected})
                self.assertEqual(report['counts'][NAME], BAD[1] if BAD in replies else GOOD[1])
                self.assertIn('test:' + NAME, report['timing_s'])
                self.assertEqual(len(files), 2 * len(plan))
                self.assertEqual(len(report['phpunit_attempts']), len(plan))
                for n, (item, (rc, text)) in enumerate(zip(report['phpunit_attempts'], replies), 1):
                    self.assertEqual((item['test'], item['attempt'], item['exit_code']), (NAME, n, rc))
                    self.assertEqual(item['status'], 'FAIL' if rc else 'PASS')
                    self.assertEqual(item['counts'], text)
                    self.assertGreaterEqual(item['timing_s'], 0)
                    self.assertEqual(files[item['log']], 'run %d\n%s\n' % (n, text))
                    self.assertEqual(files[item['junit']], '<testsuite name="run%d"/>' % n)
                self.assertIn(NAME + '.log', files)
                self.assertIn(NAME + '-junit.xml', files)

    def test_interleaved_security_gates(self):
        a, b = 'rc30_integrated_access_test', 'task_membership_regression_test'
        plan = [a, b, 'other_test', a, b]
        code, report, calls, files = simulate(plan, [BAD, GOOD, GOOD, GOOD, BAD])
        self.assertEqual((code, calls, len(files)), (1, plan, 10))
        self.assertEqual(report['phpunit'], {'init': 'PASS', a: 'FAIL', b: 'FAIL', 'other_test': 'PASS'})
        self.assertEqual([x['test'] for x in report['phpunit_attempts']], plan)
        self.assertEqual([x['attempt'] for x in report['phpunit_attempts']], [1, 1, 1, 2, 2])

    def test_strict_success_criteria(self):
        for reply in [(1, GOOD[1]), (0, 'OK (0 tests, 1 assertion)'), (0, 'OK (1 test, 0 assertions)'),
                      (0, 'OK, but there were issues!'), (0, 'No tests executed!'), (0, '')]:
            with self.subTest(reply=reply):
                code, report, calls, _ = simulate([NAME, NAME], [reply, GOOD])
                self.assertEqual((code, report['status'], report['phpunit'][NAME]), (1, 'FAIL', 'FAIL'))
                self.assertEqual(calls, [NAME, NAME])

    def test_empty_missing_and_failed_init(self):
        for names, init in [([], 0), (['missing_test'] * 2, 0), ([NAME] * 2, 1)]:
            with self.subTest(names=names, init=init):
                code, report, calls, files = simulate(names, [], init)
                self.assertEqual((code, report['status'], calls, files), (1, 'FAIL', [], {}))
                self.assertEqual(report['phpunit']['init'], 'FAIL' if init else 'PASS')
                self.assertEqual([a['status'] for a in report['phpunit_attempts']], ['NOT RUN'] * len(names))
                for name in names:
                    self.assertEqual(report['phpunit'][name], 'NOT RUN')


if __name__ == '__main__':
    unittest.main()
