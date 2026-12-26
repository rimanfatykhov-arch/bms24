"""Static and observed evidence for the additional PR90 ZIP installation. No release verdict."""
import io
import json
from pathlib import Path
import re
import struct
import sys
import unicodedata
import zipfile

import moodle53 as m
from moodle53_contract import ENGINES, PLUGINS, digest, require, sha
import upgrade53 as u
import upgrade53_contract as pr48

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_install as build
from verify_install import MAX_FILES, MAX_MEMBER, MAX_TOTAL

COMPANY = 'local_kbacompany'
CORPORATE = 'local_kbacorporate'
ZIP = 'candidate-install.zip'
FLOOR = 'fbf36ed350732b46a232a56a216b3d78c733da34'
LEGACY = dict(moodle_tag_object='b27f0816159a7555a0b3ad9ff2f8f8ef701a29fa',
              moodle_git='df1157bb845eabedd31989d6a1a6e18f638ff890', moodle='4.1.22', php='8.1',
              mariadb='10.11.19', percona='8.0.46-37', playwright='1.49.1')
SCOPE = ('Install local_kbacompany only; Corporate is a tested prerequisite, not included in this ZIP. '
         'Production baseline unverified.')
ORDER = ('install', 'candidate-schema', 'snapshot', 'repeat-upgrade', 'repeat-schema', 'repeat-snapshot')
# The Moodle 5.3.2 EN CLI writes schema/snapshot markers to stdout. upgrade.php:164
# uses cli_error(..., 0), including the leading newline on stderr. Preserve raw hashes.
INSTALL_END = b'Installation completed successfully.'
SCHEMA = b'Database structure is ok.\n'
SNAPSHOT = pr48.SNAPSHOT.format(194).encode() + b'\n'
NOOP = (b'\nNo upgrade needed for the installed version 5.3.2 (Build: 20261207) (2026100502). '
        b'Thanks for coming anyway!\n')
FIXED = {'candidate-schema': SCHEMA, 'snapshot': SNAPSHOT, 'repeat-upgrade': NOOP,
         'repeat-schema': SCHEMA, 'repeat-snapshot': SNAPSHOT}
ENDINGS = {'LF': b'\n', 'CRLF': b'\r\n'}
TARGET = dict(moodle='5.3.2', core='2026100502', php='8.3.38', plugins=PLUGINS, driver=pr48.DRIVER,
              core_sha256=m.CORE, lock_sha256=m.LOCK, composer_sha256=m.COMPOSER,
              dependencies_sha256=m.PACKAGES, packages=115, phpunit='11.5.56')


def encoded(value):
    return (json.dumps(value, indent=2, allow_nan=False) + '\n').encode()


def source_id(head, tree, base, run, attempt, artifact):
    require(all(re.fullmatch('[a-f0-9]{40}', s) for s in (head, tree, base)) and head != base and
            all(re.fullmatch('[1-9][0-9]*', s) for s in (run, attempt)) and
            artifact == f'release-install-{run}-a{attempt}', 'wrong source or artifact attempt')
    return dict(checkout_sha=head, tree=tree, pr_head=head, base=base, run_id=run, run_attempt=attempt)


def selection(plugins):
    # Apply the packager's inclusion rules to immutable Git blobs, never to the runner checkout.
    require(plugins.keys() == PLUGINS.keys(), 'wrong plugin set')
    components, expected = {}, {}
    for plugin, ver in PLUGINS.items():
        files = plugins[plugin]
        names = set()
        for path, (mode, raw) in files.items():
            parts = path.split('/')
            require(mode in (b'100644', b'100755') and not set(parts) & {'', '.', '..', '.git', 'moodledata'}
                    and not any(c in path for c in ('\\', ':', '\0')) and unicodedata.normalize('NFC', path) == path
                    and all(p.rstrip(' .') == p for p in parts) and path.casefold() not in names,
                    'unsafe or ambiguous plugin path')
            names.add(path.casefold())
            leaf = parts[-1]
            require(leaf not in build.FORBIDDEN_FILES and not leaf.startswith('.env.'), 'sensitive plugin path')
            if plugin == COMPANY and not (set(parts) & build.EXCLUDE_DIRS or leaf in build.EXCLUDE_FILES
                    or Path(leaf).suffix.lower() in build.DEV_ONLY_SUFFIXES | {'.zip'} or '.tmp.' in leaf):
                expected['kbacompany/' + path] = raw
        meta = files['version.php'][1]
        text = meta.decode('utf-8')
        release = re.findall(r"\$plugin->release\s*=\s*'([^']+)'", text)
        require(len(release) == 1 and re.findall(r'\$plugin->version\s*=\s*(\d+);', text) == [ver] and
                re.findall(r"\$plugin->component\s*=\s*'(\w+)'", text) == [plugin], 'wrong component')
        components[plugin.replace('_', '/')] = dict(version=int(ver), release=release[0], version_php_sha256=sha(meta))
    return components, expected


