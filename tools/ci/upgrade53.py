#!/usr/bin/env python3
"""PR48 historical plugin installations on a fixed Moodle 5.3.2 core. Hosted CI only."""
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from hashlib import sha1

from moodle53 import CONFIG, PROBE, Job, git, identity
from moodle53_contract import ENGINES, PLUGINS, require, sha
import upgrade53_contract as contract

# As in PR48, each database and dataroot is disposable. Config, core and plugin mounts are read-only.
ROOT = '/work/site'
CORE = ROOT + '/moodle'
CLI = CORE + '/admin/cli/'
SCRATCH = ROOT + '/results/'
SETTINGS = CONFIG.replace("'base_'", "'mdl_'").replace("'/work/data'", "'" + ROOT + "/data'").replace(
    "require_once(", "$CFG->passwordpolicy = 0;\n$CFG->upgradekey = getenv('UPGRADE_KEY');\nrequire_once(")
INSPECT = PROBE.split('echo json_encode', 1)[0].replace('pht_config', 'mdl_config') + r"""
[$name, $collation] = $db->query('SELECT DATABASE(), @@collation_database')->fetch_row();
if ($name !== getenv('MYSQL_DATABASE') || $collation !== 'utf8mb4_unicode_ci') {
    throw new Exception('Wrong database');
}
$info['tables'] = array_column($db->query('SHOW TABLES')->fetch_all(), 0);
if ($argv[1] === 'installed') {
    $core = $db->query("SELECT value FROM mdl_config WHERE name='version'")->fetch_row()[0];
    if (!preg_match('/^2026100502(?:\.0+)?$/D', $core)) { throw new Exception('Wrong core build'); }
    $tasks = 0;
    foreach ($db->query('SELECT component, classname FROM mdl_task_scheduled') as $row) {
        if (ltrim($row['classname'], '\\') === 'local_kbacompany\task\send_daily_report_reminders') {
            if ($row['component'] !== 'local_kbacompany') { throw new Exception('Wrong component'); }
            ++$tasks;
        }
    }
    $messages = $db->query("SELECT id FROM mdl_message_providers
        WHERE component='local_kbacompany' AND name='dailyreport_reminder'")->num_rows;
    $info['counts'] = [$tasks, $messages];
}
echo json_encode($info, JSON_THROW_ON_ERROR);
"""


def object_id(kind, data):
    return sha1(kind + b' ' + str(len(data)).encode() + b'\0' + data).digest()


def tree_id(files):
    """Rebuild the Git subtree from actual bytes, paths and executable bits, including nested trees."""
    root = {}
    for path, (mode, data) in files.items():
        parts = path.split('/')
        require(mode in (b'100644', b'100755') and not set(parts) & {'', '.', '..', '.git'}
                and '\\' not in path, 'unsafe plugin entry')
        node = root
        for parent in parts[:-1]:
            node = node.setdefault(parent, {})
        node[parts[-1]] = (mode, object_id(b'blob', data))

    def build(node):
        contents = []
        for name, value in node.items():
            directory = isinstance(value, dict)
            mode, oid = (b'40000', build(value)) if directory else value
            contents.append((name.encode() + (b'/' if directory else b''), mode + b' ' + name.encode() + b'\0' + oid))
        return object_id(b'tree', b''.join(data for _, data in sorted(contents)))
    return build(root).hex()


def read_plugin(plugin, source):
    commit, tree, version = source
    ref = commit + ':' + plugin.replace('_', '/')
    require(git('rev-parse', commit + '^{commit}', ref).decode().splitlines() == [commit, tree], 'wrong Git object')
    listing = git('ls-tree', '-rz', ref).split(b'\0')
    require(listing.pop() == b'' and listing, 'empty or truncated Git listing')
    blobs = [(row.split(b'\t', 1)[0].split(), row.split(b'\t', 1)[1].decode()) for row in listing]
    stream = io.BytesIO(subprocess.check_output(['git', 'cat-file', '--batch'],
                                               input=b''.join(meta[2] + b'\n' for meta, _ in blobs)))
    files = {}
    for (mode, kind, oid), path in blobs:
        actual, stored, size = stream.readline().split()
        data = stream.read(int(size))
        require(stored == kind == b'blob' and actual == oid and stream.read(1) == b'\n' and path not in files
                and object_id(kind, data).hex() == oid.decode(), 'wrong committed blob')
        files[path] = mode, data
    require(not stream.read() and tree_id(files) == tree, 'incomplete or incorrect plugin tree')
    metadata = files['version.php'][1].decode()
    require(re.findall(r"""\$plugin->component\s*=\s*['"](\w+)['"]""", metadata) == [plugin] and
            re.findall(r'\$plugin->version\s*=\s*(\d+)\s*;', metadata) == [version], 'wrong plugin version')
    return files


