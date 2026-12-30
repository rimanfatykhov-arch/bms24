"""The install/upgrade slice of PR48 FULL (diagnostic0901). No Corporate2613 or PHPUnit verdicts."""
import json
import re

from moodle53_contract import PLUGINS, database, digest, require, sha

DRIVER = '5dd9fe4dae0b0c74e91890984897378f8fd1123163df76bed81f4237282050de'
# Commit, Company version and subtree, Corporate version. PR53 and PR56 share a version, not a tree.
HISTORY = {
    'from1645': ('740fce16db15bb3551071cc11fe584c680fd738d', '2026101645', '40722985f38abc37b822aafc0e75c8d5a09d5bf1', '2026092111'),
    'from1879': ('eccc1eb221df90675067b1011e986702d96a4985', '2026101879', '769709547759174577090b804e7c87ede02d9902', '2026092111'),
    'from0890': ('e06cc96e2933e9142c1d51d2fcfa06b159737718', '2026110890', 'd7d44098a0f0bdec255322c0f54d5028d439bb36', '2026102610'),
    'from0900': ('5c59057cb7af3fd545cd661bb7c2b3daa5ae7cd9', '2026110900', '4699218afbabab73e479e4fedd44e2cb16463562', '2026102610'),
    'from0901': ('1146e1bc330621ffcfa7dcb3881a2188110904c8', '2026110901', '73aea345f42fbf05ef5ba21102f95aa436bb3fcc', '2026110901'),
    'from0804': ('d4887103c13f45c42b73b455a95dba142d7ba116', '2026110804', 'b8bc7846fed77b9bc1755b237f6e4246c3ff744a', '2026092111'),
    'frompr530902': ('28a60d010d8c59fd301a2bf1b2df628e38fb79dc', '2026110902', 'da8de78e19116289be4a808b02eca8d47becfd13', '2026102610'),
    'frompr560902': ('1ced6b88e5933bb8d63aa1806411ac4d8a6a5443', '2026110902', '90cff8b8b05598ed2c5555b611b5141e6c9f4540', '2026110901'),
    'frompr570903': ('1bfa75bf439e8cf45725c2c3bb69ca01b543fb01', '2026110903', '23285b121d7ab8777efb77ef2eb7d950269156cb', '2026110901'),
    'frompr580904': ('d3a16c3d08b9b10ac7edc32658157aa7f237e9a0', '2026110904', '4e421ce1738ebb96028b01d095d619093219a3ea', '2026110901'),
    'frompr590905': ('2446347adf26ebb9e1520414a65c89e930dadba2', '2026110905', '3e2a841644fa7f537f73072cb26d94256cae2314', '2026110901'),
    'frompr650906': ('4e5482df3d5bd8fd4cc604c070ed8728e7c0fc17', '2026110906', '926626e2a8415a4fe72f6e618669606c7d8f31ff', '2026110901'),
    'frompr671001': ('34763fd4b8980d36bf6de0a309a7737693e9e3dc', '2026111001', 'b596dbd8a48cc3d38e5fa7edfe2fd95cc542e653', '2026110901'),
    'fromprod2026112301': ('48eba88dbccf37f826e57a35636e11bdade12b32', '2026112301', '1bd7f4ad768973a6e883d128b0f2a55ed2762f18', '2026111100'),
    'fromprod2026112400': ('6cd6c3553fb49958c14a73248b9cc6cbedd8b9f7', '2026112400', '576a46c6f2b15bad8086f0b1fdcb2bd47b9ad860', '2026111100'),
}
CORPORATE = {
    '2026092111': '5b65405d874935a36a853d3fa50d8a243d6213ce',
    '2026102610': 'f42c36f033a8b07676a598408b75b9b428947e60',
    '2026110901': 'b52363b66808f22ba1cdbdba065d1cdeea0031d9',
    '2026111100': '92f3a35d7a8f5470638d191a62826407a906b60d',
}
NAMES = ('fresh', *HISTORY)
REPORTS = ('fromprod2026112301', 'fromprod2026112400')
ADDED = {'mdl_local_kbacompany_' + t for t in ('dreportabs', 'dreportoff', 'rptcalendar')}
TASK = r'local_kbacompany\task\send_daily_report_reminders'
CRON = ('cron-dailyreport-reminder-1', 'cron-dailyreport-reminder-2')
VERIFY = 'PASS preserved synthetic two-tenant data and new-column defaults'
SEED = ('PASS seeded {} synthetic task/deviation/document-history/membership/competency/'
        'daily-report rows across two tenant UUIDs; not an ACL test')
