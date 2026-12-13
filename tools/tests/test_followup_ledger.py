"""Follow-up ledger: per-line files must be exactly as strict as the serial hash list they replace."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('preservation_ledger', ROOT / 'tools/check_pr53_pr56_integration.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

MARKER_A = '// Synthetic ledger block A (test only).'
MARKER_B = '// Synthetic ledger block B (test only).'
KEYS_A = ['zz_ledgertest_a_one', 'zz_ledgertest_a_two']
KEYS_B = ['zz_ledgertest_b_one']


def block(marker, keys, lang):
    lines = [marker] + ["$string['%s'] = '%s %s';" % (key, key, lang) for key in keys]
    return ('\n'.join(lines) + '\n').encode('utf-8')


class FollowupLedgerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        planpath = Path('docs/reconcile/pr53-pr56-conflict-map.json')
        self.plan = json.loads((ROOT / planpath).read_text(encoding='utf-8'))
        paths = {row['path'] for row in self.plan['rows']}
        paths.update(self.plan['unchanged_schema_hashes'])
        paths.update([planpath.as_posix(), 'docs/reconcile/PR53_RELEASE_NOTES_0902_HISTORICAL.md',
                      'local/kbacompany/db/upgrade.php', 'tools/tests/moodle_acceptance.php'])
        for name in paths:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        # The temp tree starts from the frozen reviewed prefix only: real ledger blocks are covered by the
        # repository-level gate run, synthetic ones are added here.
        errors = []
        real = gate.load_followups(ROOT, errors)
        for lang, name in gate.LANG_PATHS.items():
            base = gate.lang_base(ROOT, lang, real, errors)
            (self.root / name).write_bytes(base)
        self.assertEqual([], errors)
        self.ledger = self.root / gate.LEDGER_DIR
        self.ledger.mkdir(parents=True, exist_ok=True)
        self.assertEqual([], gate.check(self.root), 'frozen prefix without ledger blocks must pass')

    def entry(self, name, marker, keys, **extra):
        data = {'id': name, 'decision': 'synthetic test decision',
                'lang_block': {'marker': marker, 'keys': keys,
                               'sha256_lf': {lang: hashlib.sha256(block(marker, keys, lang)).hexdigest()
                                             for lang in gate.LANG_PATHS}}}
        data.update(extra)
        (self.ledger / (name + '.json')).write_text(json.dumps(data), encoding='utf-8')
        return data

    def append(self, lang, blob):
        path = self.root / gate.LANG_PATHS[lang]
        path.write_bytes(path.read_bytes() + blob)

    def add_a(self):
        self.entry('line-a', MARKER_A, KEYS_A)
        for lang in gate.LANG_PATHS:
            self.append(lang, block(MARKER_A, KEYS_A, lang))

    def add_b(self):
        self.entry('line-b', MARKER_B, KEYS_B)
        for lang in gate.LANG_PATHS:
            self.append(lang, block(MARKER_B, KEYS_B, lang))

    def assert_lost(self, lang='en'):
        errors = gate.check(self.root)
        self.assertIn('parent source lost: ' + gate.LANG_PATHS[lang], errors)
        return errors

    def test_one_block_passes(self):
        self.add_a()
        self.assertEqual([], gate.check(self.root))

    def test_two_blocks_pass_in_either_order(self):
        self.add_a(); self.add_b()
        self.assertEqual([], gate.check(self.root))
        # The opposite merge order, and a different order per language, are the same reviewed set of bytes.
        errors = []
        for lang in gate.LANG_PATHS:
            path = self.root / gate.LANG_PATHS[lang]
            base = gate.lang_base(self.root, lang, gate.load_followups(self.root, errors), errors)
            order = [block(MARKER_B, KEYS_B, lang), block(MARKER_A, KEYS_A, lang)]
            path.write_bytes(base + b''.join(order if lang == 'en' else reversed(order)))
        self.assertEqual([], errors)
        self.assertEqual([], gate.check(self.root))

    def test_bytes_after_the_last_block_are_rejected(self):
        self.add_a()
        self.append('en', b'// stray\n')
        self.assert_lost()

    def test_changed_block_byte_is_rejected(self):
        self.add_a()
        path = self.root / gate.LANG_PATHS['ru']
        path.write_bytes(path.read_bytes().replace(b'zz_ledgertest_a_two ru', b'zz_ledgertest_a_two RU'))
        self.assert_lost('ru')

    def test_changed_base_byte_is_rejected(self):
        self.add_a()
        path = self.root / gate.LANG_PATHS['en']
        data = path.read_bytes()
        path.write_bytes(data[:100] + b'X' + data[101:])
        self.assert_lost()

    def test_registered_block_missing_from_file_is_rejected(self):
        self.add_a()
        self.entry('line-b', MARKER_B, KEYS_B)
        self.assert_lost(); self.assert_lost('ru')

    def test_registered_block_missing_in_one_language_is_rejected(self):
        self.add_a()
        self.entry('line-b', MARKER_B, KEYS_B)
        self.append('en', block(MARKER_B, KEYS_B, 'en'))
        errors = gate.check(self.root)
        self.assertNotIn('parent source lost: ' + gate.LANG_PATHS['en'], errors)
        self.assertIn('parent source lost: ' + gate.LANG_PATHS['ru'], errors)

    def test_block_without_ledger_entry_is_rejected(self):
        self.add_a()
        self.append('en', block(MARKER_B, KEYS_B, 'en'))
        self.assert_lost()

    def test_only_unregistered_block_is_rejected(self):
        self.append('en', block(MARKER_B, KEYS_B, 'en'))
        self.assert_lost()

    def test_duplicated_block_is_rejected(self):
        self.add_a()
        self.append('en', block(MARKER_A, KEYS_A, 'en'))
        self.assert_lost()

    def test_block_redefining_a_base_key_is_rejected(self):
        keys = ['dailyreport_title']
        self.entry('line-o', MARKER_B, keys)
        for lang in gate.LANG_PATHS:
            self.append(lang, block(MARKER_B, keys, lang))
        self.assert_lost(); self.assert_lost('ru')

    def test_blocks_sharing_a_key_are_rejected(self):
        self.add_a()
        self.entry('line-b', MARKER_B, KEYS_A[:1])
        for lang in gate.LANG_PATHS:
            self.append(lang, block(MARKER_B, KEYS_A[:1], lang))
        self.assert_lost()

    def test_ledger_keys_must_match_block_keys(self):
        self.add_a()
        data = json.loads((self.ledger / 'line-a.json').read_text(encoding='utf-8'))
        data['lang_block']['keys'] = KEYS_A[:1]
        (self.ledger / 'line-a.json').write_text(json.dumps(data), encoding='utf-8')
        self.assert_lost()

    def test_two_entries_with_one_marker_are_rejected(self):
        self.add_a()
        self.entry('line-b', MARKER_A, KEYS_A)
        self.assertIn('followup ledger: duplicate lang block marker', gate.check(self.root))

    def test_malformed_entries_are_errors_not_skipped(self):
        cases = {
            'bad-id.json': {'id': 'other', 'decision': 'x', 'files': {'a': 'b'}},
            'no-decision.json': {'id': 'no-decision', 'lang_block': {}},
            'extra-key.json': {'id': 'extra-key', 'decision': 'x', 'files': {}, 'allow': True},
            'bad-hash.json': {'id': 'bad-hash', 'decision': 'x',
                              'lang_block': {'marker': MARKER_A, 'keys': KEYS_A, 'sha256_lf': {'en': 'x', 'ru': 'y'}}},
            'one-lang.json': {'id': 'one-lang', 'decision': 'x',
                              'lang_block': {'marker': MARKER_A, 'keys': KEYS_A, 'sha256_lf': {'en': 'a' * 64}}},
            'lang-as-file.json': {'id': 'lang-as-file', 'decision': 'x',
                                  'files': {gate.LANG_PATHS['en']: 'a' * 64}},
            'multiline-marker.json': {'id': 'multiline-marker', 'decision': 'x',
                                      'lang_block': {'marker': '// a\n// b', 'keys': KEYS_A,
                                                     'sha256_lf': {'en': 'a' * 64, 'ru': 'b' * 64}}},
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                target = self.ledger / name
                target.write_text(json.dumps(data), encoding='utf-8')
                try:
                    self.assertTrue([e for e in gate.check(self.root) if e.startswith('followup ledger: malformed')])
                finally:
                    target.unlink()
        (self.ledger / 'broken.json').write_text('{', encoding='utf-8')
        self.assertIn('followup ledger: unreadable %s/broken.json' % gate.LEDGER_DIR, gate.check(self.root))
        (self.ledger / 'broken.json').unlink()
        (self.ledger / 'notes.txt').write_text('x', encoding='utf-8')
        self.assertIn('followup ledger: unexpected entry %s/notes.txt' % gate.LEDGER_DIR, gate.check(self.root))

    def guarded_plain_path(self):
        return next(row['path'] for row in self.plan['rows']
                    if row['resolution'] == 'select-pr53' and row['path'].endswith('.php')
                    and row['path'] not in gate.LANG_PATHS.values())

    def test_whole_file_entry_binds_exact_bytes(self):
        name = self.guarded_plain_path()
        path = self.root / name
        path.write_bytes(path.read_bytes() + b'\n// reviewed follow-up\n')
        self.assertIn('parent source lost: ' + name, gate.check(self.root))
        (self.ledger / 'line-f.json').write_text(json.dumps(
            {'id': 'line-f', 'decision': 'x', 'files': {name: gate.digest(path)}}), encoding='utf-8')
        self.assertEqual([], gate.check(self.root))
        path.write_bytes(path.read_bytes() + b'// more\n')
        self.assertIn('parent source lost: ' + name, gate.check(self.root))

    def test_path_claimed_by_two_entries_is_rejected(self):
        name = self.guarded_plain_path()
        for stem in ('line-f', 'line-g'):
            (self.ledger / (stem + '.json')).write_text(json.dumps(
                {'id': stem, 'decision': 'x', 'files': {name: gate.digest(self.root / name)}}), encoding='utf-8')
        self.assertIn('followup ledger: path claimed by two entries: ' + name, gate.check(self.root))

    def test_entry_for_an_unguarded_path_is_rejected(self):
        (self.ledger / 'line-f.json').write_text(json.dumps(
            {'id': 'line-f', 'decision': 'x', 'files': {'README.md': 'a' * 64}}), encoding='utf-8')
        self.assertIn('followup ledger: path is not a guarded parent source: README.md', gate.check(self.root))


if __name__ == '__main__':
    unittest.main()
