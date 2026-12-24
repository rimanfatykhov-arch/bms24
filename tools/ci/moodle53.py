#!/usr/bin/env python3
"""Additional 5.3 FULL on GitHub-hosted Linux. No ports, production settings or remote database."""
import concurrent.futures
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tarfile
import tempfile
import zipfile
from hashlib import sha1

from moodle53_contract import ENGINES, SUITES, configuration, database, digest, junit, require, sha, validate

CORE = '69ba3599264548129277efa3cc1a728c866d05e6ed67d810b4c04f2986b6d9ce'
COMPOSER = '04f8b003da4e3a2459056591fbfebd02b4dc3e5adeb158616b90cf55a65113ec'
LOCK = '48d1417a3548e061f3087ef8e380fb86151b6e458c018b24810911302350d001'
# Hash unpacked files instead of GitHub-generated ZIP headers and timestamps.
PACKAGES = '18eb3d8aa8db85836788a6d2f8a18dc99c086bbb32cc6ec8ead306a6b4074729'
CONFIG = r"""<?php
unset($CFG);
global $CFG;
$CFG = new stdClass();
$CFG->dbtype = getenv('DBTYPE');
$CFG->dblibrary = 'native';
$CFG->dbhost = '127.0.0.1';
$CFG->dbname = getenv('MYSQL_DATABASE');
$CFG->dbuser = getenv('MYSQL_USER');
$CFG->dbpass = getenv('MYSQL_PASSWORD');
$CFG->prefix = 'base_';
$CFG->dboptions = ['dbpersist'=>0, 'dbport'=>'3306', 'dbsocket'=>'', 'dbcollation'=>'utf8mb4_unicode_ci'];
$CFG->wwwroot = 'http://127.0.0.1';
$CFG->dataroot = '/work/data';
$CFG->phpunit_dataroot = '/work/unit';
$CFG->phpunit_prefix = 'pht_';
$CFG->noemailever = true;
$CFG->updateautocheck = false;
$CFG->disableupdatenotifications = true;
$CFG->curlsecurityblockedhosts = "0.0.0.0/0\n::/0";
$CFG->directorypermissions = 0770;
require_once(__DIR__ . '/lib/setup.php');
"""
PROBE = r"""
$net = array_values(array_diff(scandir('/sys/class/net'), ['.', '..']));
if ($net !== ['lo']) { throw new Exception('Expected only loopback'); }
for ($i = 0; ; ++$i) {
    try {
        $db = new mysqli('127.0.0.1', getenv('MYSQL_USER'), getenv('MYSQL_PASSWORD'), getenv('MYSQL_DATABASE'));
        break;
    } catch (mysqli_sql_exception $e) {
        if ($i >= 90) { throw $e; }
        sleep(2);
    }
}
[$version, $comment] = $db->query('SELECT VERSION(), @@version_comment')->fetch_row();
$info = ['version'=>$version, 'comment'=>$comment, 'php'=>PHP_VERSION, 'interfaces'=>$net];
if ($argv[1] === 'installed') {
    $info['core'] = (string)(int)$db->query("SELECT value FROM pht_config WHERE name='version'")->fetch_row()[0];
    $rows = $db->query("SELECT plugin, value FROM pht_config_plugins WHERE name='version'
        AND plugin IN ('local_kbacompany','local_kbacorporate')");
    foreach ($rows as $row) { $info['plugins'][$row['plugin']] = $row['value']; }
}
echo json_encode($info, JSON_THROW_ON_ERROR);
"""


def fetch(url):
    return subprocess.check_output(['curl', '--fail', '--location', '--silent', '--show-error', '--proto', '=https',
                                    '--retry', '3', '--max-time', '180', url])


def locked(lock):
    packages = lock['packages'] + lock['packages-dev']
    require(len(packages) == 115 and len({p['name'] for p in packages}) == 115, 'wrong dependency set')
    return {p['name']: (p['version'], p['dist']['reference']) for p in packages}


