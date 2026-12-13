"""Exact hash exceptions must not become path exemptions."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('preservation', ROOT / 'tools/check_pr53_pr56_integration.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


FOLLOWUPS = ['docs/reconcile/task-open-source-preservation.json',
             'docs/reconcile/daily-summary-after110-source-preservation.json',
             'docs/reconcile/communication-center-cleanup-source-preservation.json',
             'docs/reconcile/daily-reports-r0-source-preservation.json',
             'docs/reconcile/daily-reports-r1-source-preservation.json',
             'docs/reconcile/daily-reports-r2-source-preservation.json',
             'docs/reconcile/communication-center-e2-source-preservation.json',
             'docs/reconcile/communication-center-ux1-source-preservation.json',
             'docs/reconcile/communication-center-145-source-preservation.json',
             'docs/reconcile/daily-reports-adr0010-source-preservation.json',
             'docs/reconcile/day-feed-report-draft-source-preservation.json',
             'docs/reconcile/topbar-notification-bell-source-preservation.json',
             'docs/reconcile/adaptive-navigation-source-preservation.json',
             'docs/reconcile/day-feed-added-earlier-source-preservation.json',
             'docs/reconcile/daily-reports-r4-source-preservation.json',
             'docs/reconcile/daily-reports-summary-source-preservation.json',
             'docs/reconcile/daily-reports-r3-source-preservation.json',
             'docs/reconcile/information-centre-divisions-source-preservation.json',
             'docs/reconcile/office-workspace-doc-w2-source-preservation.json',
             'docs/reconcile/daily-reports-r5a-source-preservation.json',
             'docs/reconcile/terminology-cascade-std-source-preservation.json',
             'docs/reconcile/finance-workspace-fin-w2-source-preservation.json',
             'docs/reconcile/daily-reports-r5b-source-preservation.json',
             'docs/reconcile/daily-reports-r5c-source-preservation.json']


class SourcePreservationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        planpath = Path('docs/reconcile/pr53-pr56-conflict-map.json')
        self.plan = json.loads((ROOT / planpath).read_text(encoding='utf-8'))
        paths = {row['path'] for row in self.plan['rows']}
        paths.update(self.plan['unchanged_schema_hashes'])
        paths.update([str(planpath), 'docs/reconcile/PR53_RELEASE_NOTES_0902_HISTORICAL.md',
            'local/kbacompany/db/upgrade.php', 'tools/tests/moodle_acceptance.php'])
        ledger = ROOT / gate.LEDGER_DIR
        if ledger.is_dir():
            paths.update(p.relative_to(ROOT).as_posix() for p in ledger.iterdir() if p.is_file())
        for name in paths:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        evidence = json.loads((ROOT / 'docs/reconcile/pr102-source-preservation.json').read_text(encoding='utf-8'))
        self.assertEqual(5, len(evidence['files']))
        # Later exact follow-ups must chain from the previous reviewed content (before == earlier after).
        latest = {row['path']: dict(row) for row in evidence['files']}
        for name in FOLLOWUPS:
            later = json.loads((ROOT / name).read_text(encoding='utf-8'))
            for row in later['files']:
                self.assertIn(row['path'], latest, 'follow-up must extend an already reviewed path')
                self.assertEqual(latest[row['path']]['after_sha256_lf'], row['before_sha256_lf'], row['path'])
                latest[row['path']] = dict(row)
        self.reviewed = list(latest.values())
        self.assertEqual([], gate.check(self.root), 'exact candidate must first pass')

    def reviewed_digest(self, name):
        """Whole-file digest; for a language file, the digest of its frozen prefix before the ledger blocks."""
        lang = {path: lang for lang, path in gate.LANG_PATHS.items()}.get(name)
        if lang is None:
            return gate.digest(self.root / name)
        errors = []
        base = gate.lang_base(self.root, lang, gate.load_followups(self.root, errors), errors)
        self.assertEqual([], errors)
        return hashlib.sha256(base).hexdigest()

    def assert_mutation_blocked(self, name, prefix):
        path = self.root / name
        original = path.read_bytes()
        try:
            path.write_bytes(original + b'\n/* deliberately unexpected source mutation */\n')
            self.assertIn(prefix + name, gate.check(self.root))
        finally:
            path.write_bytes(original)

    def test_exact_review_evidence_matches_candidate(self):
        for row in self.reviewed:
            with self.subTest(path=row['path']):
                self.assertEqual(row['after_sha256_lf'], self.reviewed_digest(row['path']))

    def test_every_reviewed_path_still_rejects_unreviewed_changes(self):
        for row in self.reviewed:
            with self.subTest(path=row['path']):
                self.assert_mutation_blocked(row['path'], 'parent source lost: ')

    def test_unrelated_parent_source_is_still_protected(self):
        reviewed = {row['path'] for row in self.reviewed}
        name = next(row['path'] for row in self.plan['rows']
            if row['resolution'] == 'select-pr53' and row['path'] not in reviewed
            and row['path'].endswith('.php'))
        self.assert_mutation_blocked(name, 'parent source lost: ')

    def test_shared_schema_is_still_protected(self):
        name = next(iter(self.plan['unchanged_schema_hashes']))
        self.assert_mutation_blocked(name, 'shared schema/helper changed: ')


if __name__ == '__main__':
    unittest.main()
