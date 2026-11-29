"""Fail-closed acceptance of the supported daily-report schema transitions."""
import json
NEW = {'local_kbacompany_dreport', 'local_kbacompany_dreportver', 'local_kbacompany_dreportlink',
       'local_kbacompany_dreportrev', 'local_kbacompany_dreportlog'}
ADR0010_TABLES = {'local_kbacompany_dreportcc', 'local_kbacompany_dreportset'}
# R5a (owner decisions K1-K6): reporting calendar, calendar exceptions, absence periods.
R5A_TABLES = {'local_kbacompany_rptcalendar', 'local_kbacompany_dreportoff', 'local_kbacompany_dreportabs'}
ADDITIONS = {
    (2026111100, 2026111601): NEW,
    (2026111100, 2026112301): NEW | ADR0010_TABLES,
    (2026111601, 2026112301): ADR0010_TABLES,
    (2026111100, 2026112400): NEW | ADR0010_TABLES | R5A_TABLES,
    (2026111601, 2026112400): ADR0010_TABLES | R5A_TABLES,
    (2026112301, 2026112400): R5A_TABLES,
    # R5c registers a scheduled task and a message provider only: no table changes.
    (2026111100, 2026112401): NEW | ADR0010_TABLES | R5A_TABLES,
    (2026111601, 2026112401): ADR0010_TABLES | R5A_TABLES,
    (2026112301, 2026112401): R5A_TABLES,
    (2026112400, 2026112401): set(),
}


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def upgraded(before, after):
    transition = (before.get('version'), after.get('version'))
    require(transition in ADDITIONS, 'unsupported daily-report upgrade: %r -> %r' % transition)
    added = ADDITIONS[transition]
    old = set(before.get('tables', [])); current = set(after.get('tables', []))
    if transition[0] == 2026111601:
        require(NEW <= old, 'R1/R2 baseline tables missing')
    if transition[0] == 2026112301:
        require(NEW | ADR0010_TABLES <= old, 'ADR-0010 baseline tables missing')
    if transition[0] == 2026112400:
        require(NEW | ADR0010_TABLES | R5A_TABLES <= old, 'R5a baseline tables missing')
    require(old and not old & added and current == old | added, 'unexpected upgrade table inventory')
    require(isinstance(before.get('enabled'), bool) and before['enabled'] is after.get('enabled'),
            'feature switch changed during the upgrade')
    require(before.get('schemas') and before.get('rows'), 'baseline schema/data evidence missing')
    for table in old:
        require(before['schemas'][table] == after.get('schemas', {}).get(table), 'existing schema changed: ' + table)
        require(before['rows'][table] == after.get('rows', {}).get(table), 'existing data changed: ' + table)
    for table in added:
        require(after.get('schemas', {}).get(table, {}).get('columns'), 'new schema missing: ' + table)
        require(after.get('rows', {}).get(table, {}).get('count') == 0, 'unexpected backfill: ' + table)


def fresh_equal(fresh, upgrade):
    version = upgrade.get('version')
    require(version in (2026111601, 2026112301, 2026112400, 2026112401) and fresh.get('version') == version, 'fresh/upgrade version mismatch')
    require(fresh.get('schemas') and fresh['schemas'] == upgrade.get('schemas'), 'fresh/upgrade full domain schema differs')


def unchanged(first, second):
    for key in ['version', 'tables', 'schemas', 'rows']:
        require(first.get(key) and first[key] == second.get(key), 'repeat/switch changed ' + key)


def switch_preserves(before, disabled, enabled):
    require(before.get('enabled') is True and disabled.get('enabled') is False and enabled.get('enabled') is True,
            'feature switch was not actually exercised')
    require(sum(before.get('rows', {}).get(t, {}).get('count', 0) for t in NEW) > 0, 'no submitted data to preserve')
    unchanged(before, disabled); unchanged(before, enabled)


# R5c reminder cron evidence. The PHP fixture writes its report to a dedicated file; stdout belongs to Moodle, because
# mtrace() writes straight to STDOUT (fwrite, not caught by ob_start) and the scheduled task traces its counters there.
TASK_TRACE = 'BMS daily report reminders: '
REMINDER_COUNTS = ('before', 'after_run1', 'after_repeats', 'after_task1', 'after_task2')
REMINDER_RUNS = ('run1', 'run2', 'run3_later_same_morning')
STAT_KEYS = ('companies', 'checked', 'sent', 'failed')


def _counters(value, keys, label):
    require(isinstance(value, dict) and set(value) == set(keys) and
            all(type(value[k]) is int and value[k] >= 0 for k in keys), 'reminder cron evidence malformed: ' + label)
    return value


def _diagnostic(text, limit=2000):
    text = (text or '').strip()
    return text[-limit:] if text else '(empty)'


def reminder_cron(returncode, stdout, stderr, evidence_text, members=2):
    """Strict acceptance of the reminder cron fixture: exit code, the separate JSON evidence and the task trace."""
    require(returncode == 0, 'reminder cron fixture exited with %r; stderr: %s; stdout: %s'
            % (returncode, _diagnostic(stderr), _diagnostic(stdout)))
    require(evidence_text is not None and evidence_text.strip(), 'reminder cron evidence file is missing or empty')
    try:
        evidence = json.loads(evidence_text)
    except ValueError as error:
        raise RuntimeError('reminder cron evidence is not strict JSON: %s' % error)
    require(isinstance(evidence, dict) and evidence.get('status') == 'PASS' and evidence.get('version') == 2026112401
            and evidence.get('task_registered') is True and evidence.get('provider_registered') is True,
            'reminder cron evidence missing')
    counts = {k: _counters(evidence.get(k), ('notifications', 'messages', 'admin'), k) for k in REMINDER_COUNTS}
    runs = {k: _counters(evidence.get(k), STAT_KEYS, k) for k in REMINDER_RUNS}
    require(runs['run1']['sent'] == members and runs['run1']['failed'] == 0, 'first run did not remind each member once')
    for kind in ('notifications', 'messages'):
        require(counts['after_run1'][kind] - counts['before'][kind] == members, 'first run rows/messages mismatch')
    require(runs['run2']['sent'] == 0 and runs['run3_later_same_morning']['sent'] == 0 and
            runs['run2']['failed'] == 0 and runs['run3_later_same_morning']['failed'] == 0, 'repeated run sent again')
    require(counts['after_repeats'] == counts['after_run1'], 'repeated run changed notifications or messages')
    require(counts['after_task2'] == counts['after_task1'], 'second scheduled task execution duplicated')
    require(counts['after_task2']['admin'] == 0, 'a non-member administrator was reminded')
    # stdout: exactly the two traces of the scheduled task, nothing else (no notice, debugging or skipped send).
    lines = (stdout or '').splitlines()
    require(len(lines) == 2 and all(line.startswith(TASK_TRACE) for line in lines),
            'unexpected reminder cron stdout: %s' % _diagnostic(stdout))
    traces = []
    for line in lines:
        try:
            traces.append(_counters(json.loads(line[len(TASK_TRACE):]), STAT_KEYS, 'task trace'))
        except ValueError:
            raise RuntimeError('reminder task trace is not strict JSON: %s' % _diagnostic(line))
    require(all(t['failed'] == 0 for t in traces), 'scheduled task reported a failed reminder')
    require(traces[1]['sent'] == 0, 'second scheduled task execution sent again')
    require(counts['after_task1']['notifications'] - counts['after_repeats']['notifications'] == traces[0]['sent'],
            'scheduled task trace does not match the stored reminders')
    return evidence, traces
