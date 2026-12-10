import copy
import unittest
import json
from daily_reports_upgrade_policy import ADR0010_TABLES, INBOUND_TABLES, NEW, R5A_TABLES, upgraded, fresh_equal, unchanged, switch_preserves
from daily_reports_upgrade_policy import (DEADLINE_0015, GROUPS, SCHEDULE, TASK_TRACE, fixture_result,
                                          reminder_regression, task_run)


def add_tables(before, version, tables):
    after = copy.deepcopy(before)
    after['version'] = version
    schema = before['schemas']['local_kbacompany_task']
    for name in sorted(tables):
        after['tables'].append(name)
        after['schemas'][name] = copy.deepcopy(schema)
        after['rows'][name] = {'count': 0, 'sha256': 'empty'}
    return after


def fixture():
    table='local_kbacompany_task';schema={'columns':{'id':{'type':'bigint'}},'indexes':{}}
    before={'version':2026111100,'enabled':False,'tables':[table],'schemas':{table:schema},
            'rows':{table:{'count':1,'sha256':'original'}}}
    return before, add_tables(before, 2026111601, NEW)


class UpgradePolicyTest(unittest.TestCase):
    def test_additive_upgrade_and_fresh_schema(self):
        before,after=fixture();upgraded(before,after);fresh_equal(after,after);unchanged(after,after)

    def test_r5c_adds_no_tables(self):
        r0, r1r2 = fixture()
        r1r2['rows']['local_kbacompany_dreport'] = {'count': 1, 'sha256': 'submitted'}
        r5a = add_tables(r1r2, 2026112400, ADR0010_TABLES | R5A_TABLES)
        r5c = copy.deepcopy(r5a); r5c['version'] = 2026112401
        upgraded(r5a, r5c)
        upgraded(r1r2, add_tables(r1r2, 2026112401, ADR0010_TABLES | R5A_TABLES))
        fresh_equal(add_tables(r0, 2026112401, NEW | ADR0010_TABLES | R5A_TABLES), r5c)
        extra = add_tables(r5a, 2026112401, {'local_kbacompany_dreportrem'})
        with self.assertRaises(RuntimeError):
            upgraded(r5a, extra)
        missing = copy.deepcopy(r5a)
        missing['tables'].remove('local_kbacompany_dreportabs')
        with self.assertRaises(RuntimeError):
            upgraded(missing, add_tables(missing, 2026112401, set()))

    def test_r5a_upgrade_from_every_supported_origin(self):
        r0, r1r2 = fixture()
        r1r2['rows']['local_kbacompany_dreport'] = {'count': 1, 'sha256': 'submitted'}
        candidate = add_tables(r1r2, 2026112400, ADR0010_TABLES | R5A_TABLES)
        upgraded(r1r2, candidate)
        fresh = add_tables(r0, 2026112400, NEW | ADR0010_TABLES | R5A_TABLES)
        upgraded(r0, fresh)
        fresh_equal(fresh, candidate)
        adr0010 = add_tables(r1r2, 2026112301, ADR0010_TABLES)
        upgraded(adr0010, add_tables(adr0010, 2026112400, R5A_TABLES))
        for name in sorted(R5A_TABLES):
            bad = copy.deepcopy(candidate)
            bad['rows'][name]['count'] = 1
            with self.subTest(table=name), self.assertRaises(RuntimeError):
                upgraded(r1r2, bad)
        missing = copy.deepcopy(adr0010)
        missing['tables'].remove('local_kbacompany_dreportcc')
        with self.assertRaises(RuntimeError):
            upgraded(missing, add_tables(missing, 2026112400, R5A_TABLES))

    def test_adr0010_upgrade_from_both_supported_origins(self):
        r0, r1r2 = fixture()
        r1r2['rows']['local_kbacompany_dreport'] = {'count': 1, 'sha256': 'submitted'}
        candidate = add_tables(r1r2, 2026112301, ADR0010_TABLES)
        upgraded(r1r2, candidate)
        fresh = add_tables(r0, 2026112301, NEW | ADR0010_TABLES)
        upgraded(r0, fresh)
        fresh_equal(fresh, candidate)
        for name in sorted(ADR0010_TABLES):
            bad = copy.deepcopy(candidate)
            bad['rows'][name]['count'] = 1
            with self.subTest(table=name), self.assertRaises(RuntimeError):
                upgraded(r1r2, bad)
        bad = copy.deepcopy(candidate)
        bad['rows']['local_kbacompany_dreport']['sha256'] = 'lost'
        with self.assertRaises(RuntimeError):
            upgraded(r1r2, bad)
        bad = copy.deepcopy(candidate)
        bad['enabled'] = True
        with self.assertRaises(RuntimeError):
            upgraded(r1r2, bad)
        missing = copy.deepcopy(r1r2)
        missing['tables'].remove('local_kbacompany_dreport')
        with self.assertRaises(RuntimeError):
            upgraded(missing, candidate)

    def test_rc33_inbound_upgrade_from_every_supported_origin(self):
        r0, r1r2 = fixture()
        r1r2['rows']['local_kbacompany_dreport'] = {'count': 1, 'sha256': 'submitted'}
        candidate = add_tables(r1r2, 2026112500, ADR0010_TABLES | R5A_TABLES | INBOUND_TABLES)
        upgraded(r1r2, candidate)
        fresh = add_tables(r0, 2026112500, NEW | ADR0010_TABLES | R5A_TABLES | INBOUND_TABLES)
        upgraded(r0, fresh)
        fresh_equal(fresh, candidate)
        adr0010 = add_tables(r1r2, 2026112301, ADR0010_TABLES)
        upgraded(adr0010, add_tables(adr0010, 2026112500, R5A_TABLES | INBOUND_TABLES))
        r5a = add_tables(adr0010, 2026112400, R5A_TABLES)
        upgraded(r5a, add_tables(r5a, 2026112500, INBOUND_TABLES))
        # The R5a tables are not optional on the way to the inbound step.
        with self.assertRaises(RuntimeError):
            upgraded(adr0010, add_tables(adr0010, 2026112500, INBOUND_TABLES))
        no_r5a = copy.deepcopy(r5a)
        no_r5a['tables'].remove('local_kbacompany_rptcalendar')
        with self.assertRaises(RuntimeError):
            upgraded(no_r5a, add_tables(no_r5a, 2026112500, INBOUND_TABLES))
        for name in sorted(INBOUND_TABLES):
            bad = copy.deepcopy(candidate)
            bad['rows'][name]['count'] = 1
            with self.subTest(table=name), self.assertRaises(RuntimeError):
                upgraded(r1r2, bad)
        missing = copy.deepcopy(adr0010)
        missing['tables'].remove('local_kbacompany_dreportcc')
        with self.assertRaises(RuntimeError):
            upgraded(missing, add_tables(missing, 2026112500, R5A_TABLES | INBOUND_TABLES))

    def test_missing_extra_table_wrong_version_or_old_data_change_fail(self):
        for what in ['missing','extra','version','data','schema','backfill','empty']:
            before,after=fixture()
            if what=='missing':after['tables'].remove(next(iter(NEW)))
            if what=='extra':after['tables'].append('unexpected')
            if what=='version':before['version']=2026101878
            if what=='data':after['rows']['local_kbacompany_task']['sha256']='changed'
            if what=='schema':after['schemas']['local_kbacompany_task']['columns']['x']={}
            if what=='backfill':after['rows'][next(iter(NEW))]['count']=1
            if what=='empty':before['rows']={}
            with self.subTest(what=what),self.assertRaises(RuntimeError):upgraded(before,after)

    def test_fresh_difference_and_repeat_data_loss_fail(self):
        _,after=fixture();bad=copy.deepcopy(after);bad['schemas'][next(iter(NEW))]['columns']['id']['type']='varchar'
        with self.assertRaises(RuntimeError):fresh_equal(after,bad)
        bad=copy.deepcopy(after);bad['rows']['local_kbacompany_task']['sha256']='lost'
        with self.assertRaises(RuntimeError):unchanged(after,bad)

    def test_switch_needs_existing_data_and_exact_round_trip(self):
        _,before=fixture();before['enabled']=True;disabled=copy.deepcopy(before);disabled['enabled']=False
        with self.assertRaises(RuntimeError):switch_preserves(before,disabled,before)
        before['rows'][next(iter(NEW))]['count']=2;disabled=copy.deepcopy(before);disabled['enabled']=False
        switch_preserves(before,disabled,before)
        disabled['rows'][next(iter(NEW))]['count']=0
        with self.assertRaises(RuntimeError):switch_preserves(before,disabled,before)



