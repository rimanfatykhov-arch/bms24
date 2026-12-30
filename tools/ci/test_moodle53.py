#!/usr/bin/env python3
"""Offline tests. No Docker, DB, PHP or network."""
from pathlib import Path
import unittest
from unittest.mock import patch

import moodle53 as runner
from moodle53_contract import DIAGNOSTICS, PLUGINS, SUITES, database, diagnostic_records, digest, junit, validate

PLUGIN = 'kbacorporate'
XML = b"""<testsuites>
<testsuite name="/work/moodle/phpunit.xml" tests="2" assertions="3" errors="0" failures="0" skipped="0">
<testsuite name="local_kbacorporate_testsuite" tests="2" assertions="3" errors="0" failures="0" skipped="0">
<testcase class="A" name="test_one" file="/work/moodle/public/local/kbacorporate/tests/a.php" assertions="1"/>
<testcase class="A" name="test_two" file="/work/moodle/public/local/kbacorporate/tests/a.php" assertions="2"/>
</testsuite></testsuite></testsuites>"""
OUTPUT = 'Moodle 5.3.2 (Build: 20261207)\nPHPUnit 11.5.56 by Sebastian Bergmann\nOK (2 tests, 3 assertions)\n'


class Moodle53Test(unittest.TestCase):
    def test_junit_rejects_empty_missing_duplicate_and_bad_results(self):
        self.assertEqual(len(junit(XML, PLUGIN)), 2)
        for bad in [b'<testsuites/>', XML.replace(b'test_one', b'test_two'),
                    XML.replace(b'<testcase ', b'<testcase status="skipped" '),
                    XML.replace(b'<testcase ', b'<testcase status="notrun" '),
                    XML.replace(b'<testcase ', b'<testcase result="failure" '),
                    XML.replace(b'<testsuite ', b'<testsuite disabled="1" '),
                    XML.replace(b'<testsuite ', b'<testsuite incomplete="1" '),
                    XML.replace(b'<testsuite ', b'<testsuite warnings="1" '),
                    XML.replace(b'tests="2"', b'tests="3"'), XML.replace(b'errors="0"', b'errors="1"'),
                    XML.replace(b'skipped="0"', b'skipped="1"'), XML.replace(b'failures="0"', b'failures="1"'),
                    XML.replace(b'assertions="3"', b'assertions="4"'), XML.replace(b'assertions="1"', b'assertions="0"'),
                    XML.replace(b'/>', b'><skipped/></testcase>'), XML.replace(b'public/', b'private/'),
                    XML.replace(b'kbacorporate_testsuite', b'kbacompany_testsuite')]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                junit(bad, PLUGIN)

    def test_per_id_contract_and_native_output(self):
        expected = junit(XML, PLUGIN)
        with patch.dict(SUITES, {PLUGIN: (2, 3, digest(expected), 0, 0)}):
            self.assertEqual(validate(PLUGIN, expected, OUTPUT, 0)['assertions'], 3)
            for bad in (XML.replace(b'test_one', b'test_other'), XML.replace(b'a.php', b'b.php'),
                        XML.replace(b'assertions="1"', b'assertions="T"').replace(b'assertions="2"', b'assertions="1"')
                        .replace(b'assertions="T"', b'assertions="2"')):
                with self.assertRaises(ValueError):
                    validate(PLUGIN, junit(bad, PLUGIN), OUTPUT, 0)
            for code, text in [(1, OUTPUT), (0, ''), (0, OUTPUT.replace('OK', 'FAILED')),
                               (0, OUTPUT + 'warning'), (0, OUTPUT.replace('11.5.56', '9.6.34'))]:
                with self.assertRaises(ValueError):
                    validate(PLUGIN, expected, text, code)

    def test_changed_diagnostic_with_same_totals(self):
        cases = junit(XML, PLUGIN)
        out = OUTPUT.split('OK (')[0] + r"""Configuration: /work/moodle/phpunit.xml
1) Metadata found in doc-comment for class A.
1) /work/moodle/public/lib/example.php:89
Unexpected debugging() call detected.
Debugging: known
* line 595 of /public/local/example.php: call to known()
Triggered by:
* A::test_one
  /work/moodle/public/local/kbacorporate/tests/a.php:1
OK, but there were issues!
Tests: 2, Assertions: 3, PHPUnit Deprecations: 1, Notices: 1.
"""
        seals = tuple(map(digest, diagnostic_records(out)))
        with patch.dict(SUITES, {PLUGIN: (2, 3, digest(cases), 1, 1)}), patch.dict(DIAGNOSTICS, {PLUGIN: seals}):
            validate(PLUGIN, cases, out, 0)
            validate(PLUGIN, cases, out.replace('/', '\\'), 0)
            for bad in ('class A.', 'example.php:89', 'Debugging: known', 'line 595', 'A::test_one'):
                with self.assertRaises(ValueError):
                    validate(PLUGIN, cases, out.replace(bad, bad + ' changed'), 0)
            with self.assertRaises(ValueError):
                validate(PLUGIN, cases, out.replace('Triggered by:', 'Debugging: extra\nTriggered by:'), 0)

    def test_real_engine_identity_and_installed_versions_required(self):
        info = dict(php='8.3.38', interfaces=['lo'], version='8.4.13-13', comment='Percona Server (GPL)',
                    core='2026100502', plugins=PLUGINS.copy())
        database('percona', info)
        database('mariadb', dict(info, version='11.4.14-MariaDB-ubu2404', comment='mariadb.org'))
        for change in (dict(php='8.2.0'), dict(version='8.0.46-37'), dict(comment='MySQL Community'),
                       dict(interfaces=['eth0', 'lo']), dict(core='2026100501'),
                       dict(plugins={'local_kbacompany': '2026112401'}), dict(plugins=dict(PLUGINS, local_kbacorporate='1'))):
            with self.assertRaises(ValueError):
                database('percona', {**info, **change})

    def test_both_suites_are_required_even_after_first_failure(self):
        for missing in SUITES:
            report = dict(engine='mariadb', suites={p: {'status': 'NOT RUN'} for p in SUITES})
            job = runner.Job(Path('.'), Path('.'), report)
            seen = []

            def fake_suite(plugin):
                seen.append(plugin)
                if plugin == missing:
                    raise ValueError('missing JUnit')
                report['suites'][plugin]['status'] = 'PASS'

            with patch.object(job, 'install'), patch.object(job, 'suite', fake_suite), self.assertRaises(ValueError):
                job.run_all()
            self.assertEqual(seen, list(SUITES))
            self.assertIn('error', report['suites'][missing])


if __name__ == '__main__':
    unittest.main()