def cache_entry(pkg, cache, get=fetch):
    # Same Composer cache key and codeload archives as the offline 5.3.2 acceptance.
    url = pkg['dist']['url']
    match = re.fullmatch(r'https://api.github.com/repos/([\w.-]+/[\w.-]+)/zipball/([a-f0-9]{40})', url)
    require(match and match[2] == pkg['dist']['reference'] == pkg['source']['reference'], 'unknown dependency origin')
    data = get(f'https://codeload.github.com/{match[1]}/legacy.zip/{match[2]}')
    entries = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        require(archive.comment.decode() == match[2], 'wrong ZIP commit for ' + pkg['name'])
        for item in archive.infolist():
            if not item.is_dir():
                key = pkg['name'] + '/' + item.filename.split('/', 1)[1]
                require(key not in entries and '..' not in key.split('/'), 'invalid dependency path')
                entries[key] = sha(archive.read(item))
    folder = cache / 'files' / pkg['name']
    folder.mkdir(parents=True)
    (folder / (sha1(url.encode()).hexdigest() + '.zip')).write_bytes(data)
    return entries


def prepare(work):
    archive = fetch('https://download.moodle.org/download.php/direct/stable503/moodle-5.3.2.tgz')
    composer = fetch('https://getcomposer.org/download/2.11.3/composer.phar')
    require(sha(archive) == CORE and sha(composer) == COMPOSER, 'Moodle or Composer digest mismatch')
    (work / 'composer.phar').write_bytes(composer)
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
        tar.extractall(work, filter='data')
    core = work / 'moodle'
    lock = (core / 'composer.lock').read_bytes()
    require(sha(lock) == LOCK and not (core / 'config.php').exists() and not (core / 'vendor').exists(),
            'wrong lock or reused Moodle')
    meta = json.loads(lock)
    expected = locked(meta)
    files = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for entry in pool.map(lambda p: cache_entry(p, work / 'cache'), meta['packages'] + meta['packages-dev']):
            files.update(entry)
    require(len(files) == 8656 and digest(files) == PACKAGES, 'dependency contents changed')
    return expected, files


def verify_vendor(installed, archives):
    # The metapackage contributes no installed files. Composer generates its autoloader and
    # platform-specific bin proxies separately (including .bat launchers only on Windows).
    sources = {p: value for p, value in archives.items() if not p.startswith('moodle/moodle-testing/')}
    generated = installed.keys() - sources.keys()
    require(len(sources) == 8651 and all(installed.get(p) == h for p, h in sources.items()),
            'installed vendor files differ from verified archives')
    require(all(p == 'autoload.php' or (p.count('/') == 1 and p.startswith(('bin/', 'composer/')))
                for p in generated), 'unexpected files in installed packages')
    return dict(sources=len(sources), generated=len(generated), sha256=digest(installed))


def git(*args):
    return subprocess.check_output(['git', *args])


def identity(head, tree):
    require(re.fullmatch('[a-f0-9]{40}', head) and re.fullmatch('[a-f0-9]{40}', tree), 'invalid PR identity')
    require(git('rev-parse', 'HEAD', 'HEAD^{tree}').decode().splitlines() == [head, tree],
            'checkout differs from the classified head or tree')
    require(not git('status', '--porcelain', '--untracked-files=no'), 'dirty candidate')


def copy_plugins(core, head):
    # Read the committed blobs, independent of line-ending filters and untracked files.
    rows = git('ls-tree', '-rz', head, '--', 'local/kbacompany/', 'local/kbacorporate/').split(b'\0')[:-1]
    blobs = [(row.split(b'\t', 1)[0].split(), row.split(b'\t', 1)[1].decode()) for row in rows]
    stream = io.BytesIO(subprocess.check_output(['git', 'cat-file', '--batch'],
                                               input=b''.join(meta[2] + b'\n' for meta, _ in blobs)))
    files = {}
    for (mode, kind, oid), name in blobs:
        require(kind == b'blob' and mode in (b'100644', b'100755'), 'unexpected plugin entry')
        actual, kind, size = stream.readline().split()
        data = stream.read(int(size))
        require(actual == oid and kind == b'blob' and stream.read(1) == b'\n'
                and sha1(b'blob ' + size + b'\0' + data).hexdigest() == oid.decode(), 'wrong committed source')
        dest = core / 'public' / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open('xb') as f:
            f.write(data)
        if mode == b'100755':
            dest.chmod(0o755)
        files[name] = sha(data)
    require(not stream.read() and all('local/' + p + '/version.php' in files for p in SUITES), 'incomplete plugins')
    return files