RUN = DEADLINE_0015 - 3600 + 300  # 23:20 Moscow: the hourly :20 run inside [23:15, 00:15)
ZERO = {'notifications': 0, 'messages': 0}
TWO = {'notifications': 2, 'messages': 2}


def stats(sent, companies=2, checked=2):
    return {'companies': companies, 'checked': checked, 'sent': sent, 'failed': 0}


def counts(**groups):
    return {g: dict(groups.get(g, ZERO)) for g in GROUPS}


def regression():
    setup = {'status': 'PASS', 'version': 2026112401, 'task_registered': True, 'provider_registered': True,
             'schedule': SCHEDULE, 'deadline': DEADLINE_0015, 'window_start': DEADLINE_0015 - 3600,
             'registered_run': RUN, 'a': [11, 12], 'd': [21, 22], 'c': [31], 'outsider': 41, 'admin': 2,
             'server_timezone': 'UTC'}
    return {'setup': setup, 'clock': RUN + 1, 'clock_expected': RUN, 'before': counts(),
            'task_deadline': stats(0, checked=0), 'task_after_deadline': stats(0, checked=0), 'after_boundary': counts(),
            'task_run': stats(2), 'after_run': counts(a=TWO), 'task_repeat': stats(0), 'after_repeat': counts(a=TWO),
            'service': {'daytime_run1': stats(2), 'daytime_run2': stats(0), 'daytime_later': stats(0),
                        'a_window_again': stats(0)},
            'after_service': counts(a=TWO, d=TWO), 'finish': {'enabled_restored': True}}