def inputs(head):
    trees = {p: git('rev-parse', head + ':' + p.replace('_', '/')).decode().strip() for p in PLUGINS}
    driver = git('cat-file', 'blob', head + ':tools/tests/moodle_acceptance.php')
    require(sha(driver) == contract.DRIVER, 'reconcile changed PR48 contract')
    pairs = contract.profiles(head, trees)
    sources = {}
    for name, pair in pairs.items():
        # No git archive conversions, remote fallback, worktree copies or mixing two source profiles.
        sources[name] = {p: read_plugin(p, source) for p, source in pair.items()}
    return driver, pairs, sources


def schema(plugins):
    fields = {}
    for files in plugins.values():
        for table in ET.fromstring(files['db/install.xml'][1]).findall('./TABLES/TABLE'):
            name = table.attrib['NAME']
            require(name not in fields, 'duplicate schema table')
            fields[name] = {f.attrib['NAME'] for f in table.findall('./FIELDS/FIELD')}
    return fields


def materialize(directory, pair, plugins):
    for plugin, files in plugins.items():
        root = directory / plugin
        root.mkdir()
        for name, (mode, data) in files.items():
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open('xb') as handle:
                handle.write(data)
            if mode == b'100755':
                dest.chmod(0o755)
        actual = {}
        for file in root.rglob('*'):
            require(not file.is_symlink(), 'unexpected source link')
            if file.is_file():
                mode = b'100755' if file.stat().st_mode & 0o111 else b'100644'
                actual[file.relative_to(root).as_posix()] = mode, file.read_bytes()
        require(tree_id(actual) == pair[plugin][1], 'materialized tree differs from PR48 input')


def layout(core):
    require(not (core / 'config.php').exists() and
            b"__DIR__ . '/../config.php'" in (core / 'public/config.php').read_bytes() and
            all((core / 'admin/cli' / (f + '.php')).is_file() for f in
                ('install_database', 'upgrade', 'check_database_schema', 'scheduled_task')),
            'incorrect Moodle layout')


def capacity(path, gib, inodes):
    require(shutil.disk_usage(path).free >= gib * 1024**3 and os.statvfs(path).f_favail >= inodes,
            'insufficient runner storage')


def output_bytes(path):
    require(not path.is_symlink() and path.is_file() and 0 < path.stat().st_size < 8 * 1024**2,
            'missing or invalid private output')
    return path.read_bytes()


def command(label, admin):
    if label == 'install':
        return [CLI + 'install_database.php', '--agree-license', '--adminuser=admin', '--adminpass=' + admin,
                '--adminemail=ci@example.invalid', '--fullname=BMS isolated acceptance', '--shortname=BMSCI', '--lang=en']
    if label in ('historical-schema', 'candidate-schema'):
        return [CLI + 'check_database_schema.php']
    if label in ('upgrade', 'upgrade-repeat', 'repeat-upgrade'):
        return [CLI + 'upgrade.php', '--non-interactive']
    if label in contract.CRON:
        return [CLI + 'scheduled_task.php', '--execute=\\' + contract.TASK]
    modes = {'seed': 'seed', 'verify-data': 'verify', 'verify-repeat': 'verify',
             'snapshot': 'snapshot', 'repeat-snapshot': 'snapshot'}
    output = label if modes[label] == 'snapshot' else 'fixtures'
    # public/config.php bridges to the root. The unchanged snapshot reads $core/local/*/db/install.xml.
    return [ROOT + '/moodle_acceptance.php', modes[label], CORE + '/public', SCRATCH + output + '.json']


def server(engine, info):
    version = info['version']
    if engine == 'mariadb':
        require(re.fullmatch(r'11\.4\.14-MariaDB(?:-[\w.+:~-]+)?', version), 'wrong MariaDB release')
    else:
        require(engine == 'percona' and version == '8.4.13-13' and 'Percona Server' in info['comment'],
                'wrong Percona release')
    require(info['php'] == '8.3.38' and info['interfaces'] == ['lo'], 'wrong PHP or network')
    return version


