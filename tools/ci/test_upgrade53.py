"""Synthetic PR48 contract checks. No Docker, network, database, PHP or Moodle execution."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from moodle53_contract import ENGINES, PLUGINS, digest, sha
import upgrade53 as job
import upgrade53_contract as c

HEAD = '0' * 40
PAIRS = c.profiles(HEAD, dict.fromkeys(PLUGINS, HEAD))
META = dict(meta_type='I', max_length=10, scale=None, not_null=True, default_value=None, auto_increment=True)
FIELDS = {f'table{i}': {'id'} for i in range(194)}
BASE = dict(versions=PLUGINS, tables={t: dict(columns=dict(id=META), indexes=[]) for t in FIELDS})
RAW = json.dumps(BASE).encode()
NOOP = 'No upgrade needed for the installed version 5.3.2 (Build: 20261207) (2026100502). Thanks for coming anyway!'
DONE = f'Scheduled task complete: Daily report reminder ({c.TASK})'


def sample(name):
    rows = []
    for tenant in ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'):
        def add(table, **values):
            key = len(rows) + 1
            rows.append(dict(table='local_kbacompany_' + table, id=key, row=dict(id=str(key), companyuuid=tenant, **values)))
        for table in ('task', 'deviation', 'member', 'empcomp'):
            add(table)
        add('doc', uuid=tenant, revision=1, supersedesrevision=None, status='superseded', content='Original published content')
        add('doc', uuid=tenant, revision=2, supersedesrevision=1, status='effective', content='Current published content')
        if name in ('fresh', *c.REPORTS):
            add('dreport', uuid=tenant, status='submitted', reportday='2026-11-20')
            add('dreportver', uuid=tenant, reportuuid=tenant)
            add('dreportcc', reportuuid=tenant, versionuuid=tenant)
            add('dreportset')
    return rows


SEED_FIELDS = {row['table']: set(row['row']) for row in sample('fresh')}


def marker(name, step):
    return {'install': 'Installation completed successfully.', 'seed': c.SEED.format(c.rows(name)),
            'historical-schema': 'Database structure is ok.', 'candidate-schema': 'Database structure is ok.',
            'upgrade': 'Command line upgrade from 5.3.2 to 5.3.2 (Build: 20261207) (2026100502) completed successfully.',
            'upgrade-repeat': NOOP, 'repeat-upgrade': NOOP, c.CRON[0]: DONE, c.CRON[1]: DONE,
            'verify-data': c.VERIFY, 'verify-repeat': c.VERIFY, 'snapshot': c.SNAPSHOT.format(194),
            'repeat-snapshot': c.SNAPSHOT.format(194)}[step].encode()


def probe(engine, name, stage):
    before = stage == 'install'
    tables = ['mdl_config']
    if not before or name != c.REPORTS[0]:
        tables += sorted(c.ADDED)
    return dict(php='8.3.38', interfaces=['lo'], comment='Percona Server' if engine == 'percona' else 'MariaDB',
                version='8.4.13-13' if engine == 'percona' else '11.4.14-MariaDB-ubu2404', core='2026100502',
                plugins={k: v[2] for k, v in PAIRS[name].items()} if before else PLUGINS,
                counts=[int(not before)] * 2, tables=[] if stage == 'ready' else tables)


class Simulated(job.UpgradeJob):
    """Drive the production loop and inspect every invocation. Never execute a command."""
    def run(self, label, cmd, data=None, check=True):
        self.trace.append((label, cmd))
        self.report['exit_codes'][label] = 0
        if label == self.name + '-create':
            self.bound.append((self.env['MYSQL_DATABASE'], self.site))
            return sha(label.encode()).encode()
        if label == self.name + '-cleanup':
            return b''
        step = label.removeprefix(self.name + '-')
        if step.startswith('probe-'):
            out = json.dumps(probe(self.report['engine'], self.name, step.removeprefix('probe-'))).encode()
            if self.fault == 'dirty' and step == 'probe-ready':
                out = json.dumps({**json.loads(out), 'tables': ['mdl_config']}).encode()
        else:
            out = marker(self.name, step)
            if step == 'seed':
                (self.site / 'results/fixtures.json').write_text(json.dumps(sample(self.name)))
            if step in ('snapshot', 'repeat-snapshot'):
                (self.site / 'results' / (step + '.json')).write_bytes(RAW)
            if step == 'verify-data' and self.fault == 'drift':
                (self.site / 'results/fixtures.json').write_text('[]')
        if step == self.fault:
            self.report['exit_codes'][label] = 1
        (self.evidence / (label + '.log')).write_bytes(out)


def simulate(engine, fault=None):
    records, checks, snapshots = {}, {}, {}
    with (tempfile.TemporaryDirectory() as temp,
          patch.object(subprocess, 'run', side_effect=AssertionError('unexpected process')),
          patch.object(job, 'capacity'), patch.object(job, 'materialize'), patch.object(job, 'schema', return_value=SEED_FIELDS),
          patch.object(os, 'getuid', return_value=1001, create=True), patch.object(os, 'getgid', return_value=1001, create=True)):
        instance = Simulated(Path(temp), Path(temp), dict(image=ENGINES[engine][1], engine=engine, exit_codes={}))
        instance.trace, instance.bound, instance.fault = [], [], fault
        for name in c.NAMES:
            entry = records[name] = dict(source=PAIRS[name], steps={}, observations={}, status='FAIL')
            snapshots[name] = instance.scenario(name, PAIRS[name], {}, FIELDS, entry)
            if fault:
                return records
            if name != 'fresh':
                checks[name] = c.compare(snapshots['fresh'], snapshots[name])
    c.complete(records, checks, PAIRS)
    return records, checks, instance


class Upgrade53(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records, cls.checks, cls.instance = simulate('mariadb')

    def test_exact_profiles_and_steps(self):
        self.assertEqual(digest(PAIRS), '7d73556f219d8c7b1b535d2f084d7eac4070f18ff8e84d98d7467a280d3dfb39')
        self.assertEqual(digest({n: c.steps(n) for n in c.NAMES}), '086d094e9ccb9cc3ac8089e6404bdcc854577abb02687a0f04f211b305014f12')
        self.assertEqual(sha((Path(__file__).parents[1] / 'tests/moodle_acceptance.php').read_bytes()), c.DRIVER)
        self.assertEqual(sum(len(s['steps']) for s in self.records.values()), 181)
        self.assertEqual(len(self.checks), 15)
        for n in ('from0804', 'from1879'):
            self.assertEqual(PAIRS[n]['local_kbacorporate'], PAIRS['from1645']['local_kbacorporate'])
        self.assertNotEqual(PAIRS['frompr530902'], PAIRS['frompr560902'])

    def test_engines_are_disposable_and_isolated(self):
        for engine, instance in [('mariadb', self.instance), ('percona', simulate('percona')[2])]:
            self.assertEqual(len({n for n, _ in instance.bound}), 16)
            self.assertEqual(len({p for _, p in instance.bound}), 16)
            for name, path in instance.bound:
                self.assertRegex(name, r'^bmsci_[0-9a-f]{10}_[a-z0-9]+$')
                self.assertFalse(path.exists())
            for label, cmd in instance.trace:
                name, phase = label.split('-', 1)
                if phase == 'cleanup':
                    self.assertEqual(cmd, ['docker', 'rm', '-fv', sha((name + '-create').encode())])
                    continue
                self.assertIn('--pull=never', cmd)
                self.assertNotIn('-p', cmd)
                network = cmd[cmd.index('--network') + 1]
                if phase == 'create':
                    self.assertEqual(network, 'none')
                    self.assertIn(ENGINES[engine][1], cmd)
                    continue
                self.assertEqual(network, 'container:' + sha((name + '-create').encode()))
                self.assertIn('--read-only', cmd)
                self.assertIn('DBHOST=127.0.0.1', cmd)
                self.assertNotIn('MYSQL_ROOT_PASSWORD', cmd)
                active = instance.bound[list(c.NAMES).index(name)][1]
                prefix = c.steps(name)
                stage = phase.removeprefix('probe-')
                if name == 'fresh' or (stage in prefix and prefix.index(stage) >= prefix.index('upgrade')):
                    active = instance.work / 'fresh'
                for p in PLUGINS:
                    self.assertIn(f'{active}/{p}:{job.CORE}/public/{p.replace("_", "/")}:ro', cmd)
            self.assertEqual(instance.env['DBTYPE'], ENGINES[engine][0])
        public = json.dumps(self.records)
        for secret in ('MYSQL_', 'config.php', 'companyuuid', 'aaaaaaaa-aaaa', self.instance.env['MYSQL_PASSWORD']):
            self.assertNotIn(secret, public)

    def test_every_missing_step_or_failed_exit(self):
        for name in c.NAMES:
            for step in c.steps(name):
                with self.subTest(name=name, step=step):
                    records = copy.deepcopy(self.records)
                    del records[name]['steps'][step]
                    with self.assertRaises(ValueError):
                        c.complete(records, self.checks, PAIRS)
                    if step != 'repeat-schema-equality':
                        for status, output in [(1, marker(name, step)), (0, b' '), (0, b'PASS')]:
                            with self.assertRaises(ValueError):
                                c.evidence(name, step, status, output)
        for name in c.HISTORY:
            checks = dict(self.checks)
            del checks[name]
            with self.assertRaises(ValueError):
                c.complete(self.records, checks, PAIRS)
        for step in ('seed', 'repeat-upgrade', 'probe-ready', 'dirty', 'probe-install', 'repeat-snapshot'):
            self.assertEqual(simulate('mariadb', step)['fresh']['status'], 'FAIL')

    def test_wrong_profiles_or_missing_observations(self):
        for name, record in self.records.items():
            for stage in record['observations']:
                records = copy.deepcopy(self.records)
                del records[name]['observations'][stage]
                with self.assertRaises(ValueError):
                    c.complete(records, self.checks, PAIRS)
        for k, v in [('source', self.records['frompr560902']['source']), ('status', 'FAIL'),
                     ('database_id', self.records['fresh']['database_id']), ('rows', 0)]:
            records = copy.deepcopy(self.records)
            records['frompr530902'][k] = v
            with self.assertRaises(ValueError):
                c.complete(records, self.checks, PAIRS)

    def test_forced_identity_or_registration_drift(self):
        for name in c.REPORTS:
            before = probe('mariadb', name, 'install')
            after = probe('mariadb', name, 'upgrade')
            for info, prior, count in [(before, None, 1), (after, before, 0), (after, before, 2)]:
                for key, value in [('core', '2026100501'), ('plugins', {}), ('counts', [count, info['counts'][1]]),
                                   ('counts', [info['counts'][0], count]), ('tables', list(c.ADDED)[:2])]:
                    with self.assertRaises(ValueError):
                        c.installed(name, 'mariadb', {**info, key: value}, prior)
            with self.assertRaises(ValueError):
                c.installed(name, 'mariadb', {**after, 'tables': after['tables'] + ['unexpected']}, before)
            for engine in ENGINES:
                info = probe(engine, name, 'install')
                for k, v in [('interfaces', ['lo', 'eth0']), ('version', '8.0.1'), ('php', '8.4.0')]:
                    with self.assertRaises(ValueError):
                        job.server(engine, {**info, k: v})

    def test_actual_complete_marker_and_noop(self):
        for output in (DONE + '\nScheduled task failed: error', DONE + '\n' + DONE, 'Scheduled task complete: another'):
            with self.assertRaises(ValueError):
                c.evidence(c.REPORTS[0], c.CRON[0], 0, output.encode())
        with self.assertRaises(ValueError):
            c.evidence(c.REPORTS[0], 'upgrade', 0, NOOP.encode())
        with self.assertRaises(ValueError):
            c.evidence(c.REPORTS[1], 'repeat-upgrade', 0, marker(c.REPORTS[1], 'upgrade'))

    def test_seed_and_fixture_mutation(self):
        name = c.REPORTS[1]
        cases = []
        values = sample(name)
        cases.extend([values[:-1], values + [values[0]], values[1:] + [values[-1]]])
        for table, field in [('doc', 'content'), ('dreportcc', 'reportuuid'), ('task', 'companyuuid')]:
            changed = copy.deepcopy(values)
            next(e for e in changed if e['table'].endswith('_' + table))['row'][field] = 'wrong'
            cases.append(changed)
        for data in cases:
            with self.assertRaises((ValueError, KeyError)):
                c.fixtures(json.dumps(data).encode(), name, SEED_FIELDS)
        self.assertEqual(simulate('percona', 'drift')['fresh']['status'], 'FAIL')

    def test_schema_or_repeat_drift(self):
        for changed in [b'', RAW + b' ', RAW.replace(b'"I"', b'"X"', 1)]:
            with self.assertRaises(ValueError):
                c.compare(RAW, changed)
        for x in [RAW.replace(b'"id"', b'"other"', 1), RAW.replace(b'2026112401', b'2026112400'),
                  RAW.replace(b'"table9"', b'"table8"'), b'{"tables":{},"versions":{}}']:
            with self.assertRaises(ValueError):
                c.snapshot(x, FIELDS)

    def test_missing_git_object_and_wrong_tree(self):
        version = b"$plugin->component = 'local_kbacompany';\n$plugin->version = 2026112401;"
        files = {'version.php': (b'100644', version), 'db/install.xml': (b'100644', b'xml')}
        tree = job.tree_id(files)
        args = ('local_kbacompany', (HEAD, tree, '2026112401'))
        with patch.object(job, 'git', side_effect=subprocess.CalledProcessError(128, 'git')):
            with self.assertRaises(subprocess.CalledProcessError):
                job.read_plugin(*args)

        def read(entries, root=tree, wrong=False):
            listing, stream = b'', b''
            for name, (mode, content) in entries.items():
                oid = job.object_id(b'blob', content).hex().encode()
                listing += mode + b' blob ' + oid + b'\t' + name.encode() + b'\0'
                stream += oid + b' blob %d\n' % len(content) + content + b'\n'
            with patch.object(job, 'git', side_effect=[f'{HEAD}\n{root}\n'.encode(), listing]), \
                 patch.object(subprocess, 'check_output', return_value=stream[:-2] if wrong else stream):
                return job.read_plugin(*args)
        self.assertEqual(read(files), files)
        with self.assertRaises(ValueError):
            read(files, root=HEAD)
        with self.assertRaises(ValueError):
            read({'version.php': files['version.php']})
        with self.assertRaises(ValueError):
            read(files, wrong=True)
        for path in ('../outside', '.git/config', '/absolute'):
            with self.assertRaises(ValueError):
                job.tree_id({path: (b'100644', b'bad')})

    def test_layout_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = Path(tmp)
            (core / 'public').mkdir()
            (core / 'public/config.php').write_text("__DIR__ . '/../config.php'")
            (core / 'admin/cli').mkdir(parents=True)
            for action in ('install_database', 'upgrade', 'check_database_schema', 'scheduled_task'):
                (core / 'admin/cli' / (action + '.php')).touch()
            job.layout(core)
            (core / 'public/config.php').write_text('wrong bridge')
            with self.assertRaises(ValueError):
                job.layout(core)
            (core / 'public/config.php').write_text("__DIR__ . '/../config.php'")
            (core / 'admin/cli/upgrade.php').rename(core / 'public/upgrade.php')
            with self.assertRaises(ValueError):
                job.layout(core)
        for s in c.steps(c.REPORTS[0])[:-1]:
            cmd = job.command(s, 'synthetic')
            if s in ('seed', 'verify-data', 'verify-repeat', 'snapshot', 'repeat-snapshot'):
                self.assertEqual(cmd[2], job.CORE + '/public')
                self.assertTrue(cmd[3].startswith(job.SCRATCH))
            else:
                self.assertTrue(cmd[0].startswith(job.CORE + '/admin/cli/'))
        self.assertIn('$CFG->noemailever = true;', job.SETTINGS)

    def test_disk_reserve(self):
        with patch.object(job.shutil, 'disk_usage') as usage, patch.object(os, 'statvfs', create=True) as fs:
            usage.return_value.free, fs.return_value.f_favail = 5 * 1024**3, 150000
            job.capacity('.', 5, 150000)
            with self.assertRaises(ValueError):
                job.capacity('.', 6, 150000)
            with self.assertRaises(ValueError):
                job.capacity('.', 5, 150001)


if __name__ == '__main__':
    unittest.main()