SNAPSHOT = 'PASS plugin schema snapshot: {} tables'


def profiles(head, trees):
    pairs = {'fresh': {p: (head, trees[p], v) for p, v in PLUGINS.items()}}
    for name, (source, version, tree, corporate) in HISTORY.items():
        dependency = HISTORY['from1645'][0] if name in ('from1879', 'from0804') else source
        pairs[name] = {'local_kbacompany': (source, tree, version),
                       'local_kbacorporate': (dependency, CORPORATE[corporate], corporate)}
    return pairs


def steps(name):
    result = ['install', 'historical-schema', 'seed']
    if name in HISTORY:
        result.append('upgrade')
    if name in REPORTS:
        result.extend(('upgrade-repeat', *CRON))
    return result + ['candidate-schema', 'verify-data', 'snapshot', 'repeat-upgrade',
                     'verify-repeat', 'repeat-snapshot', 'repeat-schema-equality']


def parse(data):
    def unique(items):
        obj = dict(items)
        require(len(items) == len(obj), 'duplicate output key')
        return obj
    return json.loads(data, object_pairs_hook=unique)


def rows(name):
    return 20 if name in ('fresh', *REPORTS) else 12


def evidence(name, label, code, output):
    """Both streams matter: upgrade.php writes its successful no-op to STDERR."""
    require(type(code) is int and code == 0 and output.strip(), 'failed or silent step')
    lines = output.decode().strip().splitlines()
    require(not re.search(rb'(?:Fatal error|Parse error|Warning|Uncaught|Notice):|Scheduled task failed',
                          output, re.I), 'step reported errors')
    if label == 'install':
        valid = lines.count('Installation completed successfully.') == 1
    elif label in ('historical-schema', 'candidate-schema'):
        valid = lines == ['Database structure is ok.']
    elif label == 'upgrade':
        valid = sum(bool(re.fullmatch(r'Command line upgrade from .+ to 5\.3\.2 .+ completed successfully\.', s))
                    for s in lines) == 1 and 'No upgrade needed' not in output.decode()
    elif label in ('upgrade-repeat', 'repeat-upgrade'):
        valid = len(lines) == 1 and re.fullmatch(
            r'No upgrade needed for the installed version 5\.3\.2 .+\. Thanks for coming anyway!', lines[0])
    elif label in CRON:
        done = [v for v in lines if 'Scheduled task complete' in v]
        valid = len(done) == 1 and done[0].startswith('Scheduled task complete: ') and done[0].endswith(f'({TASK})')
    else:
        expected = {'seed': SEED.format(rows(name)), 'verify-data': VERIFY, 'verify-repeat': VERIFY,
                    'snapshot': SNAPSHOT.format(194), 'repeat-snapshot': SNAPSHOT.format(194)}
        valid = lines == [expected[label]]
    require(valid, 'missing or incorrect completion marker')
    return {'exit_code': code, 'bytes': len(output), 'sha256': sha(output)}


def fixtures(data, name, fields):
    values = parse(data)
    require(isinstance(values, list) and len(values) == rows(name), 'wrong seed count')
    tables = ['task', 'deviation', 'doc', 'member', 'empcomp']
    if rows(name) == 20:
        tables.extend(['dreport', 'dreportver', 'dreportset', 'dreportcc'])
    slots, keys = {}, set()
    for entry in values:
        table, row = entry['table'], entry['row']
        require(set(row) == fields[table] and str(row['id']) == str(entry['id']) and int(entry['id']) > 0,
                'incomplete fixture')
        keys.add((table, int(entry['id'])))
        slots[table, row['companyuuid'], str(row['revision']) if table.endswith('_doc') else ''] = row
    require(len(slots) == len(keys) == len(values), 'duplicate tenant or row')
    for tenant in ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'):
        def get(table, revision=''):
            return slots['local_kbacompany_' + table, tenant, revision]
        for table in tables:
            get(table, '1' if table == 'doc' else '')
        first, second = get('doc', '1'), get('doc', '2')
        require(first['uuid'] == second['uuid'] and first['status'] == 'superseded' and second['status'] == 'effective'
                and first['content'] == 'Original published content' and second['content'] == 'Current published content'
                and str(second['supersedesrevision']) == '1', 'wrong history')
        if 'dreport' in tables:
            report, version, copy = get('dreport'), get('dreportver'), get('dreportcc')
            require(report['uuid'] == version['reportuuid'] == copy['reportuuid'] and
                    version['uuid'] == copy['versionuuid'] and report['status'] == 'submitted' and
                    report['reportday'] == '2026-11-20', 'wrong report linkage')
    return sha(data)


