import contextlib
import io
import json
import os
import shutil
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


def card(title, head, handoff_id):
    record = sample_record()
    record.update(title=title, head=head, handoff_id=handoff_id)
    record["assignment"] = {**record["assignment"], "head": head, "handoff_id": handoff_id,
                            "url": f"https://example.org/{handoff_id}"}
    return record


class HandoffTemplateRegressionTest(unittest.TestCase):
    """Runs the CLI from a temporary copy, so the real template and script are never at risk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.tool = root / "tool"
        self.tool.mkdir()
        for name in ("handoff.py", "handoff.html"):
            shutil.copy2(CLI.with_name(name), self.tool / name)
        self.script = self.tool / "handoff.py"
        self.template = self.tool / "handoff.html"
        self.script_bytes = self.script.read_bytes()
        self.template_bytes = self.template.read_bytes()
        self.dir = root
        self.record_a = self.write_record("a.json", card("Карточка A", "b" * 40, "release-a"))
        self.record_b = self.write_record("b.json", card("Карточка B", "c" * 40, "release-b"))

    def tearDown(self):
        self.tmp.cleanup()

    def write_record(self, name, record):
        path = self.dir / name
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        return path

    def run_cli(self, record, output):
        return subprocess.run([sys.executable, "-B", str(self.script), str(record), str(output)],
                              capture_output=True, text=True, encoding="utf-8")

    def assertSourcesUnchanged(self):
        self.assertEqual(self.template_bytes, self.template.read_bytes())
        self.assertEqual(self.script_bytes, self.script.read_bytes())

    def test_template_output_is_refused_and_template_kept(self):
        result = self.run_cli(self.record_a, self.template)
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("overwrite the card template", result.stderr)
        self.assertSourcesUnchanged()

    def test_hard_link_to_template_is_refused_and_template_kept(self):
        alias = self.dir / "template-alias.html"
        try:
            os.link(self.template, alias)
        except OSError as error:
            self.skipTest(f"hard links unavailable: {error}")
        result = self.run_cli(self.record_a, alias)
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("overwrite the card template", result.stderr)
        self.assertSourcesUnchanged()

    def test_script_output_is_refused_and_script_kept(self):
        result = self.run_cli(self.record_a, self.script)
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn("overwrite the handoff script", result.stderr)
        self.assertSourcesUnchanged()

    def test_regeneration_and_next_card_use_the_real_template(self):
        out = self.dir / "card.html"
        first = self.run_cli(self.record_a, out)
        self.assertEqual(0, first.returncode, first.stderr)
        self.assertIn("Карточка A", out.read_text(encoding="utf-8"))

        regenerated = self.run_cli(self.record_b, out)
        self.assertEqual(0, regenerated.returncode, regenerated.stderr)
        html_b = out.read_text(encoding="utf-8")
        self.assertIn("Карточка B", html_b)
        self.assertIn("c" * 40, html_b)
        self.assertNotIn("Карточка A", html_b)

        next_card = self.dir / "card-b.html"
        result = self.run_cli(self.record_b, next_card)
        self.assertEqual(0, result.returncode, result.stderr)
        html_next = next_card.read_text(encoding="utf-8")
        self.assertIn("Карточка B", html_next)
        self.assertNotIn("Карточка A", html_next)
        self.assertNotIn("b" * 40, html_next)
        self.assertSourcesUnchanged()


class HandoffEvidenceNegativeTest(unittest.TestCase):
    """Malformed evidence and duplicated receipts are refused; valid evidence still renders."""

    BAD_URLS = [
        "https://:443/x", "https://example.org:bad/x", "https://bad host/path", "https://example.org:0/x",
        "https://example.org:65536/x", "https://user@example.org/x", "https://user:pw@example.org/x",
        "https://example.org/x\n", "https://exa mple.org/x", "https:///x", "https://ex_ample.org/x",
        "http://example.org/x", "ftp://example.org/x", "", 1234, None,
    ]

    def setUp(self):
        self.record = sample_record()

    def test_malformed_urls_are_refused(self):
        for url in self.BAD_URLS:
            with self.subTest(url=url):
                self.record["result"] = {"head": "b" * 40, "handoff_id": "release",
                                         "label": "Карточка", "url": url}
                with self.assertRaises(ValueError):
                    render(self.record)

    def test_valid_urls_with_port_render(self):
        for url in ("https://example.org/x", "https://example.org:8443/x", "https://sub.example.org/a?b=c"):
            with self.subTest(url=url):
                self.record["result"] = {"head": "b" * 40, "handoff_id": "release",
                                         "label": "Карточка", "url": url}
                self.assertIn(f'href="{url}"', render(self.record))

    def test_receipt_exact_copy_of_assignment_is_refused(self):
        for key in ("ack", "result"):
            with self.subTest(key=key):
                self.record[key] = dict(self.record["assignment"])
                with self.assertRaises(ValueError):
                    render(self.record)
                self.record[key] = None

    def receipt(self, label, url, **extra):
        return {"head": "b" * 40, "handoff_id": "release", "label": label, "url": url, **extra}

    def test_copied_receipt_pair_is_refused_even_with_extra_fields(self):
        ack = self.receipt("ACK", "https://example.org/ack")
        self.record["ack"] = ack
        self.record["result"] = {**ack, "note": "copied"}
        with self.assertRaises(ValueError):
            render(self.record)

    def test_pair_comparison_trims_label_whitespace(self):
        self.record["ack"] = self.receipt("ACK", "https://example.org/ack")
        self.record["result"] = self.receipt("  ACK  ", "https://example.org/ack")
        with self.assertRaises(ValueError):
            render(self.record)

    def test_receipt_repeating_assignment_pair_is_refused(self):
        self.record["ack"] = self.receipt("Источник ", self.record["assignment"]["url"], note="x")
        with self.assertRaises(ValueError):
            render(self.record)

    def test_same_url_with_distinct_labels_and_result_without_ack_are_allowed(self):
        url = "https://example.org/ack"
        self.record["ack"] = self.receipt("ACK", url)
        self.record["result"] = self.receipt("Карточка готова", url)
        self.assertIn('<p class="phase">Результат передан</p>', render(self.record))
        self.record["ack"] = None
        self.assertIn('<p class="phase">Результат передан</p>', render(self.record))

    def test_distinct_events_sharing_a_url_are_allowed(self):
        event = self.record["assignment"]
        self.record["ack"] = {**event, "label": "Квитанция получения"}
        self.record["result"] = {**event, "label": "Карточка готова"}
        html = render(self.record)
        self.assertIn('<p class="phase">Результат передан</p>', html)


class HandoffCliInputErrorTest(unittest.TestCase):
    """Real CLI: malformed evidence gives exit 2, no traceback and no output file."""

    def run_with_result(self, result_url):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            record = sample_record()
            record["result"] = {**record["assignment"], "label": "Карточка", "url": result_url}
            source = directory / "record.json"
            source.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            output = directory / "card.html"
            result = subprocess.run([sys.executable, "-B", str(CLI), str(source), str(output)],
                                    capture_output=True, text=True, encoding="utf-8")
            return result, output.exists()

    def test_numeric_url_is_refused_without_traceback(self):
        result, created = self.run_with_result(1234)
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(created)

    def test_copied_receipt_is_refused_without_traceback_or_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            record = sample_record()
            ack = {"head": record["head"], "handoff_id": "release", "label": "ACK",
                   "url": "https://example.org/ack"}
            record["ack"] = ack
            record["result"] = dict(ack)
            source = directory / "record.json"
            source.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            output = directory / "card.html"
            result = subprocess.run([sys.executable, "-B", str(CLI), str(source), str(output)],
                                    capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(2, result.returncode, result.stderr)
            self.assertIn("repeats", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

    def test_malformed_urls_are_refused_without_traceback(self):
        for url in ("https://bad host/path", "https://:443", "https://example.org:bad/x"):
            with self.subTest(url=url):
                result, created = self.run_with_result(url)
                self.assertEqual(2, result.returncode, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(created)
