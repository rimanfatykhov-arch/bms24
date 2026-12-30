"""Moodle 5.3.2 acceptance contract. The 4.1 STANDARD and FULL gates remain separate."""
import hashlib
import json
import re
import xml.etree.ElementTree as ET

# Reference: tree 2a4a4192094932cd25bd66001a3fb6e8bf19e622, PHP 8.3.38 / PHPUnit 11.5.56.
# Each digest covers every (class::name including data set, relative source, assertion count).
# Absolute paths, separators, line numbers and durations can differ between Windows and Linux.
SUITES = {
    'kbacompany': (819, 9306, 'd38b0eaaacbf2158ddb1b61398e53df1082f5709a07c2885ff3e7297cac358ec', 19, 5),
    'kbacorporate': (164, 991, '8698ad0d5cbe873e62f5fa3f57be079785a6fe29987b816511b5bd3315ad9a46', 1, 1),
}
# Reviewed metadata and debugging logs, separately, on the same reference tree.
DIAGNOSTICS = {
    'kbacompany': ('251307f608960764e2427affb0419898ed7c4589adc531c799575e482348abed',
                   '9c95354ff1a38b19ffff8ca221c42046cbf08d09ee614e3034ffc0f0e9c82cf3'),
    'kbacorporate': ('243c17cbe11ce6b23800dc424cde62952c31bb5b964e41db791b4fb1b0179041',
                     'b029427917f99b5c4b628556703d6d44b052699fd33e5ee6a3be609dc4b2906a'),
}
PLUGINS = {'local_kbacompany': '2026112401', 'local_kbacorporate': '2026111100'}
ENGINES = {
    'mariadb': ('mariadb', 'mariadb:11.4.14@sha256:a106fece95d9c406df814614fb6c7922df0687a04b38810c794223e12758eca0'),
    'percona': ('mysqli', 'percona/percona-server:8.4.13-13@sha256:b07e51c6f1875e52db619aca6cf2da877cadbc22185186396085ef51b3c657df'),
}
# The current 25 positions in STANDARD cover 23 files. This is a membership check in the native
# 5.3 suite, not a second run of STANDARD. The 4.1 collector must still run every planned occurrence.
STANDARD = """
bms_workspace_attention_target daily_report_calendar_service daily_report_discussion daily_report_due
daily_report_feed_service daily_report_reminder daily_report_review_service daily_report_reviewer_service
daily_report_service daily_report_store_service daily_report_summary_service daily_report_team_period
daily_report_team_service finance_workspace_service implementation_project_dashboard_service
implementation_project_result_service implementation_project_weekly_service office_workspace_service
rc30_integrated_access task_membership_regression pr48_tenant_isolation membership_revocation
rc30_integrated_access task_membership_regression privacy_provider
""".split()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode())


def database(engine, info):
    version, comment = info['version'], info['comment']
    if engine == 'mariadb':
        require(re.match(r'^11\.4\.14-MariaDB(?:-|$)', version), 'wrong MariaDB release')
    else:
        require(engine == 'percona' and version == '8.4.13-13' and 'Percona Server' in comment,
                'wrong Percona Server release or vendor')
    require(info['php'] == '8.3.38' and info['interfaces'] == ['lo'], 'PHP version or network mismatch')
    require(info['core'] == '2026100502' and info['plugins'] == PLUGINS, 'unexpected installed core or plugin versions')


def configuration(data):
    root = ET.fromstring(data)
    require(root.tag == 'phpunit' and root.get('bootstrap') == 'public/lib/phpunit/bootstrap.php', 'wrong bootstrap')
    for key in ('failOnWarning', 'failOnDeprecation', 'beStrictAboutOutputDuringTests'):
        require(root.get(key) == 'true', 'missing native setting ' + key)
    for plugin in SUITES:
        suites = root.findall(f"./testsuites/testsuite[@name='local_{plugin}_testsuite']")
        folder = 'public/local/' + plugin + '/tests'
        require(len(suites) == 1 and [(e.tag, e.text, e.get('suffix')) for e in suites[0]] == [
            ('directory', folder, '_test.php'), ('exclude', folder + '/classes', None),
            ('exclude', folder + '/fixtures', None)], 'unexpected suite definition for ' + plugin)


