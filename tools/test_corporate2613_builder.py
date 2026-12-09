"""Negative controls: a source identity is not just a plugin version number."""
import tempfile
import unittest
from pathlib import Path
from build_corporate2613 import check_file_set, digest, verify

class SourceIdentityTest(unittest.TestCase):
    def test_exact_source_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'version.php').write_bytes(b'correct-version')
            self.assertEqual(64, len(verify(root, {'version.php': digest(b'correct-version')})))

    def test_same_version_modified_runtime_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'version.php').write_bytes(b'2613')
            (root / 'acl.php').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                verify(root, {'version.php': digest(b'2613'), 'acl.php': digest(b'original')})

    def test_missing_and_extra_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                verify(root, {'required.php': digest(b'expected')})
            (root / 'unexpected.php').write_bytes(b'extra')
            with self.assertRaises(ValueError):
                verify(root, {})

    def test_only_listed_added_files_are_accepted(self):
        before = {'f%03d.php' % i: digest(b'x') for i in range(830)}
        after = dict(before, **{'new.php': digest(b'n')})
        check_file_set(before, {'files': after, 'added_paths': ['new.php'], 'file_count': 831})
        bad = [
            {'files': after, 'file_count': 831},                                   # not listed
            {'files': after, 'added_paths': ['other.php'], 'file_count': 831},     # wrong name
            {'files': dict(after, **{'x.php': 'y'}), 'added_paths': ['new.php'], 'file_count': 832},
            {'files': {k: v for k, v in after.items() if k != 'f000.php'}, 'added_paths': ['new.php'],
             'file_count': 830},                                                   # base file deleted
            {'files': after, 'added_paths': ['new.php'], 'file_count': 830},       # stale count
        ]
        for manifest in bad:
            with self.assertRaises(ValueError):
                check_file_set(before, manifest)
        with self.assertRaises(ValueError):
            check_file_set(dict(list(before.items())[:829]), {'files': after, 'added_paths': ['new.php'],
                                                               'file_count': 831})

if __name__ == '__main__':
    unittest.main()
