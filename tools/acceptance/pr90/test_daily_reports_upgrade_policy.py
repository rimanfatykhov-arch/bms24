import copy
import unittest
import json
from daily_reports_upgrade_policy import ADR0010_TABLES, NEW, R5A_TABLES, upgraded, fresh_equal, unchanged, switch_preserves
from daily_reports_upgrade_policy import TASK_TRACE, reminder_cron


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


def reminder_evidence():
    stats = lambda sent: {'companies': 1, 'checked': 2, 'sent': sent, 'failed': 0}
    before = {'notifications': 0, 'messages': 0, 'admin': 0}
    after = {'notifications': 2, 'messages': 2, 'admin': 0}
    return {'version': 2026112401, 'enabled_before': False, 'task_registered': True, 'provider_registered': True,
            'before': before, 'run1': stats(2), 'after_run1': dict(after), 'run2': stats(0),
            'run3_later_same_morning': stats(0), 'after_repeats': dict(after), 'after_task1': dict(after),
            'after_task2': dict(after), 'status': 'PASS'}


def task_stdout(first=0, second=0):
    trace = lambda sent: TASK_TRACE + json.dumps({'companies': 1, 'checked': 0, 'sent': sent, 'failed': 0},
                                                 separators=(',', ':'))
    return trace(first) + '\n' + trace(second) + '\n'


class ReminderCronEvidenceTest(unittest.TestCase):
    def test_separate_evidence_file_and_strict_task_trace_pass(self):
        evidence, traces = reminder_cron(0, task_stdout(), '', json.dumps(reminder_evidence()))
        self.assertEqual('PASS', evidence['status'])
        self.assertEqual([0, 0], [t['sent'] for t in traces])

    def test_run_46245994829_polluted_stdout_is_not_parsed_as_evidence(self):
        # The failed rehearsal: the task's mtrace() lines precede the old stdout JSON (fwrite(STDOUT) bypasses ob_start).
        polluted = task_stdout() + json.dumps(reminder_evidence())
        with self.assertRaises(ValueError):
            json.loads(polluted)
        with self.assertRaisesRegex(RuntimeError, 'evidence file is missing'):
            reminder_cron(0, polluted, '', None)
        with self.assertRaisesRegex(RuntimeError, 'unexpected reminder cron stdout'):
            reminder_cron(0, polluted, '', json.dumps(reminder_evidence()))

    def test_evidence_must_be_strict_json_without_extraction(self):
        for text in ('', '   ', 'notice ' + json.dumps(reminder_evidence()), json.dumps(reminder_evidence()) + ' tail',
                     '[]', json.dumps(dict(reminder_evidence(), status='FAIL'))):
            with self.assertRaises(RuntimeError):
                reminder_cron(0, task_stdout(), '', text)

    def test_exit_code_reports_stderr_and_stdout(self):
        with self.assertRaisesRegex(RuntimeError, r'exited with 1; stderr: reminder cron: repeated run sent again'):
            reminder_cron(1, task_stdout(), 'reminder cron: repeated run sent again\n', None)
        with self.assertRaisesRegex(RuntimeError, r'exited with 255; stderr: \(empty\); stdout: PHP Fatal'):
            reminder_cron(255, 'PHP Fatal error: boom', '', json.dumps(reminder_evidence()))

    def test_send_counter_and_duplicate_failures(self):
        cases = {
            'first run did not remind': lambda e: e['run1'].update(sent=1),
            'rows/messages mismatch': lambda e: e['after_run1'].update(messages=1),
            'repeated run sent again': lambda e: e['run2'].update(sent=1),
            'repeated run changed': lambda e: e['after_repeats'].update(notifications=3),
            'second scheduled task execution duplicated': lambda e: e['after_task2'].update(messages=3),
            'non-member administrator': lambda e: [e[k].update(admin=1) for k in ('after_task1', 'after_task2')],
            'malformed': lambda e: e['run1'].update(sent='2'),
            'evidence missing': lambda e: e.update(version=2026112400),
        }
        for reason, mutate in cases.items():
            evidence = reminder_evidence(); mutate(evidence)
            with self.assertRaisesRegex(RuntimeError, reason):
                reminder_cron(0, task_stdout(), '', json.dumps(evidence))

    def test_task_trace_must_be_exact(self):
        good = json.dumps(reminder_evidence())
        bad = {
            'unexpected reminder cron stdout': [task_stdout().splitlines()[0] + '\n',
                                                'Debugging: x\n' + task_stdout(),
                                                task_stdout() + 'BMS daily report reminder skipped: dml_exception\n'],
            'second scheduled task execution sent again': [task_stdout(0, 1)],
            'does not match the stored reminders': [task_stdout(1, 0)],
            'not strict JSON': [TASK_TRACE + '{oops}\n' + TASK_TRACE + '{}\n'],
        }
        for reason, outputs in bad.items():
            for out in outputs:
                with self.assertRaisesRegex(RuntimeError, reason):
                    reminder_cron(0, out, '', good)


if __name__=='__main__':unittest.main()