def snapshot(data, fields):
    state = parse(data)
    require(state['versions'] == PLUGINS and state['tables'].keys() == fields.keys() and len(fields) == 194,
            'wrong schema or versions')
    meta = {'meta_type', 'max_length', 'scale', 'not_null', 'default_value', 'auto_increment'}
    for name, table in state['tables'].items():
        require(set(table) == {'columns', 'indexes'} and table['columns'].keys() == fields[name] and
                all(set(c) == meta and c['meta_type'] for c in table['columns'].values()), 'incomplete columns')
        require(isinstance(table['indexes'], list) and all(set(i) == {'unique', 'columns'} and
                type(i['unique']) is bool and i['columns'] and set(i['columns']) <= fields[name]
                for i in table['indexes']), 'invalid indexes')
    return sha(data)


def installed(name, engine, info, before=None):
    target = before is not None or name == 'fresh'
    expected = PLUGINS if target else dict(local_kbacompany=HISTORY[name][1], local_kbacorporate=HISTORY[name][3])
    require(info['core'] == '2026100502' and info['plugins'] == expected, 'wrong installed versions')
    if target:
        database(engine, info)
    result = {'plugins': expected, 'core': info['core']}
    if name in REPORTS:
        counts = info['counts']
        require(len(counts) == 2 and all(type(n) is int and n == int(target) for n in counts),
                'incorrect R5c task or provider registration')
        tables = set(info['tables'])
        required = ADDED if name == REPORTS[1] or target else set()
        require(tables & ADDED == required, 'incorrect R5a tables')
        if target:
            require(tables == set(before['tables']) | required, 'unexpected physical table delta')
        result.update(reminder_task=counts[0], message_provider=counts[1], r5a_tables=sorted(required),
                      table_count=len(tables), table_list_sha256=digest(sorted(tables)))
    return result


def compare(first, other):
    require(first and first == other, 'bytewise schema mismatch')
    return {'sha256': sha(first), 'bytes': len(first), 'equal': True}


def complete(records, comparisons, pairs):
    require(tuple(records) == NAMES and tuple(comparisons) == tuple(HISTORY), 'missing PR48 profile')
    require(len({e['database_id'] for e in records.values()}) == len(NAMES), 'database reused')
    anchor = records['fresh']['snapshot_sha256']
    require(re.fullmatch('[a-f0-9]{64}', anchor), 'missing snapshot')
    for name, entry in records.items():
        require(entry['status'] == 'PASS' and entry['source'] == pairs[name] and
                re.fullmatch('[a-f0-9]{64}', entry['seed_sha256']), 'wrong profile or missing fixtures')
        require(list(entry['steps']) == steps(name) and entry['rows'] == rows(name), 'incorrect PR48 sequence')
        probes = [s for s in steps(name) if s in ('install', 'upgrade', 'upgrade-repeat', 'repeat-upgrade', *CRON)]
        require(list(entry['observations']) == probes, 'missing database observation')
        for stage, observed in entry['observations'].items():
            initial = stage == 'install'
            expected = {p: source[2] for p, source in pairs[name].items()} if initial else PLUGINS
            require(observed['core'] == '2026100502' and observed['plugins'] == expected, 'wrong probe version')
            if name in REPORTS:
                tables = [] if initial and name == REPORTS[0] else sorted(ADDED)
                baseline = entry['observations']['install']['table_count']
                require(observed['table_count'] == baseline + (3 if name == REPORTS[0] and not initial else 0)
                        and observed['table_list_sha256'] == entry['observations']['install' if initial else 'upgrade'][
                            'table_list_sha256'], 'wrong table delta')
                require(observed['reminder_task'] == observed['message_provider'] == int(not initial)
                        and observed['r5a_tables'] == tables, 'missing task or table observation')
        for label, item in entry['steps'].items():
            require(type(item['bytes']) is int and item['bytes'] > 0 and re.fullmatch('[a-f0-9]{64}', item['sha256']),
                    'empty step observation')
            if label == 'repeat-schema-equality':
                require(item['equal'] is True and item['sha256'] == anchor == entry['snapshot_sha256'],
                        'missing repeat equality')
            else:
                require(type(item['exit_code']) is int and item['exit_code'] == 0, 'nonzero exit')
        if name != 'fresh':
            require(comparisons[name] == entry['steps']['repeat-schema-equality'], 'missing fresh comparison')
    require(sum(len(e['steps']) for e in records.values()) == 181 and len(comparisons) == 15, 'incomplete PR48')
