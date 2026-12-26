"""Offline ZIP53 controls. Optional local input is a real PR90 directory or its downloaded outer ZIP."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import moodle53 as m
from moodle53_contract import ENGINES, PLUGINS, digest, require, sha
import test_upgrade53 as fixture
import upgrade53 as u
import upgrade53_contract as pr48
import zip53 as z
import zip53_contract as c

SOURCE = c.source_id('a'*40, 'b'*40, 'c'*40, '71', '2', 'release-install-71-a2')
PACKAGE = dict(source=SOURCE, installed_files=2711, installed_digest='d'*64)
FIELDS = {f't{i}': {f'f{j}' for j in range(14 if i < 104 else 13)} for i in range(194)}
TABLES = ['mdl_config', 'mdl_config_plugins', 'mdl_task_scheduled', 'mdl_message_providers']
TABLES += ['mdl_' + name for name in FIELDS]
STATE = dict(versions=PLUGINS, tables={name: dict(columns={n: fixture.META for n in fields}, indexes=[])
                                      for name, fields in FIELDS.items()})
SNAPSHOT = c.encoded(STATE)
CLEAN = dict(database=True, containers=True, php_image=True, private_tree=True)


def original(path):
    """The actual package is read only. The test never builds an archive, even for a negative control."""
    names = (c.ZIP, 'manifest.json', 'SHA256SUMS')
    if path.is_dir():
        raw, manifest, sums = ((path / n).read_bytes() for n in names)
    else:
        with zipfile.ZipFile(path) as outer:
            raw, manifest, sums = (outer.read(n) for n in names)
    source = pr48.parse(manifest)['source']
    head = source['pr_head']
    require(len(head) == 40 and all(v in '0123456789abcdef' for v in head), 'fixture revision')
    plugins = {p: u.read_plugin(p, (head, m.git('rev-parse', head + ':' + p.replace('_', '/')).decode().strip(), v))
               for p, v in PLUGINS.items()}
    origins = m.git('cat-file', 'blob', head + ':tools/acceptance/pr90/origins.json')
    package, selected = c.verify(raw, manifest, sums, source, plugins, origins)
    require(package['installed_files'] == len(c.inventory(selected)) and
            package['installed_digest'] == digest(c.inventory(selected)) and
            selected[c.CORPORATE] == plugins[c.CORPORATE] and
            package['git_files'] == package['installed_files'] + package['excluded_files'], 'wrong layout')
    cases = 0

    def reject(data=raw, meta=manifest, checksums=sums, files=plugins, identity=source, source_origins=origins):
        nonlocal cases
        try:
            c.verify(data, meta, checksums, identity, files, source_origins)
        except (ValueError, KeyError, zipfile.BadZipFile):
            cases += 1
            return
        raise RuntimeError('accepted altered PR90 fixture')

    def replace(data, doc):
        doc['artifact']['zip_sha256'] = sha(data)
        meta = c.encoded(doc)
        checksums = f'{sha(data)}  {c.ZIP}\n{sha(meta)}  manifest.json\n'.encode()
        reject(data, meta, checksums)

    for name in source:
        reject(identity={**source, name: '91' if name.startswith('run_') else '0'*40})
    for name in ('artifact', 'entries', 'source', 'components', 'runtime_target', 'origins', 'scope'):
        doc = pr48.parse(manifest)
        if name == 'entries':
            doc[name][0]['sha256'] = 'f'*64
        elif name == 'artifact':
            doc[name]['files'] = True
        else:
            doc[name] = {}
        replace(raw, doc)
    for mode in ('missing', 'duplicate', 'reorder'):
        doc = pr48.parse(manifest)
        rows = doc['entries']
        if mode == 'missing':
            rows.pop()
        elif mode == 'duplicate':
            rows.append(rows[0])
        else:
            rows.reverse()
        replace(raw, doc)
    reject(meta=b'{"entries":[],' + manifest[1:])
    reject(checksums=sums + sums)
    reject(source_origins=b'{}')
    reject(data=raw[:-1])
    for pos in (10, 14, 18, 22, len(raw)-12, len(raw)-10, len(raw)-6):
        altered = raw[:pos] + bytes([raw[pos] ^ 1]) + raw[pos+1:]
        replace(altered, pr48.parse(manifest))
    for leaf in ('extra.php', '../wrong.php', 'VERSION.PHP', '.env.test'):
        wrong = {**plugins[c.COMPANY], leaf: (b'100644', b'')}
        reject(files={**plugins, c.COMPANY: wrong})
    wrong = plugins[c.COMPANY].copy()
    del wrong[next(iter(selected[c.COMPANY]))]
    reject(files={**plugins, c.COMPANY: wrong})
    for plugin in PLUGINS:
        files = plugins[plugin].copy()
        files['version.php'] = (b'100644', files['version.php'][1] + b'\n')
        reject(files={**plugins, plugin: files})
    require(cases == 34, 'unexpected fixture coverage')
    print('PR90 fixture verified, rejected mutations:', cases)


def probe(engine, after):
    values = dict(version='8.4.13-13' if engine == 'percona' else '11.4.14-MariaDB',
                  comment='Percona Server' if engine == 'percona' else 'MariaDB', tables=TABLES if after else [],
                  interfaces=['lo'], php='8.3.38')
    if after:
        values.update(core='2026100502', plugins=PLUGINS, files=PACKAGE['installed_files'],
                      digest=PACKAGE['installed_digest'], counts=[1, 1])
    return values


def cli_output(label, newline=b'\n'):
    key = 'candidate-schema' if label == 'repeat-schema' else label
    prefix = newline if label == 'repeat-upgrade' else b''
    return prefix + fixture.marker('fresh', key) + newline


def simulate(engine, substitute=None):
    """Drive the production sequence. Only filesystem fixtures, PHP process boundaries and XML are substituted."""
    row = c.fixed(PACKAGE, engine)
    row.update(cleanup=CLEAN.copy(), database_id=sha(engine.encode()),
               vendor=dict(sources=8651, generated=21, sha256='e'*64))
    with tempfile.TemporaryDirectory() as private:
        work = Path(private)
        (work / 'results').mkdir()
        job = z.ZipJob(work, None, dict(engine=engine, exit_codes={}))
        events = []

        def cli(label, *args):
            events.append(label)
            if label.startswith('probe-'):
                result = c.encoded(probe(engine, label != 'probe-ready'))
            else:
                key = 'candidate-schema' if label == 'repeat-schema' else label
                result = cli_output(label)
                expected = ['-r', z.INSTALL] if label == 'install' else u.command(key, None)
                require(list(args) == expected, 'wrong CLI argument list')
                if label.endswith('snapshot'):
                    payload = SNAPSHOT
                    if substitute and substitute[0] == label + '-file':
                        payload = substitute[1]
                    if payload:
                        (work / 'results' / (label + '.json')).write_bytes(payload)
            if substitute and substitute[0] == label:
                return substitute[1], result if substitute[2] is None else substitute[2]
            return 0, result

        with patch.object(job, 'cli', cli), patch.object(u, 'schema', return_value=FIELDS), patch.object(z, 'audit'):
            job.exercise(row, {})
        require(events == ['probe-ready', 'install', 'probe-install', 'candidate-schema', 'snapshot',
                           'repeat-upgrade', 'probe-repeat-upgrade', 'repeat-schema', 'repeat-snapshot'],
                'wrong operation order')
    row['status'] = 'PASS'
    c.validate(row, PACKAGE, engine)
    return row


class Controls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = {e: simulate(e) for e in ENGINES}

    def test_source(self):
        args = [SOURCE[k] for k in ('pr_head', 'tree', 'base', 'run_id', 'run_attempt')] + ['release-install-71-a2']
        self.assertEqual(c.source_id(*args), SOURCE)
        for i, bad in enumerate(('A'*40, 'b'*39, 'a'*40, '071', '1', 'release-install-71-a1')):
            invalid = args.copy()
            invalid[i] = bad
            with self.assertRaises(ValueError):
                c.source_id(*invalid)

    def test_every_exit_and_completion(self):
        for label in (*c.ORDER, 'probe-ready', 'probe-install', 'probe-repeat-upgrade'):
            for code, output in ((1, None), (False, None), (0, b''), (0, b'OK')):
                with self.subTest(label=label, code=code, output=output), self.assertRaises(ValueError):
                    simulate('mariadb', (label, code, output))
        done = b'Installation completed successfully.\n'
        for conflict in (done + b'ERROR: synthetic failure\n', b'ERROR: synthetic failure\n' + done, done + done):
            with self.assertRaises(ValueError):
                simulate('mariadb', ('install', 0, conflict))

    def test_exact_cli_outputs(self):
        sizes = {'install': (37, 38), 'candidate-schema': (26, 27), 'repeat-schema': (26, 27),
                 'repeat-upgrade': (109, 111), 'snapshot': (40, 41), 'repeat-snapshot': (40, 41)}
        for label in c.ORDER:
            for i, newline in enumerate((b'\n', b'\r\n')):
                raw = cli_output(label, newline)
                record = c.evidence(label, 0, raw)
                self.assertEqual((record['bytes'], record['sha256']), (sizes[label][i], sha(raw)))
                self.assertEqual(record['step'], label)
                for bad in (raw[:-len(newline)], raw + newline, raw + b' ', raw + b'notice', raw + raw):
                    with self.assertRaises(ValueError):
                        c.evidence(label, 0, bad)
        done = cli_output('install')
        for prefix in (b'FAIL\n', b'FAIL: synthetic\n', b'status=FAIL\n', b'failed\n', b'FAILURE\n',
                       b'ERROR\n', b'warning\n', b'trailing ', done.strip() + b' extra\n'):
            with self.assertRaises(ValueError):
                simulate('mariadb', ('install', 0, prefix + done))
        diagnostic = b'++ XMLDB synthetic ++\n* line 1 of synthetic: call to debugging()\n'
        accepted = simulate('mariadb', ('install', 0, 219 * diagnostic + done))['checks']['install']
        self.assertEqual((accepted['xmldb_diagnostics'], accepted['debugging_calls']), (219, 219))
        noop = cli_output('repeat-upgrade')
        for bad in (noop[1:], noop.replace(b'20261207', b'20000101'), noop.replace(b'2026100502', b'2026100501'),
                    noop.replace(b' (2026100502)', b''), noop.replace(b'5.3.2', b'5.3.1'), noop[:-1]+b'\r\n'):
            with self.assertRaises(ValueError):
                simulate('percona', ('repeat-upgrade', 0, bad))

    def test_check_substitutions(self):
        for label in c.ORDER:
            for key, value in (('bytes', 1), ('sha256', 'f'*64), ('ending', 'CRLF'), ('step', 'other')):
                changed = deepcopy(self.rows)
                changed['mariadb']['checks'][label][key] = value
                with self.assertRaises(ValueError):
                    c.complete(changed, PACKAGE)
            for donor in c.ORDER:
                if label != donor:
                    changed = deepcopy(self.rows)
                    checks = changed['percona']['checks']
                    checks[label] = checks[donor].copy()
                    with self.assertRaises(ValueError):
                        c.complete(changed, PACKAGE)
        for field in ('xmldb_diagnostics', 'debugging_calls'):
            for value in (1, -1, True):
                changed = deepcopy(self.rows)
                changed['percona']['checks']['install'][field] = value
                with self.assertRaises(ValueError):
                    c.complete(changed, PACKAGE)

    def test_database(self):
        for engine in ENGINES:
            for label in ('probe-install', 'probe-repeat-upgrade'):
                for key, value in (('version', '11.4.13-MariaDB'), ('plugins', {}), ('core', '2022041900'),
                                   ('interfaces', ['lo', 'eth0']), ('php', '8.1.0'), ('tables', TABLES[:-1]),
                                   ('counts', [True, False]), ('counts', [0, 0]), ('counts', [True, True]),
                                   ('tables', TABLES + TABLES[:1]), ('files', 2769), ('digest', '0'*64)):
                    changed = dict(probe(engine, True), **{key: value})
                    with self.assertRaises(ValueError):
                        simulate(engine, (label, 0, c.encoded(changed)))
                changed = probe(engine, True)
                del changed['counts']
                with self.assertRaises(ValueError):
                    simulate(engine, (label, 0, c.encoded(changed)))
            with self.assertRaises(ValueError):
                simulate(engine, ('probe-ready', 0, c.encoded(probe(engine, True))))

    def test_schema(self):
        missing = dict(STATE, tables={})
        for label in ('snapshot-file', 'repeat-snapshot-file'):
            for data in (b'', c.encoded(missing), SNAPSHOT+b'\n'):
                with self.assertRaises(ValueError):
                    simulate('percona', (label, data))

    def test_files(self):
        files = {p: {'version.php': (b'100644', p.encode())} for p in PLUGINS}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'public/local').mkdir(parents=True)
            z.materialize(root, files)
            for p in PLUGINS:
                item = root / 'public' / p.replace('_', '/') / 'version.php'
                item.write_bytes(b'changed')
                with self.assertRaises(ValueError):
                    z.audit(root, files)
                item.write_bytes(p.encode())

    def test_two_receipts(self):
        c.complete(self.rows, PACKAGE)
        for k in ENGINES:
            altered = self.rows.copy()
            altered.pop(k)
            with self.assertRaises(ValueError):
                c.complete(altered, PACKAGE)
        for key in ('status', 'server', 'scope', 'engine', 'database_id', 'release_authorized', 'image', 'package',
                    'snapshot', 'observations', 'checks', 'cleanup', 'vendor', 'target'):
            with self.assertRaises(ValueError):
                changed = dict(self.rows['mariadb'])
                changed[key] = self.rows['percona']['database_id'] if key == 'database_id' else None
                c.complete(dict(self.rows, mariadb=changed), PACKAGE)
        for path, bad in [(('status',), 'HOLD'), (('snapshot', 'equal'), 1), (('checks','install','exit_code'), False),
                          (('checks', 'snapshot', 'bytes'), 0), (('observations', 'ready', 'tables'), False),
                          (('observations', 'install', 'files'), 2769), (('extra',), True),
                          (('package', 'source', 'run_attempt'), '1')] + [(('cleanup', n), False) for n in CLEAN]:
            changed = deepcopy(self.rows)
            node = changed['percona']
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = bad
            with self.assertRaises(ValueError):
                c.complete(changed, PACKAGE)

    def test_artifact_names(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            evidence = root / 'zip53-receipts'
            for e in ENGINES:
                path = evidence / f'zip53-{e}-71-a2'
                path.mkdir(parents=True)
                (path / 'receipt.json').write_bytes(c.encoded(self.rows[e]))
            z.finish(root, SOURCE, digest(PACKAGE))
            for binding in ('', '0'*64):
                with self.assertRaises(ValueError):
                    z.finish(root, SOURCE, binding)
            for identity in (dict(SOURCE, run_attempt='1'), dict(SOURCE, base='7'*40)):
                with self.assertRaises(ValueError):
                    z.finish(root, identity, digest(PACKAGE))
            item = path / 'receipt.json'
            for raw in (c.encoded(self.rows['mariadb']), b'{"status": "PASS"}', b'{"status":1,"status":1}'):
                item.write_bytes(raw)
                with self.assertRaises(ValueError):
                    z.finish(root, SOURCE, digest(PACKAGE))
            item.write_bytes(c.encoded(self.rows[e]))
            (evidence / 'extra').mkdir()
            with self.assertRaises(ValueError):
                z.finish(root, SOURCE, digest(PACKAGE))

    def test_cleanup(self):
        cid = 'a'*64
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'cid').write_text(cid)
            expected = {'owned': cid.encode(), 'db-remove': cid.encode(), 'absent': b'',
                        'image-remove': b'untagged', 'image-absent': b''}
            job = z.ZipJob(root, None, dict(engine='mariadb', exit_codes={'php-image': 0}))
            job.tag, job.db = 'synthetic', cid
            for bad in (None, 'owned', 'db-remove', 'absent', 'image-absent'):
                seen = []

                def command(label, args):
                    seen.append(label)
                    return b'other' if label == bad else expected[label]

                row = dict(cleanup={})
                with patch.object(job, 'run', command):
                    if bad is None:
                        job.cleanup(row)
                        self.assertEqual(seen, list(expected))
                        self.assertEqual(row['cleanup'], dict(database=True, containers=True, php_image=True))
                    else:
                        with self.assertRaises(ValueError):
                            job.cleanup(row)
                        if bad == 'owned':
                            self.assertNotIn('db-remove', seen)

    def test_isolation(self):
        job = z.ZipJob(Path('private'), None, dict(engine='percona', exit_codes={}))
        job.db = 'a'*64
        with patch.object(os, 'getuid', return_value=1000, create=True), \
                patch.object(os, 'getgid', return_value=1000, create=True):
            def command(label, args, check):
                self.assertFalse(check)
                self.assertIn('container:' + job.db, args)
                self.assertIn('--read-only', args)
                self.assertIn('--pull=never', args)
                self.assertIn(f'{job.core}:{u.CORE}:ro', args)
                self.assertNotIn(job.env['MYSQL_PASSWORD'], str(args))
                self.assertNotIn(job.env['MYSQL_ROOT_PASSWORD'], str(args))
                job.report['exit_codes'][label] = 0
                return b'synthetic'

            with patch.object(job, 'run', command):
                self.assertEqual(job.cli('install', '-r', z.INSTALL), (0, b'synthetic'))
        self.assertIn('$CFG->noemailever = true;', z.CONFIG)
        self.assertIn('$CFG->disablecron = true;', z.CONFIG)
        self.assertIn('127.0.0.1', z.CONFIG)

    def test_workflow(self):
        text = (Path(__file__).resolve().parents[2] / '.github/workflows/pr90-disposable.yml').read_text()
        self.assertEqual(text.count('tools/acceptance/pr90/package.py '), 1)
        self.assertEqual(text.count("if: startsWith(github.head_ref, 'release/')"), 1)
        added = text.split('  zip53-profile:\n', 1)[1]
        self.assertEqual(added.count('name: $' + '{{ needs.package.outputs.artifact }}'), 2)
        for marker in ('engine: [mariadb, percona]', 'fail-fast: false', 'if: always() && !cancelled()',
                       'FAST:skipped|STANDARD:skipped|FULL:success)', 'needs: [package, zip53-profile, zip53-contract]',
                       'needs: [package, zip53-profile, zip53-contract, zip53-install]', 'merge-multiple: false',
                       'zip53.py prepare', 'zip53.py install', 'zip53.py finish', 'if-no-files-found: error'):
            self.assertIn(marker, added)
        self.assertNotIn('continue-on-error', added)


if __name__ == '__main__':
    if len(sys.argv) > 1 and not sys.argv[1].startswith('-'):
        original(Path(sys.argv.pop(1)))
    elif os.environ.get('GITHUB_ACTIONS') == 'true':
        original(Path(os.environ['RUNNER_TEMP']) / 'zip53-package')
    unittest.main()
