"""Fail-closed acceptance of the supported daily-report schema transitions."""
import json
NEW = {'local_kbacompany_dreport', 'local_kbacompany_dreportver', 'local_kbacompany_dreportlink',
       'local_kbacompany_dreportrev', 'local_kbacompany_dreportlog'}
ADR0010_TABLES = {'local_kbacompany_dreportcc', 'local_kbacompany_dreportset'}
# R5a (owner decisions K1-K6): reporting calendar, calendar exceptions, absence periods.
R5A_TABLES = {'local_kbacompany_rptcalendar', 'local_kbacompany_dreportoff', 'local_kbacompany_dreportabs'}
# RC33 PR-2 (owner D1-D4, 24.11.2026): seven additive inbound tables of the disabled fake MAX slice.
INBOUND_TABLES = {'local_kbacompany_inbns', 'local_kbacompany_inbconn', 'local_kbacompany_inbgroup',
                  'local_kbacompany_inbsender', 'local_kbacompany_inbreceipt', 'local_kbacompany_inbhold',
                  'local_kbacompany_inbaudit'}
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
    (2026111100, 2026112500): NEW | ADR0010_TABLES | R5A_TABLES | INBOUND_TABLES,
    (2026111601, 2026112500): ADR0010_TABLES | R5A_TABLES | INBOUND_TABLES,
    (2026112301, 2026112500): R5A_TABLES | INBOUND_TABLES,
    (2026112400, 2026112500): INBOUND_TABLES,
    (2026112401, 2026112500): INBOUND_TABLES,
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
    require(version in (2026111601, 2026112301, 2026112400, 2026112401, 2026112500) and fresh.get('version') == version, 'fresh/upgrade version mismatch')
    require(fresh.get('schemas') and fresh['schemas'] == upgrade.get('schemas'), 'fresh/upgrade full domain schema differs')


def unchanged(first, second):
    for key in ['version', 'tables', 'schemas', 'rows']:
        require(first.get(key) and first[key] == second.get(key), 'repeat/switch changed ' + key)


def switch_preserves(before, disabled, enabled):
    require(before.get('enabled') is True and disabled.get('enabled') is False and enabled.get('enabled') is True,
            'feature switch was not actually exercised')
    require(sum(before.get('rows', {}).get(t, {}).get('count', 0) for t in NEW) > 0, 'no submitted data to preserve')
    unchanged(before, disabled); unchanged(before, enabled)



# R5c reminder regression (owner finding #176, 30.11.2026: a 00:15 Moscow deadline was never reminded).
# The fixture writes each phase's evidence to its own new JSON file and prints nothing. The registered task runs through
# the standard admin/cli/scheduled_task.php under faketime; its stdout is Moodle's task log (mtrace() writes straight to
# STDOUT, ob_start() does not capture it), so only the task's own counter line is read from it, by its exact prefix.
TASK_TRACE = 'BMS daily report reminders: '
TASK_COMPLETE = 'Scheduled task complete'
DEADLINE_0015 = 1795554900  # 2026-11-25 00:15 Europe/Moscow = 2026-11-24 21:15 UTC
SCHEDULE = '20 * * * *'     # db/tasks.php, unchanged by the fix
STAT_KEYS = ('companies', 'checked', 'sent', 'failed')
GROUPS = ('a', 'd', 'c', 'outsider', 'admin')


def _diagnostic(text, limit=2000):
    text = (text or '').strip()
    return text[-limit:] if text else '(empty)'


def _counters(value, keys, label):
    require(isinstance(value, dict) and set(value) == set(keys) and
            all(type(value[k]) is int and value[k] >= 0 for k in keys), 'reminder evidence malformed: ' + label)
    return value


def fixture_result(mode, returncode, stdout, stderr, evidence_text):
    """One fixture phase: exit 0, nothing on stdout/stderr, the whole evidence file as strict JSON."""
    require(returncode == 0, 'reminder fixture %s exited with %r; stderr: %s; stdout: %s'
            % (mode, returncode, _diagnostic(stderr), _diagnostic(stdout)))
    require(not (stdout or '').strip() and not (stderr or '').strip(),
            'reminder fixture %s wrote output; stdout: %s; stderr: %s' % (mode, _diagnostic(stdout), _diagnostic(stderr)))
    require(evidence_text is not None and evidence_text.strip(), 'reminder fixture %s evidence file is missing or empty' % mode)
    try:
        evidence = json.loads(evidence_text)
    except ValueError as error:
        raise RuntimeError('reminder fixture %s evidence is not strict JSON: %s' % (mode, error))
    require(isinstance(evidence, dict), 'reminder fixture %s evidence is not an object' % mode)
    return evidence