class UpgradeJob(Job):
    def exec_site(self, step, *args):
        label = self.name + '-' + step
        cmd = ['docker', 'run', '--pull=never', '--rm', '--read-only', '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777',
               '--network', 'container:' + self.db, '--cap-drop=ALL', '--security-opt=no-new-privileges',
               '--user', f'{os.getuid()}:{os.getgid()}', '-w', CORE, '-v', f'{self.core}:{CORE}:ro',
               '-v', f'{self.work}/moodle_acceptance.php:{ROOT}/moodle_acceptance.php:ro',
               '-v', f'{self.site}/data:{ROOT}/data', '-v', f'{self.site}/results:{ROOT}/results',
               '-e', 'RUNNER_TEMP=/work', '-e', 'TEST_ROOT=' + ROOT, '-e', 'DBHOST=127.0.0.1']
        for plugin in PLUGINS:
            cmd.extend(['-v', f'{self.active}/{plugin}:{CORE}/public/{plugin.replace("_", "/")}:ro'])
        for key in ('MYSQL_USER', 'MYSQL_DATABASE', 'MYSQL_PASSWORD', 'DBTYPE', 'UPGRADE_KEY'):
            cmd.extend(['-e', key])
        self.run(label, cmd + [self.image, 'php', *args], check=False)
        return self.report['exit_codes'][label], (self.evidence / (label + '.log')).read_bytes()

    def inspect(self, stage):
        code, output = self.exec_site('probe-' + stage, '-r', INSPECT, 'ready' if stage == 'ready' else 'installed')
        require(type(code) is int and code == 0, 'database probe failed')
        info = contract.parse(output)
        version = server(self.report['engine'], info)
        require(self.report.setdefault('server', version) == version, 'server changed')
        if stage == 'ready':
            require(info['tables'] == [], 'expected an empty private database')
        return info

    def execute(self, entry, initial_fields, target_fields):
        entry['pending'] = 'ready'
        self.inspect('ready')
        admin = secrets.token_hex(20)
        results = self.site / 'results'
        fixtures = results / 'fixtures.json'
        before = None
        first = None
        for label in contract.steps(self.name):
            entry['pending'] = label
            if label == 'repeat-schema-equality':
                entry['steps'][label] = contract.compare(first, repeat)
                continue
            if label == 'upgrade':
                # New PHP process with both candidate mounts, same isolated DB and dataroot.
                self.active = self.work / 'fresh'
            if label in ('verify-data', 'verify-repeat'):
                require(sha(output_bytes(fixtures)) == entry['seed_sha256'], 'fixture drift before verify')
            if label in ('seed', 'snapshot', 'repeat-snapshot'):
                path = fixtures if label == 'seed' else results / (label + '.json')
                require(not path.exists() and not path.is_symlink(), 'reused fixture or snapshot')
            code, output = self.exec_site(label, *command(label, admin))
            entry['last_exit'] = code
            entry['steps'][label] = contract.evidence(self.name, label, code, output)
            if label in ('install', 'upgrade', 'upgrade-repeat', 'repeat-upgrade', *contract.CRON):
                info = self.inspect(label)
                entry['observations'][label] = contract.installed(self.name, self.report['engine'], info, before)
                if label == 'install':
                    before = info
            elif label == 'seed':
                entry['seed_sha256'] = contract.fixtures(output_bytes(fixtures), self.name, initial_fields)
                entry['rows'] = contract.rows(self.name)
            elif label in ('verify-data', 'verify-repeat'):
                require(sha(output_bytes(fixtures)) == entry['seed_sha256'], 'fixture drift during verify')
            elif label in ('snapshot', 'repeat-snapshot'):
                raw = output_bytes(path)
                value = contract.snapshot(raw, target_fields)
                if label == 'snapshot':
                    first = raw
                    entry['snapshot_sha256'] = value
                else:
                    repeat = raw
        del entry['pending'], entry['last_exit']
        return first

    def scenario(self, name, pair, plugins, target_fields, entry):
        self.name = name
        capacity(self.work, 2, 50000)
        with tempfile.TemporaryDirectory(dir=self.work) as private:
            self.site = Path(private)
            for path in ('data', 'results'):
                (self.site / path).mkdir(mode=0o700)
            self.active = self.work / 'fresh'
            if name != 'fresh':
                self.active = self.site
                materialize(self.site, pair, plugins)
            self.env.update(MYSQL_DATABASE='bmsci_' + secrets.token_hex(5) + '_' + name,
                            MYSQL_PASSWORD=secrets.token_hex(24), MYSQL_ROOT_PASSWORD=secrets.token_hex(24),
                            UPGRADE_KEY=secrets.token_hex(16))
            launch = ['docker', 'run', '--pull=never', '-d', '--network', 'none']
            for key in ('MYSQL_USER', 'MYSQL_DATABASE', 'MYSQL_PASSWORD', 'MYSQL_ROOT_PASSWORD'):
                launch.extend(['-e', key])
            self.db = self.run(name + '-create', launch + [self.report['image'], '--character-set-server=utf8mb4',
                                                           '--collation-server=utf8mb4_unicode_ci']).decode().strip()
            require(re.fullmatch('[a-f0-9]{64}', self.db), 'no isolated database')
            try:
                entry['database_id'] = sha(self.db.encode())
                snapshot = self.execute(entry, schema(plugins), target_fields)
            except (ValueError, KeyError, OSError, TypeError):
                # As in PR48, a failed scenario stays failed even if a later site completes.
                return None
            finally:
                self.run(name + '-cleanup', ['docker', 'rm', '-fv', self.db])
                self.db = None
            entry['status'] = 'PASS'
            return snapshot

    def upgrades(self, receipt):
        capacity(self.work, 5, 150000)
        driver, pairs, sources = inputs(receipt['head'])
        (self.work / 'moodle_acceptance.php').write_bytes(driver)
        fresh = self.work / 'fresh'
        fresh.mkdir()
        materialize(fresh, pairs['fresh'], sources['fresh'])
        fields = schema(sources['fresh'])
        require(len(fields) == 194 and sum(map(len, fields.values())) == 2626, 'unexpected candidate schema')
        # Prepare images and pinned Composer inputs first. No remote pulls or routable network in site execution.
        self.run('db-image', ['docker', 'pull', self.report['image']])
        self.dependencies(Path(__file__).with_name('moodle53.Dockerfile').read_bytes())
        receipt['verified_inputs'] = self.report['verified_inputs']
        layout(self.core)
        (self.core / 'config.php').write_text(SETTINGS)
        for plugin in PLUGINS:
            (self.core / 'public' / plugin.replace('_', '/')).mkdir()
        snapshots = {}
        for name, pair in pairs.items():
            entry = receipt['scenarios'][name] = dict(source=pair, status='FAIL', steps={}, observations={})
            snapshots[name] = self.scenario(name, pair, sources[name], fields, entry)
        receipt['server'] = self.report['server']
        for name in contract.HISTORY:
            receipt['schema_comparison'][name] = contract.compare(snapshots['fresh'], snapshots[name])
        contract.complete(receipt['scenarios'], receipt['schema_comparison'], pairs)


