import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import handoff
from handoff import render

CLI = Path(__file__).with_name("handoff.py")


def sample_record():
    head = "b" * 40
    event = {"head": head, "handoff_id": "release", "label": "Источник",
             "url": "https://example.org/assignment"}
    return {
        "title": "Проверка", "branch": "test", "head": head, "handoff_id": "release",
        "executor": "Автор", "observed_at": "2026-12-11T00:00:00+03:00",
        "assignment": event, "ack": None, "result": None, "prior_acceptance": None,
        "next_action": "Подготовить карточку", "owner_decision": "После проверки",
    }


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.head = "b" * 40
        self.event = {"head": self.head, "handoff_id": "release", "label": "Источник",
                      "url": "https://example.org/assignment"}
        self.record = {
            "title": "Проверка", "branch": "test", "head": self.head, "handoff_id": "release",
            "executor": "Автор", "observed_at": "2026-12-11T00:00:00+03:00",
            "assignment": self.event, "ack": None, "result": None, "prior_acceptance": None,
            "next_action": "Подготовить карточку", "owner_decision": "После проверки"
        }

    def test_registration_is_not_ack(self):
        self.assertIn("Ожидаем подтверждение", render(self.record))
        self.record["ack"] = {**self.event, "label": "Квитанция получения"}
        self.assertIn('<p class="phase">В работе</p>', render(self.record))

    def test_result_without_separate_ack(self):
        self.record["result"] = {**self.event, "label": "Карточка готова"}
        html = render(self.record)
        self.assertIn('<p class="phase">Результат передан</p>', html)
        self.assertIn("Подтверждение ожидается", html)

    def test_different_handoff_or_head(self):
        for change in ({"head": "a" * 40}, {"handoff_id": "old-review"}):
            with self.subTest(change=change):
                self.record["ack"] = {**self.event, **change}
                with self.assertRaises(ValueError):
                    render(self.record)

    def test_previous_acceptance_is_scoped_to_commit(self):
        self.record["prior_acceptance"] = {**self.event, "head": "a" * 40, "label": "Старая приёмка"}
        self.assertNotIn("Старая приёмка", render(self.record))


class HandoffCliOverwriteTest(unittest.TestCase):
    """Real CLI runs on temporary files: the input record must never be overwritten."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.record = self.dir / "record.json"
        self.payload = json.dumps(sample_record(), ensure_ascii=False).encode("utf-8")
        self.record.write_bytes(self.payload)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, record, output):
        return subprocess.run([sys.executable, "-B", str(CLI), str(record), str(output)],
                              capture_output=True, text=True, encoding="utf-8")

    def assertRefused(self, result, expected="overwrite"):
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn(expected, result.stderr + result.stdout)
        self.assertEqual(self.payload, self.record.read_bytes())

    def test_same_path_is_refused_and_record_unchanged(self):
        self.assertRefused(self.run_cli(self.record, self.record))

    def test_hard_link_is_refused_and_record_unchanged(self):
        alias = self.dir / "alias.json"
        try:
            os.link(self.record, alias)
        except OSError as error:
            self.skipTest(f"hard links unavailable: {error}")
        self.assertRefused(self.run_cli(self.record, alias))
        self.assertEqual(self.payload, alias.read_bytes())

    def test_symlink_output_is_refused_and_record_unchanged(self):
        alias = self.dir / "alias-link.json"
        try:
            os.symlink(self.record, alias)
        except OSError as error:
            self.skipTest(f"symbolic links unavailable: {error}")
        self.assertRefused(self.run_cli(self.record, alias), expected="symbolic link")

    def test_record_reached_through_symlink_is_refused(self):
        link = self.dir / "record-link.json"
        try:
            os.symlink(self.record, link)
        except OSError as error:
            self.skipTest(f"symbolic links unavailable: {error}")
        self.assertRefused(self.run_cli(link, self.record))

    def test_distinct_files_render_html_and_keep_json(self):
        output = self.dir / "card.html"
        result = self.run_cli(self.record, output)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("<!doctype html>", output.read_text(encoding="utf-8").lower())
        self.assertEqual(self.payload, self.record.read_bytes())


class HandoffSymlinkGuardWithoutPrivilegeTest(unittest.TestCase):
    """Runs without symlink rights: Path.is_symlink is simulated for the output path only."""

    def test_symlink_output_is_refused_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            record = directory / "record.json"
            payload = json.dumps(sample_record(), ensure_ascii=False).encode("utf-8")
            record.write_bytes(payload)
            output = directory / "card.html"
            real_is_symlink = Path.is_symlink

            def simulated_is_symlink(path):
                return path == output or real_is_symlink(path)

            stderr = io.StringIO()
            with mock.patch.object(Path, "is_symlink", simulated_is_symlink), \
                    mock.patch.object(sys, "argv", ["handoff.py", str(record), str(output)]), \
                    contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as caught:
                    handoff.main()
            self.assertEqual(2, caught.exception.code)
            self.assertIn("symbolic link", stderr.getvalue())
            self.assertFalse(output.exists())
            self.assertEqual(payload, record.read_bytes())
