#!/usr/bin/env python3
"""PR90 artifact -> a separate clean Moodle 5.3.2 installation. No rebuild or restore claim."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

import moodle53 as m
from moodle53_contract import ENGINES, PLUGINS, digest, require, sha
import upgrade53 as u
import upgrade53_contract as pr48
import zip53_contract as c

CONFIG = m.CONFIG.replace("'base_'", "'mdl_'").replace("'/work/data'", "'" + u.ROOT + "/data'").replace(
    'require_once(', "$CFG->disablecron = true;\nrequire_once(")
# Pass only static, non-sensitive CLI arguments through Docker. Generate and consume the disposable
# administrator value inside PHP; the normal install_database.php still checks its own prerequisites.
INSTALL = r"""
$_SERVER['argv'] = ['admin/cli/install_database.php', '--agree-license', '--lang=en',
    '--adminemail=ci@example.invalid', '--fullname=Isolated acceptance', '--shortname=BMSCI',
    '--adminpass=' . bin2hex(random_bytes(26)) . 'aA7!'];
$_SERVER['argc'] = count($_SERVER['argv']);
require 'admin/cli/install_database.php';
"""
# Observe the mounted paths from the PHP process itself, immediately after each CLI operation.
INSPECT = u.INSPECT.replace('echo json_encode', r"""
if ($argv[1] === 'installed') {
    $files = [];
    foreach (['local/kbacompany', 'local/kbacorporate'] as $name) {
        $base = getcwd() . '/public/';
        if (is_link($base . $name)) { throw new Exception('Plugin link'); }
        $items = new RecursiveDirectoryIterator($base . $name, FilesystemIterator::SKIP_DOTS);
        foreach (new RecursiveIteratorIterator($items, RecursiveIteratorIterator::SELF_FIRST) as $item) {
            if ($item->isLink()) { throw new Exception('Unexpected link'); }
            if ($item->isDir()) { continue; }
            if (!$item->isFile()) { throw new Exception('Unexpected plugin file'); }
            $path = $item->getPathname();
            $files[substr($path, strlen($base))] = hash_file('sha256', $path);
        }
    }
    ksort($files, SORT_STRING);
    $info['files'] = count($files);
    $info['digest'] = hash('sha256', json_encode($files, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES |
        JSON_UNESCAPED_UNICODE));
}
echo json_encode""")


def context(env, prepare=False):
    require(env['GITHUB_ACTIONS'] == 'true' and env['GITHUB_EVENT_NAME'] == 'pull_request'
            and env['GITHUB_BASE_REF'] == 'main' and env['RUNNER_OS'] == 'Linux' and env['PROFILE'] == 'FULL'
            and env['GIT_NO_LAZY_FETCH'] == env['GIT_NO_REPLACE_OBJECTS'] == '1' and env['GIT_ALLOW_PROTOCOL'] == '',
            'wrong CI context')
    tree = m.git('rev-parse', 'HEAD^{tree}').decode().strip() if prepare else env['PR_TREE']
    source = c.source_id(env['PR_HEAD'], tree, env['PR_BASE'], env['GITHUB_RUN_ID'], env['GITHUB_RUN_ATTEMPT'],
                         env['PACKAGE_NAME'])
    m.identity(source['pr_head'], tree)
    m.git('merge-base', '--is-ancestor', c.FLOOR, source['base'])
    temp = Path(env['RUNNER_TEMP'])
    require(temp.is_dir() and temp.resolve() == temp, 'untrusted runner temp')
    return temp, source


def children(folder, names):
    require(folder.resolve() == folder and folder.is_dir() and set(p.name for p in folder.iterdir()) == set(names),
            'wrong artifact layout')


def read(path, limit):
    require(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1
            and 0 < path.stat().st_size <= limit, 'invalid artifact member')
    return path.read_bytes()


def inputs(folder, source):
    head = source['pr_head']
    children(folder, [c.ZIP, 'manifest.json', 'SHA256SUMS'])
    plugins = {}
    for plugin, version in PLUGINS.items():
        tree = m.git('rev-parse', head + ':' + plugin.replace('_', '/')).decode().strip()
        plugins[plugin] = u.read_plugin(plugin, (head, tree, version))
    origins = m.git('cat-file', 'blob', head + ':tools/acceptance/pr90/origins.json')
    driver = m.git('cat-file', 'blob', head + ':tools/tests/moodle_acceptance.php')
    require(sha(driver) == pr48.DRIVER, 'wrong schema driver')
    package, selected = c.verify(read(folder / c.ZIP, c.MAX_TOTAL + 16 * 1024**2),
                                 read(folder / 'manifest.json', 16 * 1024**2), read(folder / 'SHA256SUMS', 512),
                                 source, plugins, origins)
    return package, selected, driver


def materialize(core, plugins):
    for plugin, files in plugins.items():
        root = core / 'public' / plugin.replace('_', '/')
        require(root.parent.resolve() == root.parent, 'unsafe plugin root')
        root.mkdir()
        for name, (mode, data) in files.items():
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open('xb') as f:
                f.write(data)
            if mode == b'100755':
                dest.chmod(0o755)
    audit(core, plugins)


def audit(core, plugins):
    for plugin, files in plugins.items():
        root = core / 'public' / plugin.replace('_', '/')
        require(root.resolve() == root and root.is_dir(), 'wrong mounted plugin directory')
        actual = {}
        for file in root.rglob('*'):
            require(not file.is_symlink() and (file.is_file() or file.is_dir()), 'unexpected file type')
            if file.is_file():
                require(file.stat().st_nlink == 1, 'linked plugin file')
                mode = b'100755' if file.stat().st_mode & 0o111 else b'100644'
                actual[file.relative_to(root).as_posix()] = mode, file.read_bytes()
        require(actual == files, 'installed plugin tree changed')


class ZipJob(m.Job):
    """Reuse the pinned PHP build and offline Composer process. Retain no raw command logs."""
    def run(self, label, cmd, data=None, check=True):
        if cmd[:2] == ['docker', 'run']:
            cmd = cmd[:2] + ['--log-driver=none', '--label', self.tag] + cmd[2:]
        require(label not in self.report['exit_codes'], 'step repeated')
        print(label, flush=True)
        proc = subprocess.run(cmd, input=data, capture_output=True, env={**os.environ, **self.env})
        self.report['exit_codes'][label] = proc.returncode
        require(not check or proc.returncode == 0, 'nonzero runner exit')
        return self.clean(proc.stdout if check else proc.stdout + proc.stderr)

    def cli(self, label, *args):
        # The actual ZIP files live inside the single read-only core. Only data and results are writable.
        cmd = ['docker', 'run', '--pull=never', '--rm', '--read-only', '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777',
               '--network', 'container:' + self.db, '--cap-drop=ALL', '--security-opt=no-new-privileges',
               '--user', f'{os.getuid()}:{os.getgid()}', '-w', u.CORE, '-v', f'{self.core}:{u.CORE}:ro',
               '-v', f'{self.work}/moodle_acceptance.php:{u.ROOT}/moodle_acceptance.php:ro',
               '-v', f'{self.work}/data:{u.ROOT}/data', '-v', f'{self.work}/results:{u.ROOT}/results',
               '-e', 'RUNNER_TEMP=/work', '-e', 'TEST_ROOT=' + u.ROOT, '-e', 'DBHOST=127.0.0.1']
        for key in ('MYSQL_USER', 'MYSQL_DATABASE', 'MYSQL_PASSWORD', 'DBTYPE'):
            cmd.extend(['-e', key])
        raw = self.run(label, cmd + [self.image, 'php', *args], check=False)
        return self.report['exit_codes'][label], raw

    def observe(self, stage, row, fields):
        ready = stage == 'ready'
        code, raw = self.cli('probe-' + stage, '-r', INSPECT, 'ready' if ready else 'installed')
        require(type(code) is int and code == 0, 'database probe failed')
        info = pr48.parse(raw)
        version = u.server(row['engine'], info)
        require(row.setdefault('server', version) == version, 'database changed')
        tables = info['tables']
        if ready:
            require(tables == [], 'reused database')
            return dict(tables=0, interfaces=info['interfaces'])
        observed = pr48.installed('fresh', row['engine'], info)
        require(c.encoded(info.get('counts')) == c.encoded([1, 1]), 'wrong task/provider registrations')
        required = {'mdl_config', 'mdl_config_plugins', 'mdl_task_scheduled', 'mdl_message_providers'}
        required.update('mdl_' + name for name in fields)
        require(type(tables) is list and len(set(tables)) == len(tables) and required <= set(tables)
                and c.positive(info['files']) and info['files'] == row['package']['installed_files']
                and info['digest'] == row['package']['installed_digest'], 'incomplete installed database or plugin files')
        return dict(observed, php=info['php'], interfaces=info['interfaces'], registrations=info['counts'], tables=len(tables),
                    table_digest=digest(sorted(tables)), files=info['files'], digest=info['digest'])

    def exercise(self, row, plugins):
        fields = u.schema(plugins)
        require(len(fields) == 194 and sum(map(len, fields.values())) == 2626, 'changed schema definition')
        observations = row['observations'] = dict(ready=self.observe('ready', row, fields))
        steps = row['checks'] = {}
        snapshots = []
        for label in c.ORDER:
            action = 'candidate-schema' if label == 'repeat-schema' else label
            args = ['-r', INSTALL] if label == 'install' else u.command(action, None)
            path = self.work / 'results' / (label + '.json')
            if label.endswith('snapshot'):
                require(not path.exists() and not path.is_symlink(), 'reused snapshot')
            code, output = self.cli(label, *args)
            steps[label] = pr48.evidence('fresh', action, code, output)
            if label == 'install':
                require(output.strip().splitlines()[-1] == b'Installation completed successfully.' and
                        not re.search(rb'\b(?:error|failed|failure|exception|fatal|warning|notice|deprecated)\b',
                                      output, re.I), 'contradictory installation output')
            if label in ('install', 'repeat-upgrade'):
                observations[label] = self.observe(label, row, fields)
                audit(self.core, plugins)
            if label.endswith('snapshot'):
                raw = u.output_bytes(path)
                pr48.snapshot(raw, fields)
                snapshots.append(raw)
        row['snapshot'] = pr48.compare(*snapshots)
        audit(self.core, plugins)

    def cleanup(self, row):
        # Restrict removal to this job's unique label and the container id returned by Docker.
        cidfile = self.work / 'cid'
        owned = self.run('owned', ['docker', 'ps', '-aq', '--no-trunc', '--filter', 'label=' + self.tag]).splitlines()
        if cidfile.exists() or self.db or owned:
            cid = read(cidfile, 128).decode().strip()
            require(re.fullmatch('[a-f0-9]{64}', cid) and owned == [cid.encode()] and
                    (not self.db or self.db == cid), 'unconfirmed container ownership')
            removed = self.run('db-remove', ['docker', 'rm', '-fv', cid])
            require(removed.strip() == cid.encode(), 'database removal unconfirmed')
            row['cleanup']['database'] = True
        require(not self.run('absent', ['docker', 'ps', '-aq', '--no-trunc', '--filter', 'label=' + self.tag]),
                'remaining containers')
        row['cleanup']['containers'] = True
        if self.report['exit_codes'].get('php-image') == 0:
            self.run('image-remove', ['docker', 'image', 'rm', self.image])
            require(not self.run('image-absent', ['docker', 'image', 'ls', '-q', self.image]), 'remaining PHP image')
            row['cleanup']['php_image'] = True

    def install_zip(self, row, plugins, driver):
        u.capacity(self.work, 5, 150000)
        self.tag = 'org.bms.zip53=' + secrets.token_hex(16)
        self.env['MYSQL_DATABASE'] = 'bmsci_' + secrets.token_hex(5) + '_zip53'
        row['cleanup'] = {}
        try:
            self.run('db-image', ['docker', 'pull', row['image']])
            self.dependencies(m.git('cat-file', 'blob', row['package']['source']['pr_head'] +
                                    ':tools/ci/moodle53.Dockerfile'))
            require(self.report['verified_inputs'] == {k: c.TARGET[k] for k in (
                'core_sha256', 'lock_sha256', 'composer_sha256', 'dependencies_sha256', 'packages', 'phpunit')},
                'wrong verified inputs')
            row['vendor'] = self.report['vendor_readonly']
            u.layout(self.core)
            materialize(self.core, plugins)
            for name in ('data', 'results'):
                (self.work / name).mkdir(mode=0o700)
            (self.work / 'moodle_acceptance.php').write_bytes(driver)
            (self.core / 'config.php').write_text(CONFIG)
            launch = ['docker', 'run', '--pull=never', '-d', '--network', 'none', '--cidfile', str(self.work / 'cid')]
            for key in ('MYSQL_USER', 'MYSQL_DATABASE', 'MYSQL_PASSWORD', 'MYSQL_ROOT_PASSWORD'):
                launch.extend(['-e', key])
            self.db = self.run('db-start', launch + [row['image'], '--character-set-server=utf8mb4',
                                                     '--collation-server=utf8mb4_unicode_ci']).decode().strip()
            require(re.fullmatch('[a-f0-9]{64}', self.db) and
                    read(self.work / 'cid', 128).decode().strip() == self.db, 'wrong container id')
            row['database_id'] = sha(self.db.encode())
            self.exercise(row, plugins)
        finally:
            self.cleanup(row)


def install(temp, package, plugins, driver, engine):
    row = c.fixed(package, engine)
    with tempfile.TemporaryDirectory(dir=temp) as private:
        work = Path(private) / 'work'
        work.mkdir()
        job = ZipJob(work, None, dict(engine=engine, exit_codes={}))
        job.install_zip(row, plugins, driver)
    require(not os.path.lexists(private), 'remaining temporary files')
    row['cleanup']['private_tree'] = True
    m.identity(package['source']['pr_head'], package['source']['tree'])
    row['status'] = 'PASS'
    c.validate(row, package, engine)
    return row


def finish(temp, source, binding):
    folder = temp / 'zip53-receipts'
    names = {engine: f"zip53-{engine}-{source['run_id']}-a{source['run_attempt']}" for engine in ENGINES}
    children(folder, names.values())
    rows = {}
    for engine, name in names.items():
        children(folder / name, ['receipt.json'])
        raw = read(folder / name / 'receipt.json', 131072)
        row = rows[engine] = pr48.parse(raw)
        require(c.encoded(row) == raw and digest(row['package']) == binding and
                row['package']['source'] == source, 'foreign or ambiguous receipt')
    c.complete(rows, rows['mariadb']['package'])


def main(action, env):
    require(action in ('prepare', 'install', 'finish'), 'unknown action')
    temp, source = context(env, action == 'prepare')
    if action == 'finish':
        finish(temp, source, env['PACKAGE_BINDING'])
        print('Both ZIP53 fresh installations verified. No release authorization.')
        return
    package, plugins, driver = inputs(temp / 'zip53-package', source)
    binding = digest(package)
    if action == 'prepare':
        with Path(env['GITHUB_OUTPUT']).open('a') as output:
            output.write('tree=' + source['tree'] + '\nbinding=' + binding + '\n')
        return
    require(binding == env['PACKAGE_BINDING'], 'package differs from current contract job')
    output = temp / 'zip53-evidence'
    output.mkdir()
    receipt = {'status': 'HOLD'}
    try:
        receipt = install(temp, package, plugins, driver, env['DB_ENGINE'])
    finally:
        (output / 'receipt.json').write_bytes(c.encoded(receipt))


if __name__ == '__main__':
    try:
        main(sys.argv[1], os.environ)
    except Exception:
        # CLI, SQL, Docker, file content, transient credentials and diagnostics must stay private.
        print('HOLD ZIP53: input, installation, evidence or cleanup failed', file=sys.stderr)
        raise SystemExit(1)