def archive(raw, expected):
    rows, selected, total = [], {}, 0
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        info = z.infolist()
        require(0 < len(info) <= MAX_FILES and not z.comment and info[0].header_offset == 0
                and raw[-22:-18] == b'PK\x05\x06' and raw[-2:] == b'\0\0'
                and z.namelist() == sorted(expected), 'wrong package index')
        offset, directory = 0, 0
        for item in info:
            name = item.filename
            total += item.file_size
            require(item.orig_filename == name and not item.is_dir() and item.flag_bits in (0, 0x800)
                    and item.date_time == build.ZIP_DATE and item.create_system == 3
                    and item.external_attr == 0o100644 << 16 and item.compress_type == zipfile.ZIP_DEFLATED
                    and item.create_version == item.extract_version == 20 and item.volume == item.internal_attr == 0
                    and not item.comment and not item.extra and item.file_size <= MAX_MEMBER and total <= MAX_TOTAL,
                    'unsafe or noncanonical archive')
            # ZipFile.read uses the central directory and can ignore inconsistent local CRCs/sizes.
            # No descriptors, extra records, interleaved data, ZIP64 or additional disks in PR90.
            header = item.FileHeader(zip64=False)
            require(item.header_offset == offset and raw.startswith(header, offset), 'local ZIP header mismatch')
            offset += len(header) + item.compress_size
            directory += 46 + len(name.encode())
            data = z.read(item)
            require(data == expected[name] and len(data) == item.file_size, 'archive differs from PR head')
            rows.append(dict(path=name, sha256=sha(data), bytes=len(data)))
            # Only these bytes (not the raw Company Git tree) will be written into Moodle.
            selected[name.removeprefix('kbacompany/')] = (b'100644', data)
        end = struct.pack('<4s4H2IH', b'PK\x05\x06', 0, 0, len(info), len(info), directory, offset, 0)
        require(offset + directory + len(end) == len(raw) and raw.endswith(end), 'wrong ZIP boundaries')
    return rows, selected


def inventory(plugins):
    return {'local/' + p.removeprefix('local_') + '/' + n: sha(b)
            for p, files in plugins.items() for n, (_, b) in files.items()}


def verify(raw, manifest, sums, source, plugins, origins):
    """Compare even the order, types and original encoding to the PR90 producer."""
    run, attempt = source['run_id'], source['run_attempt']
    identity = source_id(source['pr_head'], source['tree'], source['base'], run, attempt,
                         f'release-install-{run}-a{attempt}')
    require(encoded(source) == encoded(identity), 'noncanonical source')
    components, expected = selection(plugins)
    rows, selected = archive(raw, expected)
    artifact = dict(component=COMPANY, version=int(PLUGINS[COMPANY]), files=len(rows), zip_sha256=sha(raw), zip_name=ZIP)
    doc = dict(artifact=artifact, entries=rows, source=source, components=components, runtime_target=LEGACY,
               origins=pr48.parse(origins), scope=SCOPE)
    require(manifest == encoded(doc), 'wrong original manifest')
    require(sums == f'{sha(raw)}  {ZIP}\n{sha(manifest)}  manifest.json\n'.encode(), 'wrong checksum file')
    installed = {COMPANY: selected, CORPORATE: plugins[CORPORATE]}
    original, actual = inventory(plugins), inventory(installed)
    excluded = {k: v for k, v in original.items() if k not in actual}
    summary = dict(source=source, artifact=artifact, manifest_sha256=sha(manifest), sums_sha256=sha(sums),
                   runtime_target=LEGACY, components=components, origins_sha256=sha(origins),
                   git_trees={k: u.tree_id(v) for k, v in plugins.items()},
                   git_files=len(original), git_digest=digest(original),
                   excluded_files=len(excluded), excluded_digest=digest(excluded),
                   corporate_files=len(plugins[CORPORATE]), installed_files=len(actual),
                   installed_digest=digest(actual))
    return summary, installed


def fixed(package, engine):
    return dict(scope='ZIP53_FRESH_INSTALL_ONLY', package=package, target=TARGET, engine=engine,
                dbtype=ENGINES[engine][0], image=ENGINES[engine][1], release_authorized=False)


def positive(value):
    return type(value) is int and value > 0


def hashed(value):
    return type(value) is str and bool(re.fullmatch('[0-9a-f]{64}', value))