class Job:
    def __init__(self, work, evidence, report):
        self.work, self.evidence, self.report = work, evidence, report
        self.core = work / 'moodle'
        self.image = 'bms53-' + secrets.token_hex(8)
        self.db = None
        self.env = dict(MYSQL_USER='unit', MYSQL_DATABASE='unit_tests', DBTYPE=ENGINES[report['engine']][0],
                        MYSQL_PASSWORD=secrets.token_hex(24), MYSQL_ROOT_PASSWORD=secrets.token_hex(24))

    def clean(self, data):
        for key in ('MYSQL_PASSWORD', 'MYSQL_ROOT_PASSWORD'):
            data = data.replace(self.env[key].encode(), b'[redacted]')
        return data

    def run(self, label, cmd, data=None, check=True):
        print(label, flush=True)
        proc = subprocess.run(cmd, input=data, capture_output=True, env={**os.environ, **self.env})
        stdout, stderr = self.clean(proc.stdout), self.clean(proc.stderr)
        (self.evidence / (label + '.log')).write_bytes(stdout + stderr)
        self.report['exit_codes'][label] = proc.returncode
        require(not check or proc.returncode == 0, label + ' failed, see its log')
        return stdout

    def php(self, label, *args, check=True):
        network = 'container:' + self.db if self.db else 'none'
        cmd = ['docker', 'run', '--rm', '--network', network, '--user', f'{os.getuid()}:{os.getgid()}',
               '--cap-drop=ALL', '--security-opt=no-new-privileges', '-v', str(self.work) + ':/work',
               '-e', 'COMPOSER_DISABLE_NETWORK=1', '-e', 'COMPOSER_CACHE_DIR=/work/cache', '-e', 'COMPOSER_HOME=/tmp/home']
        if self.db:
            cmd.extend(['-v', f'{self.core}/vendor:/work/moodle/vendor:ro'])
            for key in ('MYSQL_DATABASE', 'MYSQL_USER', 'MYSQL_PASSWORD', 'DBTYPE'):
                cmd.extend(['-e', key])
            for plugin in SUITES:
                cmd.extend(['-v', f'{self.core}/public/local/{plugin}:/work/moodle/public/local/{plugin}:ro'])
        return self.run(label, cmd + [self.image, 'php', *args], check=check)

    def dependencies(self, recipe):
        self.run('php-image', ['docker', 'build', '-t', self.image, '-'], data=recipe)
        expected, sources = prepare(self.work)
        composer = ['/work/composer.phar', '--no-plugins', '--no-scripts', '--no-interaction']
        self.php('dependencies', *composer, 'install', '--prefer-dist', '--no-progress')
        self.php('platform', *composer, 'check-platform-reqs')
        packages = json.loads((self.core / 'vendor/composer/installed.json').read_bytes())['packages']
        actual = {p['name']: (p['version'], p['dist']['reference']) for p in packages}
        require(actual == expected and len(packages) == 115 and sha((self.core / 'composer.lock').read_bytes()) == LOCK,
                'installed dependencies differ from lock')
        vendor = self.core / 'vendor'
        installed = {}
        for path in vendor.rglob('*'):
            require(not path.is_symlink(), 'unexpected vendor link')
            if path.is_file():
                installed[path.relative_to(vendor).as_posix()] = sha(path.read_bytes())
        self.report['vendor_readonly'] = verify_vendor(installed, sources)
        require(self.php('phpunit-version', 'vendor/bin/phpunit', '--version').startswith(b'PHPUnit 11.5.56 by '),
                'wrong PHPUnit')
        self.report['verified_inputs'] = dict(core_sha256=CORE, lock_sha256=LOCK, composer_sha256=COMPOSER,
                                              dependencies_sha256=PACKAGES, packages=len(actual), phpunit='11.5.56')

    def install(self):
        self.dependencies(Path(__file__).with_name('moodle53.Dockerfile').read_bytes())
        files = copy_plugins(self.core, self.report['head'])
        self.report['source'] = dict(files=len(files), sha256=digest(files))
        for name in ('unit', 'data'):
            (self.work / name).mkdir()
        (self.core / 'config.php').write_text(CONFIG)
        launch = ['docker', 'run', '-d', '--network', 'none']
        for key in ('MYSQL_USER', 'MYSQL_DATABASE', 'MYSQL_PASSWORD', 'MYSQL_ROOT_PASSWORD'):
            launch.extend(['-e', key])
        self.db = self.run('start-db', launch + [self.report['image']]).decode().strip()
        require(re.fullmatch('[a-f0-9]{64}', self.db), 'no database container')
        self.report['ready'] = json.loads(self.php('ready', '-r', PROBE, 'ready'))
        for action in ('install', 'buildconfig'):
            log = self.php(action, 'public/admin/tool/phpunit/cli/util.php', '--' + action)
            require(not re.search(rb'\b(?:Warning|Fatal error|Parse error):', log), action + ' produced a warning')
        info = json.loads(self.php('installed', '-r', PROBE, 'installed'))
        self.report['installed'] = info
        database(self.report['engine'], info)
        cfg = (self.core / 'phpunit.xml').read_bytes()
        configuration(cfg)
        self.report['phpunit_xml_sha256'] = sha(cfg)
        (self.evidence / 'phpunit.xml').write_bytes(self.clean(cfg))

    def suite(self, plugin):
        result = self.report['suites'][plugin] = {'status': 'FAIL'}
        xml = self.work / (plugin + '.xml')
        require(not xml.exists() and not xml.is_symlink(), 'reused JUnit')
        require(sha((self.core / 'phpunit.xml').read_bytes()) == self.report['phpunit_xml_sha256'], 'config drift')
        output = self.php(plugin, 'vendor/bin/phpunit', '--configuration', '/work/moodle/phpunit.xml',
                          '--display-notices', '--display-phpunit-deprecations', '--display-warnings',
                          '--display-deprecations', '--fail-on-risky', '--fail-on-skipped', '--fail-on-incomplete',
                          '--fail-on-empty-test-suite', '--fail-on-phpunit-warning', '--log-junit', '/work/' + xml.name,
                          '--testsuite', 'local_' + plugin + '_testsuite', check=False)
        require(xml.is_file() and not xml.is_symlink(), 'missing JUnit')
        data = self.clean(xml.read_bytes())
        (self.evidence / xml.name).write_bytes(data)
        result.update(junit_sha256=sha(data), stdout_sha256=sha(output))
        cases = junit(data, plugin)
        (self.evidence / (plugin + '-cases.json')).write_text(json.dumps(cases, indent=1, sort_keys=True))
        result.update(validate(plugin, cases, output.decode(), self.report['exit_codes'][plugin]))
        result['status'] = 'PASS'

    def run_all(self):
        try:
            self.install()
            for plugin in SUITES:
                try:
                    self.suite(plugin)
                except Exception as exc:
                    self.report['suites'][plugin]['error'] = self.clean(str(exc).encode()).decode()
            require(all(self.report['suites'][p]['status'] == 'PASS' for p in SUITES), 'incomplete or failing suites')
            totals = {key: sum(self.report['suites'][p][key] for p in SUITES)
                      for key in ('tests', 'assertions', 'notices', 'phpunit_deprecations')}
            require(totals['tests'] == 983 and totals['assertions'] == 10297, 'unexpected combined coverage')
            self.report['totals'] = totals
            require(sha((self.core / 'phpunit.xml').read_bytes()) == self.report['phpunit_xml_sha256'], 'config drift')
        finally:
            if self.db and re.fullmatch('[a-f0-9]{64}', self.db):
                self.run('cleanup', ['docker', 'rm', '-fv', self.db])


def main():
    temp = Path(os.environ['RUNNER_TEMP']).resolve()
    evidence = temp / 'moodle53-evidence'
    evidence.mkdir()
    engine = os.environ['DB_ENGINE']
    report = dict(status='FAIL', scope='Moodle 5.3.2 FULL with temporary Corporate', engine=engine,
                  image=ENGINES[engine][1], head=os.environ['PR_HEAD'], base=os.environ['PR_BASE'],
                  tree=os.environ['PR_TREE'], run=os.environ['GITHUB_RUN_ID'], attempt=os.environ['GITHUB_RUN_ATTEMPT'],
                  suites={p: {'status': 'NOT RUN'} for p in SUITES}, exit_codes={})
    try:
        identity(report['head'], report['tree'])
        with tempfile.TemporaryDirectory(dir=temp) as path:
            job = Job(Path(path), evidence, report)
            try:
                job.run_all()
            except Exception as exc:
                report['error'] = job.clean(str(exc).encode()).decode()
                raise
        identity(report['head'], report['tree'])
        report['status'] = 'PASS'
    finally:
        (evidence / 'receipt.json').write_text(json.dumps(report, indent=2) + '\n')
        print(engine, report['status'], flush=True)


if __name__ == '__main__':
    main()