def main():
    env = os.environ
    engine, head, tree = env['DB_ENGINE'], env['PR_HEAD'], env['PR_TREE']
    require(engine in ENGINES and env['GITHUB_ACTIONS'] == 'true' and re.fullmatch('[a-f0-9]{40}', env['PR_BASE'])
            and env['GIT_NO_LAZY_FETCH'] == env['GIT_NO_REPLACE_OBJECTS'] == '1' and env['GIT_ALLOW_PROTOCOL'] == '',
            'wrong CI context')
    identity(head, tree)
    temp = Path(env['RUNNER_TEMP']).resolve()
    output = temp / 'upgrade53-evidence'
    output.mkdir()
    receipt = dict(profile='PR48 diagnostic0901 upgrades', status='FAIL', engine=engine, dbtype=ENGINES[engine][0],
                   image=ENGINES[engine][1], head=head, tree=tree, base=env['PR_BASE'], run=int(env['GITHUB_RUN_ID']),
                   attempt=int(env['GITHUB_RUN_ATTEMPT']), moodle='5.3.2', php='8.3.38', driver_sha256=contract.DRIVER,
                   scenarios={}, schema_comparison={})
    try:
        # Logs, fixtures, raw schema, credentials and database observations never go to the artifact directory.
        with tempfile.TemporaryDirectory(dir=temp) as private:
            work = Path(private) / 'work'
            work.mkdir()
            internal = dict(engine=engine, image=ENGINES[engine][1], exit_codes={})
            UpgradeJob(work, Path(private), internal).upgrades(receipt)
        identity(head, tree)
        receipt['status'] = 'PASS'
    finally:
        (output / 'receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
        print(engine, 'PR48 upgrades 5.3.2', receipt['status'], flush=True)


if __name__ == '__main__':
    main()