def cli(sent=0, extra=''):
    return ('Execute scheduled task: Daily reports: morning reminder about an unsent report\n'
            '... started 23:20:00. Current memory use 20.0 MB.\n' + extra +
            TASK_TRACE + json.dumps(stats(sent), separators=(',', ':')) + '\n'
            '... used 30 dbqueries\n... used 0.1 seconds\n'
            'Scheduled task complete: Daily reports: morning reminder about an unsent report\n')


class ReminderRegressionTest(unittest.TestCase):
    def test_00_15_window_registered_run_then_service_pass(self):
        summary = reminder_regression(regression())
        self.assertEqual(RUN, summary['registered_run'])
        self.assertEqual(2, summary['task']['task_run']['sent'])

    def test_run_46245994829_polluted_stdout_is_not_fixture_evidence(self):
        # The task's mtrace() lines reached stdout before the old fixture JSON (fwrite(STDOUT) bypasses ob_start).
        polluted = TASK_TRACE + json.dumps(stats(0)) + '\n' + json.dumps({'status': 'PASS'})
        with self.assertRaises(ValueError):
            json.loads(polluted)
        with self.assertRaisesRegex(RuntimeError, 'wrote output'):
            fixture_result('setup', 0, polluted, '', json.dumps({'status': 'PASS'}))
        with self.assertRaisesRegex(RuntimeError, 'evidence file is missing'):
            fixture_result('setup', 0, '', '', None)

    def test_fixture_evidence_must_be_strict_json_without_extraction(self):
        for text in ('', '   ', 'notice {"status": "PASS"}', '{"status": "PASS"} tail', '[]'):
            with self.assertRaises(RuntimeError):
                fixture_result('count', 0, '', '', text)
        self.assertEqual({'a': 1}, fixture_result('count', 0, '', '', '{"a": 1}'))

    def test_exit_code_reports_stderr_and_stdout(self):
        with self.assertRaisesRegex(RuntimeError, r'setup exited with 1; stderr: reminder cron: no registered run'):
            fixture_result('setup', 1, '', 'reminder cron: no registered run inside the 00:15 window\n', None)
        with self.assertRaisesRegex(RuntimeError, r'task_run exited with 255; stderr: \(empty\); stdout: PHP Fatal'):
            task_run('task_run', 255, 'PHP Fatal error: boom', '')

    def test_registered_task_output(self):
        self.assertEqual(2, task_run('task_run', 0, cli(2), '')['sent'])
        bad = {
            'did not complete cleanly': [cli(0).replace('Scheduled task complete', 'Cron is disabled'),
                                         cli(0) + TASK_TRACE + '{}\n',
                                         cli(0, 'BMS daily report reminder skipped: dml_exception\n'),
                                         cli(0).replace('Scheduled task complete', 'Scheduled task failed')],
            'not strict JSON': [cli(0).replace(json.dumps(stats(0), separators=(',', ':')), '{oops}')],
            'malformed': [cli(0).replace('"sent":0', '"sent":"0"')],
            'wrote stderr': [None],
        }
        for reason, outputs in bad.items():
            for out in outputs:
                with self.assertRaisesRegex(RuntimeError, reason):
                    if out is None:
                        task_run('task_run', 0, cli(0), 'PHP Warning: x')
                    else:
                        task_run('task_run', 0, out, '')
        failed = cli(0).replace('"failed":0', '"failed":1')
        with self.assertRaisesRegex(RuntimeError, 'failed reminder'):
            task_run('task_run', 0, failed, '')

    def test_window_send_and_duplicate_failures(self):
        cases = {
            'no registered run inside the window': lambda p: p['setup'].update(registered_run=DEADLINE_0015),
            'registered schedule changed': lambda p: p['setup'].update(schedule='*/5 * * * *'),
            'unexpected 00:15 deadline': lambda p: p['setup'].update(deadline=DEADLINE_0015 + 3600),
            'faketime did not move': lambda p: p.update(clock=-1),
            'not clean before': lambda p: p['before']['a'].update(notifications=1),
            'at or after the deadline': lambda p: p['task_after_deadline'].update(sent=1),
            'rows changed at or after': lambda p: p['after_boundary']['a'].update(messages=1),
            'did not remind each member once': lambda p: p['task_run'].update(sent=1),
            'one BMS row and one Moodle message': lambda p: p['after_run']['a'].update(messages=1),
            'non-member': lambda p: [p[k]['outsider'].update(notifications=1) for k in ('after_run', 'after_repeat')],
            'repeated registered run': lambda p: p['after_repeat']['a'].update(notifications=3),
            'daytime deadline': lambda p: p['service']['daytime_run1'].update(sent=1),
            'repeated service run': lambda p: p['service']['a_window_again'].update(sent=1),
            'service rows/messages': lambda p: p['after_service']['c'].update(notifications=1),
            'not restored': lambda p: p.update(finish={}),
            'malformed': lambda p: p['after_run']['d'].update(messages='0'),
        }
        for reason, mutate in cases.items():
            p = regression(); mutate(p)
            with self.assertRaisesRegex(RuntimeError, reason):
                reminder_regression(p)

if __name__=='__main__':unittest.main()