def check_step(label, item):
    require(type(item) is dict and item.get('step') == label and item.get('ending') in ENDINGS and
            type(item.get('exit_code')) is int and item['exit_code'] == 0 and positive(item.get('bytes')) and
            hashed(item.get('sha256')), 'missing or misattributed CLI result')
    keys = {'step', 'ending', 'exit_code', 'bytes', 'sha256'}
    eol = ENDINGS[item['ending']]
    if label != 'install':
        expected = FIXED[label].replace(b'\n', eol)
        require(set(item) == keys and item['bytes'] == len(expected) and item['sha256'] == sha(expected),
                'unexpected fixed CLI result')
        return
    counts = ('xmldb_diagnostics', 'debugging_calls')
    require(set(item) == keys | set(counts) and all(type(item[n]) is int and item[n] >= 0 for n in counts),
            'incomplete installation diagnostics')
    # The prefix varies with timing and XMLDB diagnostics. Never imply it was empty or a fixed digest.
    end = INSTALL_END + eol
    minimum = len(end) + len(b'++ XMLDB ') * item['xmldb_diagnostics'] + len(b'call to debugging()') * item['debugging_calls']
    require(item['bytes'] >= minimum and (item['bytes'] == len(end)) == (item['sha256'] == sha(end))
            and all(item['sha256'] != sha(text.replace(b'\n', newline))
                    for text in (*FIXED.values(), INSTALL_END + b'\n') for newline in ENDINGS.values()
                    if text.replace(b'\n', newline) != end), 'inconsistent installation output')


def evidence(label, code, output):
    action = 'candidate-schema' if label == 'repeat-schema' else label
    item = pr48.evidence('fresh', action, code, output)
    ending = 'CRLF' if output.endswith(b'\r\n') else 'LF'
    item.update(step=label, ending=ending)
    if label == 'install':
        end = INSTALL_END + ENDINGS[ending]
        prefix = output[:-len(end)]
        require(output.endswith(end) and (not prefix or prefix.endswith(b'\n')) and INSTALL_END not in prefix
                and not re.search(rb'\b(?:fail|failed|failure|error|exception|fatal|warning|notice|deprecated)\b',
                                  output, re.I), 'contradictory installation output')
        item.update(xmldb_diagnostics=len(re.findall(rb'^\+\+ XMLDB ', prefix, re.M)),
                    debugging_calls=prefix.count(b'call to debugging()'))
    check_step(label, item)
    return item


def validate(row, package, engine):
    """Require the full successful receipt from this run, including post-cleanup evidence."""
    values = fixed(package, engine)
    # Canonical comparisons distinguish booleans from integers and reject unknown keys.
    require(type(row) is dict and row.keys() == values.keys() | {'status', 'server', 'database_id', 'vendor', 'checks', 'observations',
                                          'snapshot', 'cleanup'}
            and encoded({k: row[k] for k in values}) == encoded(values) and row['status'] == 'PASS'
            and hashed(row['database_id']), 'wrong identity or incomplete installation')
    vendor = row['vendor']
    require(type(vendor) is dict and set(vendor) == {'sources', 'generated', 'sha256'} and type(vendor['sources']) is int
            and vendor['sources'] == 8651 and positive(vendor['generated']) and hashed(vendor['sha256']),
            'missing dependency verification')
    checks = row['checks']
    require(type(checks) is dict and tuple(checks) == ORDER, 'incomplete step sequence')
    for label, item in checks.items():
        check_step(label, item)
    snap = row['snapshot']
    require(type(snap) is dict and set(snap) == {'bytes', 'sha256', 'equal'} and positive(snap['bytes']) and hashed(snap['sha256'])
            and snap['equal'] is True, 'missing schema comparison')
    obs = row['observations']
    require(type(obs) is dict and tuple(obs) == ('ready', 'install', 'repeat-upgrade') and
            encoded(obs['ready']) == encoded(dict(tables=0, interfaces=['lo'])) and
            encoded(obs['install']) == encoded(obs['repeat-upgrade']), 'missing or divergent probes')
    state = obs['install']
    require(type(state) is dict and
            set(state) == {'core', 'plugins', 'php', 'interfaces', 'tables', 'table_digest', 'files', 'digest', 'registrations'}
            and encoded(state['registrations']) == encoded([1, 1])
            and state['core'] == TARGET['core'] and state['plugins'] == PLUGINS and state['php'] == TARGET['php']
            and state['interfaces'] == ['lo'] and positive(state['tables']) and state['tables'] >= 198
            and hashed(state['table_digest']) and positive(state['files']) and state['files'] == package['installed_files']
            and state['digest'] == package['installed_digest'], 'incomplete version, schema or file probe')
    require(type(row['server']) is str and (row['server'] == '8.4.13-13' if engine == 'percona' else
            re.fullmatch(r'11\.4\.14-MariaDB(?:-[\w.+:~-]+)?', row['server'])), 'wrong server')
    require(encoded(row['cleanup']) == encoded(dict(database=True, containers=True, php_image=True, private_tree=True)),
            'cleanup not confirmed')


def complete(rows, package):
    require(rows.keys() == ENGINES.keys(), 'missing or extra engine')
    for engine, row in rows.items():
        validate(row, package, engine)
    require(len({r['database_id'] for r in rows.values()}) == len(ENGINES), 'database reused')