def junit(data, plugin, core='/work/moodle'):
    root = ET.fromstring(data)
    require(root.tag == 'testsuites' and not root.attrib and len(root) == 1 and root[0].tag == 'testsuite'
            and root[0].get('name', '').replace('\\', '/') == core + '/phpunit.xml'
            and len(root[0]) == 1 and root[0][0].tag == 'testsuite'
            and root[0][0].get('name') == f'local_{plugin}_testsuite', 'wrong JUnit suite')
    cases = {}
    for element in root[0].iter():
        # Accept the pinned native schema only. Extra status, result or disabled counters cannot
        # turn an incomplete test into a success merely by preserving the aggregate counts.
        allowed = {'name', 'file', 'assertions', 'time'}
        if element.tag == 'testsuite':
            require(set(element.attrib) <= allowed | {'tests', 'errors', 'failures', 'skipped'}, 'unknown suite fields')
            children = list(element.iter('testcase'))
            require(children and len(children) == int(element.attrib['tests'])
                    and sum(int(c.attrib['assertions']) for c in children) == int(element.attrib['assertions'])
                    and all(element.get(field) == '0' for field in ('errors', 'failures', 'skipped')),
                    'empty, failed or inconsistent suite')
            continue
        require(element.tag == 'testcase' and len(element) == 0
                and set(element.attrib) <= allowed | {'class', 'classname', 'line'}, 'unexpected JUnit result')
        name = element.attrib['class'] + '::' + element.attrib['name']
        path = element.attrib['file'].replace('\\', '/')
        count = int(element.attrib['assertions'])
        require(name not in cases and count > 0, 'duplicate or empty test')
        require(path.startswith(core + '/public/local/' + plugin + '/tests/'), 'wrong test source')
        cases[name] = {'source': path[len(core) + 1:], 'assertions': count}
    return cases


def diagnostic_records(output):
    """Keep complete messages, source lines, stacks and triggering tests, ignoring directory prefixes and order."""
    meta = re.findall(r'^\d+\) (Metadata found in doc-comment for [^\n]+)$', output, re.M)
    blocks = re.findall(r'^\d+\) ([^\n]+\nUnexpected debugging\(\) call detected\..*?)(?=^\d+\) |^OK, but)',
                        output, re.M | re.S)
    if blocks:
        roots = re.findall(r'^Configuration:[ \t]+(.+[/\\])phpunit\.xml$', output, re.M)
        require(len(roots) == 1, 'missing native configuration path')
        # Only normalize separators in filenames. Namespaces and warning texts are part of the proof.
        def normalize(block):
            lines = block.replace(roots[0], '').strip().splitlines()
            lines[0], lines[-1] = lines[0].replace('\\', '/'), lines[-1].replace('\\', '/')
            return re.sub(r'(?m)(?<= of )([\\/](?:public|vendor)[\\/][^:\n]+)(?=: call to )',
                          lambda m: m[1].replace('\\', '/'), '\n'.join(lines))
        blocks = [normalize(b) for b in blocks]
    require(sum(s.count('Debugging:') for s in blocks) == output.count('Debugging:'), 'unreported debugging')
    return sorted(meta), sorted(blocks)


def validate(plugin, cases, output, exit_code):
    count, total, expected, max_metadata, max_notices = SUITES[plugin]
    require(exit_code == 0 and 'cannot be found in' not in output, 'native runner failed')
    require('Moodle 5.3.2 (Build: 20261207)' in output and 'PHPUnit 11.5.56 by ' in output, 'unexpected runner')
    require(len(cases) == count and sum(c['assertions'] for c in cases.values()) == total
            and digest(cases) == expected, 'test IDs, data sets, paths or per-test assertions changed')
    lines = output.strip().splitlines()
    metadata = notices = 0
    if lines[-1] != f'OK ({count} tests, {total} assertions)':
        summary = re.fullmatch(rf'Tests: {count}, Assertions: {total}'
                               r'(?:, PHPUnit Deprecations: (\d+))?(?:, Notices: (\d+))?\.', lines[-1])
        require(summary and lines[-2] == 'OK, but there were issues!', 'incomplete or unexpected PHPUnit summary')
        metadata, notices = [int(x or 0) for x in summary.groups()]
    require(metadata == output.count('Metadata found in doc-comment for ') <= max_metadata
            and notices == output.count('Unexpected debugging() call detected.') <= max_notices,
            'new or unreported diagnostics')
    meta, blocks = diagnostic_records(output)
    require(len(meta) == metadata and len(blocks) == notices, 'diagnostic count mismatch')
    for records, known in zip((meta, blocks), DIAGNOSTICS[plugin]):
        require(not records or digest(records) == known, 'unexpected diagnostic message, source or call stack')
    result = dict(tests=count, assertions=total, case_manifest_sha256=expected, notices=notices,
                  phpunit_deprecations=metadata, diagnostics_sha256=[digest(meta), digest(blocks)])
    if plugin == 'kbacompany':
        files = {f'{name}_test': sorted(k for k, v in cases.items() if v['source'].endswith('/' + name + '_test.php'))
                 for name in STANDARD}
        require(len(files) == 23 and all(files.values()) and sum(map(len, files.values())) == 136
                and len(files['pr48_tenant_isolation_test']) == 2, 'missing STANDARD coverage')
        result['standard_membership_only'] = files
    return result
