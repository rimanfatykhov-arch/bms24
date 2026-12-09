"""Offline process and restart tests for the Timeweb Control ledger."""

from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

from runner import CARD, encoded
from timeweb_ledger import Ledger, LedgerError


REQUEST = b'{"task":"bdo3-synthetic-sum-v1","values":[7,11,19]}'
EVIDENCE = {"status": "REVIEW_READY", "reason": "verified", "result_sha256": "d" * 64}
COST = 25


def identity(run_id="synthetic-run", approval_id="fixture-go"):
    return {"run_id": run_id, "approval_id": approval_id,
            "approval_sha256": sha256(approval_id.encode("ascii")).hexdigest(),
            "workspace": "fixture-workspace", "worker_id": "fixture-worker", "expires_at": 200}


def paths(root):
    return root / "control" / "ledger.sqlite", root / "anchor" / "checkpoint.sqlite"


def fake_send(counter):
    with closing(sqlite3.connect(counter)) as db, db:
        db.execute("INSERT INTO posts DEFAULT VALUES")
    return {"total": 37}


class CrashLedger(Ledger):
    """Exit abruptly at a chosen commit/ack boundary in fixture processes."""

    boundary = ""

    def _append(self, control, anchor, checkpoint, run):
        if self.boundary == "before_sent" and run["state"] == "SENT":
            os._exit(79)
        super()._append(control, anchor, checkpoint, run)
        if self.boundary == "after_reserved" and run["state"] == "STARTING":
            os._exit(79)
        if self.boundary == "after_terminal" and run["state"] == "REVIEW_READY":
            os._exit(79)

    def _advance(self, anchor, checkpoint, next_digest):
        sequence = checkpoint[1]
        if ((self.boundary == "before_sent_cas" and sequence == 1)
                or (self.boundary == "before_terminal_cas" and sequence == 2)):
            os._exit(79)
        super()._advance(anchor, checkpoint, next_digest)
        if self.boundary == "after_sent_cas" and sequence == 1:
            os._exit(79)


def crash_process(root, boundary):
    ledger = CrashLedger(*paths(root), clock=lambda: 150)
    ledger.boundary = boundary
    if boundary == "before_reserve":
        os._exit(79)
    permission = ledger.reserve(identity(), COST)

    def send():
        result = fake_send(root / "counter.sqlite")
        if boundary == "after_post":
            os._exit(79)
        return result

    ledger.dispatch(identity()["run_id"], permission["token"], REQUEST, send)
    ledger.finish(identity()["run_id"], EVIDENCE, stop_confirmed=True)


def contention_process(root):
    ledger = Ledger(*paths(root), clock=lambda: 150)
    try:
        permission = ledger.reserve(identity(), COST)
        if "token" in permission:
            ledger.dispatch(identity()["run_id"], permission["token"], REQUEST,
                            lambda: fake_send(root / "counter.sqlite"))
    except LedgerError as error:
        if error.code == "control_busy":
            return
        raise


class TimewebLedgerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.control, self.anchor = paths(self.root)
        self.counter = self.root / "counter.sqlite"
        self.clock = 150
        self.ledger = self.reopen()
        self.ledger.initialize()
        self.run_id = identity()["run_id"]
        with closing(sqlite3.connect(self.counter)) as db, db:
            db.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY)")

    def reopen(self):
        return Ledger(self.control, self.anchor, clock=lambda: self.clock)

    def posts(self):
        with closing(sqlite3.connect(self.counter)) as db:
            return db.execute("SELECT count(*) FROM posts").fetchone()[0]

    def send(self):
        return fake_send(self.counter)

    def expect_code(self, code, function, *args, **kwargs):
        with self.assertRaises(LedgerError) as error:
            function(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def process(self, expression):
        return subprocess.Popen([sys.executable, "-B", "-c", expression, str(self.root)],
                                cwd=Path(__file__).parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def run_crash(self, boundary):
        with self.process("import sys; from pathlib import Path; "
                          "from test_timeweb_ledger import crash_process; "
                          f"crash_process(Path(sys.argv[1]), {boundary!r})") as child:
            stdout, stderr = child.communicate(timeout=20)
            self.assertEqual((child.returncode, stdout, stderr), (79, b"", b""))

    def test_t14_duplicate_does_not_issue_new_permit_and_receipt_is_stable(self):
        grant = self.ledger.reserve(identity(), COST)
        self.assertEqual(self.ledger.reserve(identity(), COST), {"status": "STARTING"})
        self.assertEqual(self.ledger.dispatch(self.run_id, grant["token"], REQUEST, self.send), {"total": 37})
        self.assertEqual(self.ledger.status(self.run_id)["status"], "RECOVERY_REQUIRED")
        receipt = self.ledger.finish(self.run_id, EVIDENCE, stop_confirmed=True)
        restarted = self.reopen()
        self.assertEqual(restarted.reserve(identity(), COST), receipt)
        self.assertEqual(restarted.finish(self.run_id, EVIDENCE, stop_confirmed=True), receipt)
        self.expect_code("receipt_conflict", restarted.finish, self.run_id,
                         dict(EVIDENCE, result_sha256="e" * 64), stop_confirmed=True)
        self.expect_code("permit_denied", restarted.dispatch, self.run_id, grant["token"], REQUEST, self.send)
        self.assertEqual(self.posts(), 1)

    def test_t14_reused_approval_with_changed_identity_or_budget_is_refused(self):
        self.ledger.reserve(identity(), COST)
        self.expect_code("approval_conflict", self.reopen().reserve, identity(run_id="other"), COST)
        self.expect_code("approval_conflict", self.reopen().reserve, identity(), COST + 1)
        self.expect_code("approval_conflict", self.reopen().reserve, dict(identity(), worker_id="other"), COST)
        self.expect_code("workspace_busy", self.reopen().reserve, identity("other", "other-go"), COST)
        self.assertEqual(self.posts(), 0)

    def test_t15_competing_processes_create_at_most_one_fake_post(self):
        expression = ("import sys; from pathlib import Path; "
                      "from test_timeweb_ledger import contention_process; contention_process(Path(sys.argv[1]))")
        with self.process(expression) as first, self.process(expression) as second:
            for child in (first, second):
                stdout, stderr = child.communicate(timeout=20)
                self.assertEqual((child.returncode, stdout, stderr), (0, b"", b""))
        self.assertEqual(self.posts(), 1)

    def test_t15_competing_dispatches_on_live_permit(self):
        token = self.ledger.reserve(identity(), COST)["token"]
        barrier = Barrier(2, timeout=5)
        outcomes = []

        def dispatch():
            barrier.wait()
            try:
                outcomes.append(self.ledger.dispatch(self.run_id, token, REQUEST, self.send))
            except LedgerError as error:
                outcomes.append(error.code)

        threads = [Thread(target=dispatch), Thread(target=dispatch)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertIn({"total": 37}, outcomes)
        self.assertTrue("control_busy" in outcomes or "permit_denied" in outcomes)
        self.assertEqual(self.posts(), 1)

    def test_t16_crash_before_reservation_reconciles_without_launch(self):
        self.run_crash("before_reserve")
        self.expect_code("unknown_run", self.reopen().status, self.run_id)
        self.assertEqual(self.posts(), 0)

    def test_t16_restart_after_reserve_and_before_sent_never_reissues_permit(self):
        self.run_crash("before_sent")
        reopened = self.reopen()
        self.assertEqual(reopened.status(self.run_id)["status"], "RECOVERY_REQUIRED")
        self.assertNotIn("token", reopened.reserve(identity(), COST))
        self.expect_code("workspace_busy", reopened.reserve, identity("other", "other-go"), COST)
        self.assertEqual(self.posts(), 0)

    def test_t16_crash_after_anchor_reserve_before_permit_export_stays_active(self):
        self.run_crash("after_reserved")
        reopened = self.reopen()
        self.assertEqual(reopened.status(self.run_id)["status"], "RECOVERY_REQUIRED")
        self.assertNotIn("token", reopened.reserve(identity(), COST))
        self.assertEqual(self.posts(), 0)

    def test_t16_crash_after_sent_local_commit_before_anchor_holds(self):
        self.run_crash("before_sent_cas")
        self.expect_code("store_mismatch", self.reopen().reserve, identity(), COST)
        self.expect_code("store_mismatch", self.reopen().status, self.run_id)
        self.assertEqual(self.posts(), 0)

    def test_t16_crash_after_sent_anchor_ack_before_first_post_never_replays(self):
        self.run_crash("after_sent_cas")
        self.assertEqual(self.reopen().reserve(identity(), COST)["status"], "RECOVERY_REQUIRED")
        self.expect_code("workspace_busy", self.reopen().reserve, identity("other", "other-go"), COST)
        self.assertEqual(self.posts(), 0)

    def test_t16_crash_after_terminal_commit_and_before_anchor_holds(self):
        self.run_crash("before_terminal_cas")
        self.expect_code("store_mismatch", self.reopen().status, self.run_id)
        self.expect_code("store_mismatch", self.reopen().reserve, identity(), COST)
        self.assertEqual(self.posts(), 1)

    def test_t16_crash_after_anchored_terminal_before_export_reuses_receipt(self):
        self.run_crash("after_terminal")
        receipt = self.reopen().reserve(identity(), COST)
        self.assertEqual(receipt["status"], "REVIEW_READY")
        self.assertEqual(receipt, self.reopen().status(self.run_id))
        self.assertEqual(self.posts(), 1)

    def test_t17_rollback_control_snapshot_rejects_old_and_new_go(self):
        grant = self.ledger.reserve(identity(), COST)
        old_snapshot = self.control.read_bytes()
        self.ledger.dispatch(self.run_id, grant["token"], REQUEST, self.send)
        self.control.write_bytes(old_snapshot)
        reopened = self.reopen()
        self.expect_code("store_mismatch", reopened.dispatch, self.run_id, grant["token"], REQUEST, self.send)
        self.expect_code("store_mismatch", reopened.reserve, identity(), COST)
        self.expect_code("store_mismatch", reopened.reserve, identity("other", "other-go"), COST)
        self.assertEqual(self.posts(), 1)

    def test_t17_bootstrap_refuses_missing_anchor_and_anchor_inside_snapshot(self):
        invalid = Ledger(self.control, self.control.with_name("anchor.sqlite"))
        self.expect_code("anchor_inside_control_snapshot", invalid.initialize)
        self.ledger.reserve(identity(), COST)
        self.anchor.unlink()
        self.expect_code("already_initialized", self.reopen().initialize)
        self.expect_code("store_missing", self.reopen().reserve, identity(), COST)
        self.assertFalse(self.anchor.exists())
        self.assertEqual(self.posts(), 0)

    def test_t17_cas_conflict_blocks_dispatch(self):
        grant = self.ledger.reserve(identity(), COST)
        with closing(sqlite3.connect(self.anchor)) as db, db:
            db.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON checkpoint BEGIN SELECT RAISE(IGNORE); END")
        self.expect_code("anchor_conflict", self.ledger.dispatch, self.run_id, grant["token"], REQUEST, self.send)
        self.expect_code("store_mismatch", self.reopen().reserve, identity(), COST)
        self.assertEqual(self.posts(), 0)

    def test_t17_repeat_cas_cannot_reuse_successful_ack(self):
        with closing(sqlite3.connect(self.anchor)) as db:
            old = db.execute("SELECT epoch,sequence,digest FROM checkpoint").fetchone()
        self.ledger.reserve(identity(), COST)
        with closing(sqlite3.connect(self.anchor)) as db:
            new = db.execute("SELECT digest FROM checkpoint").fetchone()[0]
            self.expect_code("anchor_conflict", self.ledger._advance, db, old, new)
        self.assertNotIn("token", self.reopen().reserve(identity(), COST))
        self.assertEqual(self.posts(), 0)

    def test_t17_wrong_epoch_and_corrupt_control_fail_closed(self):
        grant = self.ledger.reserve(identity(), COST)
        with closing(sqlite3.connect(self.anchor)) as db, db:
            db.execute("UPDATE checkpoint SET epoch='unexpected-epoch'")
        self.expect_code("store_mismatch", self.ledger.dispatch, self.run_id, grant["token"], REQUEST, self.send)
        self.control.write_bytes(b"not a SQLite store")
        self.expect_code("store_unavailable", self.reopen().status, self.run_id)
        self.assertEqual(self.posts(), 0)

    def test_t24_crash_after_actual_fake_post_is_ambiguous_without_replay(self):
        self.run_crash("after_post")
        restarted = self.reopen()
        self.assertNotIn("token", restarted.reserve(identity(), COST))
        self.assertEqual(restarted.status(self.run_id)["status"], "RECOVERY_REQUIRED")
        self.assertEqual(restarted.finish(self.run_id, EVIDENCE, stop_confirmed=True)["status"], "RECOVERY_REQUIRED")
        self.expect_code("workspace_busy", restarted.reserve, identity("other", "other-go"), COST)
        self.assertEqual(self.posts(), 1)

    def test_t24_failed_callback_and_receipt_hide_raw_payload_and_credentials(self):
        token = self.ledger.reserve(identity(), COST)["token"]
        marker = "fixture-provider-secret-not-for-logs"

        def bad_send():
            self.send()
            raise RuntimeError(marker)

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.expect_code("dispatch_failed", self.ledger.dispatch, self.run_id, token, REQUEST, bad_send)
            receipt = self.ledger.finish(self.run_id, {"status": "FAILED", "reason": marker, "stdout": marker},
                                         stop_confirmed=False)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertEqual(receipt["status"], "RECOVERY_REQUIRED")
        for private in (marker.encode(), token.encode(), REQUEST, identity()["workspace"].encode()):
            self.assertNotIn(private, self.control.read_bytes())
            self.assertNotIn(private, self.anchor.read_bytes())
        self.assertNotIn("workspace", receipt)
        self.assertEqual(self.posts(), 1)

    def test_t01_sanitized_pilot_evidence_survives_restart(self):
        token = self.ledger.reserve(identity(), COST)["token"]
        self.ledger.dispatch(self.run_id, token, REQUEST, self.send)
        result = {"task": CARD["task"], "total": 37}
        evidence = dict(EVIDENCE, result=result, result_sha256=sha256(encoded(result)).hexdigest(),
                        registry_commit="a" * 40, registry_record_sha256="e" * 64,
                        requested_model_id="fixture/mock-v1", session_id="thread-fixture")
        evidence["provider"] = {"requested_model_id": "fixture/mock-v1", "actual_model_id": "mock-v1",
                                "provider_request_id": "request-fixture", "response_id": "response-fixture",
                                "reserved_cost": COST, "estimated_cost": 4, "actual_cost": "UNKNOWN",
                                "raw_reply": token,
                                "usage": {"input_tokens": 9, "output_tokens": 5, "total_tokens": 14,
                                          "cached_tokens": 0, "reasoning_tokens": 2, "private": token}}
        evidence["raw_stdout"] = token
        malformed = dict(evidence, provider=dict(evidence["provider"], actual_cost=4))
        self.expect_code("invalid_evidence", self.ledger.finish, self.run_id, malformed, stop_confirmed=True)
        receipt = self.ledger.finish(self.run_id, evidence, stop_confirmed=True)
        self.assertEqual(receipt, self.reopen().status(self.run_id))
        self.assertEqual(receipt["provider"]["actual_model_id"], "mock-v1")
        self.assertEqual(receipt["provider"]["usage"]["reasoning_tokens"], 2)
        self.assertEqual(receipt["result"], result)
        self.assertNotIn(token, str(receipt))
        self.assertNotIn(token.encode(), self.control.read_bytes())
        self.assertEqual(self.posts(), 1)

    def test_t02_deadline_expires_after_sent_anchor_before_first_byte(self):
        token = self.ledger.reserve(identity(), COST)["token"]
        original = self.ledger._advance

        def advance(*args):
            original(*args)
            self.clock = 200

        with patch.object(self.ledger, "_advance", side_effect=advance):
            self.expect_code("deadline_expired", self.ledger.dispatch, self.run_id, token, REQUEST, self.send)
        self.assertEqual(self.reopen().status(self.run_id)["status"], "RECOVERY_REQUIRED")
        self.assertEqual(self.posts(), 0)

    def test_t07_no_valid_permit_without_same_live_reservation(self):
        token = self.ledger.reserve(identity(), COST)["token"]
        self.expect_code("permit_denied", self.ledger.dispatch, self.run_id, "wrong-token", REQUEST, self.send)
        self.expect_code("permit_denied", self.reopen().dispatch, self.run_id, token, REQUEST, self.send)
        self.assertEqual(self.posts(), 0)


if __name__ == "__main__":
    unittest.main()