def task_run(label, returncode, stdout, stderr):
    """One run of the registered task through admin/cli/scheduled_task.php: completed, exactly one counter line."""
    require(returncode == 0, 'scheduled task run %s exited with %r; stderr: %s; stdout: %s'
            % (label, returncode, _diagnostic(stderr), _diagnostic(stdout)))
    require(not (stderr or '').strip(), 'scheduled task run %s wrote stderr: %s' % (label, _diagnostic(stderr)))
    lines = (stdout or '').splitlines()
    traces = [line for line in lines if line.startswith(TASK_TRACE)]
    others = [line for line in lines if not line.startswith(TASK_TRACE)]
    require(len(traces) == 1 and any(TASK_COMPLETE in line for line in others) and
            not any('fail' in line.lower() or 'skipped' in line.lower() for line in others),
            'scheduled task run %s did not complete cleanly: %s' % (label, _diagnostic(stdout)))
    try:
        trace = json.loads(traces[0][len(TASK_TRACE):])
    except ValueError:
        raise RuntimeError('scheduled task run %s trace is not strict JSON: %s' % (label, _diagnostic(traces[0])))
    trace = _counters(trace, STAT_KEYS, 'task trace ' + label)
    require(trace['failed'] == 0, 'scheduled task run %s reported a failed reminder' % label)
    return trace


def reminder_regression(p):
    """Accept the whole sequence: 00:15 window and its registered run first, then the direct service checks."""
    setup = p['setup']
    require(setup.get('status') == 'PASS' and setup.get('version') == 2026112401 and setup.get('task_registered') is True
            and setup.get('provider_registered') is True, 'reminder setup evidence missing')
    require(setup.get('schedule') == SCHEDULE, 'registered schedule changed: %r' % setup.get('schedule'))
    require(setup.get('deadline') == DEADLINE_0015 and setup.get('window_start') == DEADLINE_0015 - 3600,
            'unexpected 00:15 deadline or window')
    run = setup.get('registered_run')
    require(type(run) is int and setup['window_start'] <= run < DEADLINE_0015, 'no registered run inside the window')
    require(len(setup.get('a', [])) == 2 and len(setup.get('d', [])) == 2 and len(setup.get('c', [])) == 1,
            'unexpected synthetic membership')
    require(abs(p['clock'] - p['clock_expected']) <= 120, 'faketime did not move the PHP clock')
    counts = {}
    for name in ('before', 'after_boundary', 'after_run', 'after_repeat', 'after_service'):
        evidence = p[name]
        require(set(evidence) == set(GROUPS), 'reminder counts malformed: ' + name)
        counts[name] = {g: _counters(evidence[g], ('notifications', 'messages'), name + '.' + g) for g in GROUPS}
    zero = {'notifications': 0, 'messages': 0}
    two = {'notifications': 2, 'messages': 2}
    require(all(counts['before'][g] == zero for g in GROUPS), 'synthetic data is not clean before the task')
    # The deadline itself and after it: the registered task sends nothing.
    require(p['task_deadline']['sent'] == 0 and p['task_after_deadline']['sent'] == 0,
            'reminder sent at or after the deadline')
    require(counts['after_boundary'] == counts['before'], 'rows changed at or after the deadline')
    # The registered run inside the window, before any direct service call: one reminder per member of A.
    require(p['task_run']['sent'] == 2, 'registered task did not remind each member once: %r' % p['task_run'])
    require(counts['after_run']['a'] == two, 'not one BMS row and one Moodle message per member')
    require(all(counts['after_run'][g] == zero for g in ('d', 'c', 'outsider', 'admin')),
            'reminder reached a non-member, a calendar-off company or another deadline')
    require(p['task_repeat']['sent'] == 0 and counts['after_repeat'] == counts['after_run'],
            'repeated registered run sent again')
    service = {k: _counters(p['service'].get(k), STAT_KEYS, k)
               for k in ('daytime_run1', 'daytime_run2', 'daytime_later', 'a_window_again')}
    require(all(s['failed'] == 0 for s in service.values()), 'service reported a failed reminder')
    require(service['daytime_run1']['sent'] == 2, 'daytime deadline did not remind each member once')
    require(service['daytime_run2']['sent'] == 0 and service['daytime_later']['sent'] == 0 and
            service['a_window_again']['sent'] == 0, 'repeated service run sent again')
    require(counts['after_service']['d'] == two and counts['after_service']['a'] == two and
            all(counts['after_service'][g] == zero for g in ('c', 'outsider', 'admin')), 'service rows/messages mismatch')
    require(p['finish'].get('enabled_restored') is True, 'dailyreports_enabled was not restored')
    return {'deadline': DEADLINE_0015, 'window_start': setup['window_start'], 'registered_run': run,
            'schedule': setup['schedule'], 'server_timezone': setup.get('server_timezone'),
            'task': {k: p[k] for k in ('task_deadline', 'task_after_deadline', 'task_run', 'task_repeat')},
            'service': service, 'counts': counts}
