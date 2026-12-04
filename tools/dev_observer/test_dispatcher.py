"""AD-S1 dispatcher offline acceptance: NS-01..37, E2E-01..07, review notes O1-O3.

Temporary directories, scripted clocks and FakeTransport only. While these tests run an audit hook refuses
socket use and process launch; the single exception is the NS-33k child started from this file.
"""
import ast
from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import dispatcher as D  # noqa: E402
from policy import timestamp  # noqa: E402
from runner import encoded  # noqa: E402
from scheduler import build_plan  # noqa: E402
from timeweb_ledger import Ledger, LedgerError  # noqa: E402

FIXTURE = json.loads((HERE / "dispatch_fixture.json").read_text(encoding="utf-8"))
E2E = FIXTURE["e2e"]
NOW = D._epoch(FIXTURE["now"])
GUARD = {"active": False, "allowed": None}


def _audit(event, args):
    if not GUARD["active"]:
        return
    allowed = GUARD["allowed"]
    if event == "subprocess.Popen" and allowed is not None and (
            args[1] == allowed or args[1] == subprocess.list2cmdline(allowed)):  # Windows audits the joined line
        return
    if (event.startswith(("socket.", "os.exec", "os.spawn")) or event in (
            "subprocess.Popen", "os.system", "os.posix_spawn", "os.fork", "os.startfile")):
        raise RuntimeError("audit_blocked:" + event)


sys.addaudithook(_audit)


class SimulatedCrash(BaseException):
    """Process death inside one process: neither Ledger.dispatch nor deliver catches it."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Clock:
    def __init__(self, now=NOW, steps=()):
        self.now, self.steps = now, list(steps)

    def __call__(self):
        if self.steps:
            self.now = self.steps.pop(0)
        return self.now


def pin_for(dtr, approval):
    a = dtr["authorization"]
    return {"schema_version": 1, "method": "operator_pin", "decision_ref": a["decision_ref"],
            "approved_at": a["approved_at"], "task_id": dtr["task_id"], "revision": dtr["revision"],
            "approved_digest": a["approved_digest"], "executor": dtr["assignment"]["executor"],
            "reviewer": dtr["acceptance"]["reviewer"], "not_before": dtr["limits"]["not_before"],
            "expires_at": dtr["limits"]["expires_at"], "max_attempts": 1, "cost_limit_rub": 0,
            "approval_id": approval, "request_sha256": sha(D.render_request(dtr))}


def make(approval="go-test-1", base=None, **fields):
    dtr = copy.deepcopy(base or E2E["dtr"])
    dtr.update(copy.deepcopy(fields))
    dtr["authorization"]["approved_digest"] = D.dtr_digest(dtr)
    return dtr, pin_for(dtr, approval)


def reply_for(dtr, run_id):
    result = dict(E2E["result"], task_id=dtr["task_id"], revision=dtr["revision"], run_id=run_id)
    return {"result": result, "result_sha256": sha(encoded(result))}


class Env:
    def __init__(self, root, *, ledger_clock=None):
        self.root, self.clock = Path(root), Clock()
        self.ledger_clock = ledger_clock or self.clock
        self.paths = [self.root / "control" / "ledger.sqlite3", self.root / "anchor" / "ledger-anchor.sqlite3",
                      self.root / "store" / "dispatch.sqlite3", self.root / "store-anchor" / "dispatch-anchor.sqlite3"]
        self.calls = self.root / "transport_calls.jsonl"
        self.restart()
        self.ledger.initialize()
        self.store.initialize()

    def restart(self, store_clock=None):
        self.ledger = Ledger(self.paths[0], self.paths[1], clock=self.ledger_clock)
        self.store = self.store_with(store_clock or self.clock)

    def store_with(self, clock, timeout=5.0):
        return D.ClaimStore(self.paths[2], self.paths[3], clock=clock, timeout=timeout)

    def transport(self, reply=None, **hooks):
        return D.FakeTransport(self.calls, reply, **hooks)

    def ncalls(self):
        return len(D.FakeTransport(self.calls).calls())

    def transitions(self):
        with closing(sqlite3.connect(str(self.paths[0]))) as db:
            return [json.loads(p) for (p,) in db.execute("SELECT payload FROM transitions ORDER BY sequence")]

    def sent(self):
        return sum(1 for row in self.transitions() if row["state"] == "SENT")

    def deliver(self, dtr, pin, claim, transport=None, *, store=None, ledger=None):
        transport = transport or self.transport(reply_for(dtr, claim["run_id"]))
        return D.deliver(store or self.store, claim, dtr, pin, ledger or self.ledger, transport, clock=self.clock)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ad-s1-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        GUARD["active"] = True
        self.addCleanup(GUARD.update, {"active": False, "allowed": None})
        self.env = Env(self.root / "a")
        self.dtr, self.pin = copy.deepcopy(E2E["dtr"]), copy.deepcopy(E2E["pin"])

    def claim(self, dtr=None, slot=None, env=None):
        return (env or self.env).store.claim(dtr or self.dtr, slot or E2E["slot"])

    def blocked(self, code, fn, *args):
        with self.assertRaises(D.Blocked) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code)

    def crash_after_transport(self, env, dtr, pin, claim, before=False):
        def crash(_):
            raise SimulatedCrash()
        hook = {"before": crash} if before else {"after": crash}
        with self.assertRaises(SimulatedCrash):
            env.deliver(dtr, pin, claim, env.transport(**hook))
        env.restart()

    def e2e_inputs(self, claim, result, result_sha256, at):
        dtr, pin = self.dtr, self.pin
        acks = [{"body": D.render_ack(claim["run_id"], "ack"), "author": E2E["ack"]["author"],
                 "comment_id": E2E["ack"]["comment_id"], "at": at + E2E["ack"]["after"]},
                {"body": D.render_ack(claim["run_id"], "review_ack"), "author": E2E["review_ack"]["author"],
                 "comment_id": E2E["review_ack"]["comment_id"], "at": at + E2E["review_ack"]["after"]}]
        ci = {k: copy.deepcopy(v) for k, v in E2E["ci"].items() if k != "after"}
        ci.update(head_sha=result["head_sha"], at=at + E2E["ci"]["after"])
        keys = {"task_id": dtr["task_id"], "revision": dtr["revision"], "digest": pin["approved_digest"],
                "run_id": claim["run_id"], "request_sha256": pin["request_sha256"],
                "result_sha256": result_sha256, "head_sha": result["head_sha"],
                "tree_sha": result["tree_sha"], "diff_sha256": result["diff_sha256"],
                "ci_run_id": ci["ci_run_id"], "reviewer": dtr["acceptance"]["reviewer"]}
        verdict = {"verdict": "PASS", "author": E2E["verdict"]["author"], "at": at + E2E["verdict"]["after"],
                   "keys": keys}
        return result, acks, ci, verdict

    def delivered(self):
        claim = self.claim()
        outcome = self.env.deliver(self.dtr, self.pin, claim)
        self.assertEqual((outcome["state"], outcome["delivered"]), ("REVIEW", True))
        return claim, outcome


class LoadAndPlan(Base):
    def test_ns01_valid_dtr_pin_ready_and_one_recommendation(self):
        dtr = D.load_dtr(json.dumps(FIXTURE["dtr"]).encode("utf-8"))
        self.assertEqual(D.verify_pin(dtr, FIXTURE["pin"])["state"], "READY")
        self.assertEqual(D.reduce(dtr, None, None, None, None, None, None), ("READY", "pinned"))
        queue, blocked, journal = D.compile_queue([dtr], FIXTURE["snapshot"]["main"])
        self.assertEqual((queue, blocked, journal), (FIXTURE["queue"], [], []))
        plan = build_plan(FIXTURE["snapshot"], queue, timestamp(FIXTURE["as_of"]))
        self.assertEqual(sha(encoded(plan)), FIXTURE["golden_plan_sha256"])
        self.assertEqual([(r["kind"], r["action"], r["actor"]) for r in plan["recommendations"]],
                         [("issue", "continue_work", "Codex")])

    def test_ns02_any_changed_byte_after_pin(self):
        for path, value in ((("title",), "Changed"), (("priority",), 6), (("exact_ref", "head"), "1" * 40),
                            (("authorization", "approved_at"), "2026-12-03T05:51:00Z")):
            dtr = copy.deepcopy(self.dtr)
            target = dtr
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            self.blocked("pin_mismatch", D.verify_pin, dtr, self.pin)
        self.blocked("pin_mismatch", D.verify_pin, self.dtr, dict(self.pin, approved_digest="e" * 64))

    def test_ns03_owner_signature_rejected(self):
        dtr = copy.deepcopy(self.dtr)
        dtr["authorization"]["method"] = "owner_signature"
        self.blocked("unsupported_authorization", D.verify_pin, dtr, self.pin)

    def test_ns04_comment_or_ack_text_is_not_an_assignment(self):
        ack = D.render_ack("ad-0123", "ack")
        self.blocked("not_a_dtr", D.load_dtr, ack.encode("utf-8"))
        self.blocked("invalid_dtr", D.load_dtr, json.dumps({"body": ack, "author": "Claude"}).encode("utf-8"))
        self.blocked("invalid_dtr", self.env.store.claim, {"body": ack}, E2E["slot"])
        self.assertEqual(self.env.store.snapshot()["claims"], {})

    def test_ns05_mixed_docs_to_synthetic_chain(self):
        docs, _ = make(task_id="DOC-01", kind="docs", action="owner_decision", runner_card=None, number=None)
        syn, _ = make(task_id="SYN-03", dependencies=["DOC-01"])
        queue, blocked, journal = D.compile_queue([docs, syn], FIXTURE["snapshot"]["main"])
        self.assertEqual(queue["tasks"], [])
        self.assertEqual({b["task_id"]: b["reason"] for b in blocked},
                         {"DOC-01": "unsupported_task", "SYN-03": "dependency_unmapped"})
        self.assertEqual(journal, [{"edge": ["SYN-03", "DOC-01"], "reason": "dependency_unmapped"}])

    def test_ns06_dependency_cycle_blocks_component(self):
        a, _ = make(task_id="SYN-03", dependencies=["SYN-04"])
        b, _ = make(task_id="SYN-04", dependencies=["SYN-03"])
        c, _ = make(task_id="SYN-05", dependencies=["SYN-04"])
        queue, blocked, _ = D.compile_queue([a, b, c, FIXTURE["dtr"]], FIXTURE["snapshot"]["main"])
        self.assertEqual({x["task_id"]: x["reason"] for x in blocked}, dict.fromkeys(
            ("SYN-03", "SYN-04", "SYN-05"), "dependency_cycle"))
        self.assertEqual([t["number"] for t in queue["tasks"]], [FIXTURE["dtr"]["number"]])

    def test_ns19_reviewer_equal_to_executor_refused_at_load(self):
        dtr, _ = make()
        dtr["acceptance"]["reviewer"] = dtr["assignment"]["executor"]
        self.blocked("invalid_dtr", D.validate_dtr, dtr)

    def test_ns20_no_network_process_or_token_access(self):
        tree = ast.parse((HERE / "dispatcher.py").read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                roots.add((node.module or "").split(".")[0])
        self.assertFalse(roots & {"socket", "http", "urllib", "ssl", "subprocess", "requests", "os", "asyncio"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"environ", "getenv", "system", "Popen", "urlopen", "create_connection"})
        text = (HERE / "dispatcher.py").read_text(encoding="utf-8")
        for needle in ("GITHUB_TOKEN", "_KEY", "Authorization:"):
            self.assertNotIn(needle, text)
        import socket
        with self.assertRaises(RuntimeError):
            socket.socket()
        with self.assertRaises(RuntimeError):
            subprocess.Popen([sys.executable, "-c", "pass"])

    def test_ns22_render_ack_is_deterministic(self):
        first, second = D.render_ack("ad-abc", "ack"), D.render_ack("ad-abc", "ack")
        self.assertEqual(first, second)
        self.assertIn("<!-- bdo-ad:ad-abc:ack -->", first)

    def test_ns23_attempts_cost_and_gate_rejected_at_load(self):
        for section, key, value in (("limits", "max_attempts", 2), ("limits", "cost_limit_rub", 1),
                                    (None, "gate", "merge"), (None, "gate", "deploy")):
            dtr = copy.deepcopy(self.dtr)
            (dtr[section] if section else dtr)[key] = value
            self.blocked("invalid_dtr", D.load_dtr, json.dumps(dtr).encode("utf-8"))

    def test_ns30_request_bytes_must_match_pin(self):
        claim = self.claim()
        outcome = self.env.deliver(self.dtr, dict(self.pin, request_sha256="0" * 64), claim)
        self.assertEqual(outcome["state"] + ":" + outcome["reason"], "BLOCKED:request_mismatch")
        with mock.patch.object(D, "REQUEST_SCHEMA", "bdo-ad-request-v2"):
            self.blocked("request_mismatch", D.verify_pin, self.dtr, self.pin)
        self.assertEqual((self.env.transitions(), self.env.ncalls()), ([], 0))


class Claims(Base):
    def test_ns07_second_claim_on_task_revision_branch_or_slot(self):
        self.claim()
        other_branch, _ = make(branch="bdo/other")
        other_task, _ = make(task_id="SYN-09")
        free, _ = make(task_id="SYN-09", branch="bdo/other")
        self.blocked("claimed", self.env.store.claim, other_branch, "slot-2")
        self.blocked("claimed", self.env.store.claim, other_task, "slot-2")
        self.blocked("claimed", self.env.store.claim, free, E2E["slot"])
        self.assertEqual(self.env.store.claim(free, "slot-2")["state"], "CLAIMED")

    def test_ns24_identical_claim_is_idempotent(self):
        first = self.claim()
        events = len(self.env.store.snapshot()["events"])
        self.assertEqual(self.claim(), first)
        self.assertEqual(len(self.env.store.snapshot()["events"]), events)

    def test_ns08_heartbeat_old_fence_or_after_expiry(self):
        claim = self.claim()
        self.blocked("fence_mismatch", self.env.store.heartbeat, claim["run_id"], claim["fence"] + 1)
        self.env.clock.now = claim["lease_expires_at"]
        self.blocked("lease_expired", self.env.store.heartbeat, claim["run_id"], claim["fence"])
        lease = self.env.store.snapshot()["claims"][claim["run_id"]]["lease_expires_at"]
        self.assertEqual(lease, claim["lease_expires_at"])

    def test_ns09_ns25_expired_lease_blocks_before_ledger(self):
        claim = self.claim()
        for now in (claim["lease_expires_at"] - D.MARGIN + 1, claim["lease_expires_at"] + 60):
            self.env.clock.now = now
            outcome = self.env.deliver(self.dtr, self.pin, claim)
            self.assertEqual((outcome["state"], outcome["reason"]), ("BLOCKED", "lease_expired"))
        self.assertEqual((self.env.transitions(), self.env.ncalls()), ([], 0))

    def test_ns10_ns11_ns21a_stop_and_quota_flags(self):
        claim = self.claim()
        self.env.store.set_stop("SYN-77")
        for scope, reason in (("quota", "quota"), ("global", "stopped")):
            env = Env(self.root / scope)
            env_claim = self.claim(env=env)
            env.store.set_stop(scope)
            outcome = env.deliver(self.dtr, self.pin, env_claim)
            self.assertEqual((outcome["state"], outcome["reason"], env.transitions(), env.ncalls()),
                             ("BLOCKED", reason, [], 0))
        self.assertEqual(self.env.deliver(self.dtr, self.pin, claim)["state"], "REVIEW")

    def test_ns12_stop_during_send_waits_for_step5(self):
        attempts = []

        def try_stop(_):
            try:
                self.env.store_with(self.env.clock, timeout=0).set_stop("global")
                attempts.append("applied")
            except D.Blocked as error:
                attempts.append(error.code)
        claim = self.claim()
        rep = reply_for(self.dtr, claim["run_id"])
        outcome = self.env.deliver(self.dtr, self.pin, claim, self.env.transport(rep, after=try_stop))
        self.assertEqual((attempts, outcome["state"], self.env.ncalls()), (["store_busy"], "REVIEW", 1))
        self.env.store.set_stop("global")
        snap = self.env.store.snapshot()
        kinds = [e["event"] for e in snap["events"]]
        self.assertLess(kinds.index("delivered"), kinds.index("stop"))
        self.assertEqual(snap["claims"][claim["run_id"]]["state"], "CLAIMED")

    def test_ns26_pin_window(self):
        expires = D._epoch(self.pin["expires_at"])
        for claim_at, deliver_at in ((D._epoch(self.pin["not_before"]) - 30,) * 2, (expires - 10, expires + 1)):
            env = Env(self.root / str(int(claim_at)))
            env.clock.now = claim_at
            claim = self.claim(env=env)
            env.clock.now = deliver_at
            outcome = env.deliver(self.dtr, self.pin, claim)
            self.assertEqual((outcome["reason"], env.transitions(), env.ncalls()), ("window", [], 0))


class Delivery(Base):
    def test_ns13_ns21b_transport_failure_is_uncertain_without_retry(self):
        cases = ((RuntimeError("boom"), None), (TimeoutError("slow"), None),
                 ({"provider_error_code": "PROVIDER_RATE_LIMIT"}, "PROVIDER_RATE_LIMIT"))
        for index, (reply, code) in enumerate(cases):
            env = Env(self.root / str(index))
            claim = self.claim(env=env)
            outcome = env.deliver(self.dtr, self.pin, claim, env.transport(reply))
            self.assertEqual((outcome["state"], outcome["ledger"]["status"], outcome["ledger"]["reason"]),
                             ("UNCERTAIN", "RECOVERY_REQUIRED", "dispatch_outcome_unknown"))
            self.assertEqual(outcome["ledger"].get("provider_error_code"), code)
            again = env.deliver(self.dtr, self.pin, claim)
            self.assertEqual((again["delivered"], again["state"], env.ncalls(), env.sent()), (False, "UNCERTAIN", 1, 1))
            self.assertEqual(env.store.snapshot()["claims"][claim["run_id"]]["state"], "CLAIMED")

    def test_ns14_restart_between_reserve_and_dispatch(self):
        class CrashBeforeDispatch(Ledger):
            def dispatch(self, *args, **kwargs):
                raise SimulatedCrash()
        claim = self.claim()
        crashing = CrashBeforeDispatch(self.env.paths[0], self.env.paths[1], clock=self.env.clock)
        with self.assertRaises(SimulatedCrash):
            self.env.deliver(self.dtr, self.pin, claim, ledger=crashing)
        self.env.restart()
        report = D.reconcile(self.env.store, self.env.ledger)
        self.assertEqual([(r["state"], r["reason"]) for r in report["runs"]], [("UNCERTAIN", "start_outcome_unknown")])
        self.assertEqual(self.env.deliver(self.dtr, self.pin, claim)["delivered"], False)
        self.assertEqual((len(self.env.transitions()), self.env.sent(), self.env.ncalls()), (1, 0, 0))

    def test_ns15_rollback_of_claim_store_or_ledger_closes_issue(self):
        claim = self.claim()
        saved = self.env.paths[2].read_bytes()
        self.env.store.set_stop("SYN-77")
        self.env.paths[2].write_bytes(saved)
        self.blocked("store_mismatch", self.env.store.snapshot)
        self.assertEqual(self.env.deliver(self.dtr, self.pin, claim)["reason"], "store_mismatch")
        self.assertEqual(D.reconcile(self.env.store, self.env.ledger)["closed"], "store_mismatch")
        self.assertEqual(self.env.transitions(), [])
        env = Env(self.root / "ledger")
        first, waiting = self.claim(env=env), make(task_id="SYN-09", branch="bdo/other")
        waiting_claim = self.claim(waiting[0], "slot-2", env=env)
        saved = env.paths[0].read_bytes()
        env.deliver(self.dtr, self.pin, first)
        env.paths[0].write_bytes(saved)
        env.restart()
        self.assertEqual(D.reconcile(env.store, env.ledger)["closed"], "ledger_store_mismatch")
        self.assertEqual(env.deliver(waiting[0], waiting[1], waiting_claim)["reason"], "closed")
        self.blocked("closed", env.store.claim, make(task_id="SYN-08", branch="bdo/third")[0], "slot-3")

    def test_ns27_deadline_passed_after_reserve(self):
        env = Env(self.root / "b", ledger_clock=Clock(steps=[NOW, NOW + 1000]))
        outcome = env.deliver(self.dtr, self.pin, self.claim(env=env))
        self.assertEqual((outcome["state"], outcome["ledger"]["status"], outcome["ledger"]["reason"]),
                         ("BLOCKED", "BLOCKED", "deadline_expired"))
        self.assertEqual((env.sent(), env.ncalls()), (0, 0))

    def test_ns28_deadline_passed_between_sent_and_recheck(self):
        env = Env(self.root / "b", ledger_clock=Clock(steps=[NOW, NOW, NOW + 1000]))
        claim = self.claim(env=env)
        outcome = env.deliver(self.dtr, self.pin, claim)
        self.assertEqual((outcome["state"], outcome["ledger"]["reason"]), ("UNCERTAIN", "dispatch_outcome_unknown"))
        self.assertEqual(env.deliver(self.dtr, self.pin, claim)["delivered"], False)
        self.assertEqual((env.sent(), env.ncalls()), (1, 0))

    def test_ns29_lease_expired_inside_send(self):
        claim = self.claim()
        late_store = self.env.store_with(Clock(steps=[NOW, NOW + 500]))
        outcome = self.env.deliver(self.dtr, self.pin, claim, store=late_store)
        self.assertEqual((outcome["state"], outcome["ledger"]["reason"]), ("UNCERTAIN", "dispatch_outcome_unknown"))
        snap = self.env.store.snapshot()
        self.assertEqual((self.env.ncalls(), self.env.sent(), snap["markers"]), (0, 1, 0))
        self.assertEqual(snap["claims"][claim["run_id"]]["state"], "CLAIMED")

    def test_ns31_three_hashes_and_single_use_approval(self):
        claim, outcome = self.delivered()
        call = D.FakeTransport(self.env.calls).calls()[0]
        sent = [row for row in self.env.transitions() if row["state"] == "SENT"][0]
        self.assertEqual(bytes.fromhex(call["hex"]), D.render_request(self.dtr))
        self.assertEqual({call["sha256"], sent["request_sha256"], outcome["ledger"]["request_sha256"]},
                         {self.pin["request_sha256"]})
        self.env.store.release(claim["run_id"], self.env.ledger)
        dtr, pin = make(approval=self.pin["approval_id"], revision=2)
        outcome = self.env.deliver(dtr, pin, self.claim(dtr))
        self.assertEqual((outcome["state"], outcome["reason"], self.env.sent(), self.env.ncalls()),
                         ("BLOCKED", "approval_conflict", 1, 1))

    def test_ns33_ns33c_crash_around_transport_same_durable_decision(self):
        decisions = []
        for name, before in (("after", False), ("before", True)):
            env = Env(self.root / name)
            claim = self.claim(env=env)
            self.crash_after_transport(env, self.dtr, self.pin, claim, before=before)
            snap = env.store.snapshot()
            report = D.reconcile(env.store, env.ledger)
            again = env.deliver(self.dtr, self.pin, claim)
            decisions.append((snap["markers"], snap["claims"][claim["run_id"]]["state"], env.sent(),
                              env.ledger.status(claim["run_id"]), [(r["state"], r["reason"]) for r in report["runs"]],
                              again["delivered"], again["state"]))
            self.assertEqual(env.ncalls(), 0 if before else 1)
        self.assertEqual(decisions[0], decisions[1])
        self.assertEqual(decisions[0], (0, "CLAIMED", 1, {"status": "RECOVERY_REQUIRED",
                                                          "reason": "dispatch_outcome_unknown"},
                                        [("UNCERTAIN", "dispatch_outcome_unknown")], False, "UNCERTAIN"))

    def test_ns34_late_result_after_terminal_receipt(self):
        claim = self.claim()
        early = self.env.deliver(self.dtr, self.pin, claim, self.env.transport(RuntimeError("lost")))
        self.assertEqual(early["ledger"]["status"], "RECOVERY_REQUIRED")
        rep = reply_for(self.dtr, claim["run_id"])
        self.env.store.record_late(claim["run_id"], rep["result_sha256"], "fixture:late-result")
        late = {"status": "REVIEW_READY", "reason": "review_ready", "result_sha256": rep["result_sha256"]}
        for _ in range(2):
            receipt = self.env.ledger.finish(claim["run_id"], late, stop_confirmed=True)
            self.assertEqual((receipt["status"], receipt["reason"]), ("RECOVERY_REQUIRED", "dispatch_outcome_unknown"))
            self.env.restart()
        self.assertIn("late_evidence", [e["event"] for e in self.env.store.snapshot()["events"]])
        status = self.env.ledger.status(claim["run_id"])
        self.assertEqual(D.reduce(self.dtr, claim, status, rep["result"], [], None, None)[0], "UNCERTAIN")

    def test_ns35_second_finish_with_other_result(self):
        claim, outcome = self.delivered()
        other = {"status": "REVIEW_READY", "reason": "review_ready", "result_sha256": "f" * 64}
        with self.assertRaises(LedgerError) as caught:
            self.env.ledger.finish(claim["run_id"], other, stop_confirmed=True)
        self.assertEqual(caught.exception.code, "receipt_conflict")
        self.assertEqual(self.env.ledger.status(claim["run_id"]), outcome["ledger"])

    def test_ns36_reconcile_only_reads_ledger(self):
        a, pa = make(task_id="SYN-11", branch="bdo/a")
        b, pb = make(task_id="SYN-12", branch="bdo/b", approval="go-test-2")
        c, _ = make(task_id="SYN-13", branch="bdo/c")
        ca, cb = self.claim(a, "slot-a"), self.claim(b, "slot-b")
        cc = self.claim(c, "slot-c")
        self.crash_after_transport(self.env, a, pa, ca)

        class CrashBeforeDispatch(Ledger):
            def dispatch(self, *args, **kwargs):
                raise SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.env.deliver(b, pb, cb, ledger=CrashBeforeDispatch(*self.env.paths[:2], clock=self.env.clock))
        self.env.restart()
        before = self.env.transitions()
        report = D.reconcile(self.env.store, self.env.ledger)
        self.assertEqual(self.env.transitions(), before)
        self.assertEqual({r["run_id"]: (r["state"], r["reason"], r["held"]) for r in report["runs"]},
                         {ca["run_id"]: ("UNCERTAIN", "dispatch_outcome_unknown", True),
                          cb["run_id"]: ("UNCERTAIN", "start_outcome_unknown", True),
                          cc["run_id"]: ("BLOCKED", "not_dispatched", True)})
        states = {c["state"] for c in self.env.store.snapshot()["claims"].values()}
        self.assertEqual(states, {"CLAIMED"})

    def test_ns37_slot_free_after_review_ready(self):
        claim, _ = self.delivered()
        self.env.store.release(claim["run_id"], self.env.ledger)
        dtr, pin = make(approval="go-test-r2", revision=2)
        self.assertEqual(self.env.deliver(dtr, pin, self.claim(dtr))["state"], "REVIEW")

    def test_h2_deliver_with_stale_fence_is_claim_invalid(self):
        claim = self.claim()
        outcome = self.env.deliver(self.dtr, self.pin, dict(claim, fence=claim["fence"] + 1))
        self.assertEqual((outcome["state"], outcome["reason"]), ("BLOCKED", "claim_invalid"))
        self.assertEqual((self.env.transitions(), self.env.ncalls()), ([], 0))

    def test_h2_stop_for_own_task_blocks_delivery(self):
        claim = self.claim()
        self.env.store.set_stop(self.dtr["task_id"])
        outcome = self.env.deliver(self.dtr, self.pin, claim)
        self.assertEqual((outcome["state"], outcome["reason"]), ("BLOCKED", "stopped"))
        self.assertEqual((self.env.transitions(), self.env.sent(), self.env.ncalls()), ([], 0, 0))

    def test_h2_result_bound_to_other_run_task_or_revision_is_not_review_ready(self):
        for index, (key, value) in enumerate((("run_id", "ad-other-run"), ("task_id", "SYN-99"), ("revision", 7))):
            env = Env(self.root / "r{}".format(index))
            claim = self.claim(env=env)
            result = dict(reply_for(self.dtr, claim["run_id"])["result"], **{key: value})
            reply = {"result": result, "result_sha256": sha(encoded(result))}
            outcome = env.deliver(self.dtr, self.pin, claim, env.transport(reply))
            receipt = outcome["ledger"]
            self.assertEqual((outcome["state"], receipt["status"], receipt["reason"], outcome["result"]),
                             ("UNCERTAIN", "RECOVERY_REQUIRED", "dispatch_outcome_unknown", None))
            self.assertNotIn("REVIEW_READY", [row["state"] for row in env.transitions()])
            self.assertEqual((env.sent(), env.ncalls()), (1, 1))

    def test_n3_busy_ledger_status_after_deadline_still_returns_outcome(self):
        class BusyStatus(Ledger):
            def status(self, run_id):
                raise LedgerError("control_busy")
        env = Env(self.root / "b", ledger_clock=Clock(steps=[NOW, NOW, NOW + 1000]))
        claim = self.claim(env=env)
        busy = BusyStatus(env.paths[0], env.paths[1], clock=env.ledger_clock)
        outcome = env.deliver(self.dtr, self.pin, claim, ledger=busy)
        self.assertEqual((outcome["state"], outcome["ledger"]["status"]), ("UNCERTAIN", "RECOVERY_REQUIRED"))
        self.assertEqual((env.sent(), env.ncalls()), (1, 0))

    def test_o1_result_returned_after_ledger_deadline_is_late_evidence(self):
        claim = self.claim()

        def slow(_):
            self.env.clock.now = claim["lease_expires_at"] + 1
        transport = self.env.transport(reply_for(self.dtr, claim["run_id"]), after=slow)
        outcome = self.env.deliver(self.dtr, self.pin, claim, transport)
        receipt = outcome["ledger"]
        self.assertEqual((outcome["state"], receipt["status"], receipt["reason"], outcome["result"]),
                         ("UNCERTAIN", "RECOVERY_REQUIRED", "dispatch_outcome_unknown", None))
        self.assertIn("late_evidence", [e["event"] for e in self.env.store.snapshot()["events"]])
        self.assertEqual((self.env.ncalls(), self.env.sent()), (1, 1))

    def test_o2_repeat_reserve_with_extended_lease_is_approval_conflict(self):
        claim = self.claim()
        self.crash_after_transport(self.env, self.dtr, self.pin, claim)
        self.env.clock.now = NOW + 10
        self.env.store.heartbeat(claim["run_id"], claim["fence"])
        before = self.env.transitions()
        outcome = self.env.deliver(self.dtr, self.pin, claim)
        self.assertEqual((outcome["delivered"], outcome["state"], outcome["refusal"]),
                         (False, "UNCERTAIN", "approval_conflict"))
        self.assertEqual((self.env.transitions(), self.env.ncalls()), (before, 1))

    def test_o3_reserve_refusal_leaves_no_ledger_record_and_no_finish(self):
        env = Env(self.root / "b", ledger_clock=Clock(NOW + 1000))
        claim = self.claim(env=env)
        outcome = env.deliver(self.dtr, self.pin, claim)
        self.assertEqual((outcome["state"], outcome["reason"]), ("BLOCKED", "deadline_expired"))
        with self.assertRaises(LedgerError) as caught:
            env.ledger.finish(claim["run_id"], {"status": "BLOCKED", "reason": "blocked"}, stop_confirmed=True)
        self.assertEqual(caught.exception.code, "unknown_run")
        self.assertEqual((env.transitions(), env.ncalls()), ([], 0))
        self.assertEqual(env.store.snapshot()["events"][-1]["reason"], "deadline_expired")


class Crash(Base):
    def test_ns33k_os_exit_after_transport_before_commit(self):
        claim = self.claim()
        job = {"now": NOW, "paths": [str(p) for p in self.env.paths], "calls": str(self.env.calls),
               "claim": claim, "dtr": self.dtr, "pin": self.pin}
        (self.env.root / "job.json").write_text(json.dumps(job), encoding="utf-8")
        argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--crash-child", str(self.env.root)]
        GUARD["allowed"] = argv
        try:
            child = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        finally:
            GUARD["allowed"] = None
        self.assertEqual(child.returncode, 137, child.stderr.decode("utf-8", "replace"))
        self.env.restart()
        with closing(sqlite3.connect(str(self.env.paths[2]))) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        snap = self.env.store.snapshot()
        self.assertEqual((self.env.ncalls(), snap["markers"], snap["claims"][claim["run_id"]]["state"]),
                         (1, 0, "CLAIMED"))
        self.assertEqual((len(self.env.transitions()), self.env.sent()), (2, 1))
        unknown = {"status": "RECOVERY_REQUIRED", "reason": "dispatch_outcome_unknown"}
        self.assertEqual(self.env.ledger.status(claim["run_id"]), unknown)
        self.assertEqual(self.env.deliver(self.dtr, self.pin, claim)["delivered"], False)
        rep = reply_for(self.dtr, claim["run_id"])
        late = self.env.ledger.finish(claim["run_id"], {"status": "REVIEW_READY", "reason": "review_ready",
                                                        "result_sha256": rep["result_sha256"]}, stop_confirmed=True)
        self.assertEqual(late["status"], "RECOVERY_REQUIRED")
        # NS-37: the slot stays held in both stores; a new revision cannot take the same branch.
        dtr, pin = make(approval="go-test-r3", revision=3)
        self.blocked("claimed", self.env.store.claim, dtr, "slot-9")
        self.blocked("slot_held", self.env.store.release, claim["run_id"], self.env.ledger)
        identity = {"run_id": "ad-new-run", "approval_id": pin["approval_id"], "approval_sha256": "a" * 64,
                    "workspace": D.workspace(dtr), "worker_id": "slot-9", "expires_at": NOW + 100}
        with self.assertRaises(LedgerError) as caught:
            self.env.ledger.reserve(identity, 0)
        self.assertEqual(caught.exception.code, "workspace_busy")
        self.assertEqual((self.env.sent(), self.env.ncalls()), (1, 1))


class EndToEnd(Base):
    def test_e2e01_base_run_pass_accepted_and_hashes_linked(self):
        self.assertEqual(D.reduce(self.dtr, None, None, None, None, None, None)[0], "READY")
        claim, outcome = self.delivered()
        snap_claim = self.env.store.snapshot()["claims"][claim["run_id"]]
        receipt = outcome["ledger"]
        result, acks, ci, verdict = self.e2e_inputs(claim, outcome["result"], receipt["result_sha256"],
                                                    snap_claim["delivered_at"])
        stages = [(None, None, None, None), (acks[:1], None, None, None), (acks[:1], result, None, None),
                  (acks[:1], result, ci, None), (acks, result, ci, None), (acks, result, ci, verdict)]
        states = [D.reduce(self.dtr, snap_claim, receipt, r, a, c, v)[0] for a, r, c, v in stages]
        self.assertEqual(states, ["DELIVERED", "ACKED", "REVIEW", "REVIEW", "REVIEW", "ACCEPTED"])
        self.assertEqual([row["state"] for row in self.env.transitions()], ["STARTING", "SENT", "REVIEW_READY"])
        self.assertEqual((receipt["result_sha256"], receipt["request_sha256"]),
                         (sha(encoded(result)), self.pin["request_sha256"]))

    def run_variant(self, change):
        claim, outcome = self.delivered()
        snap_claim = self.env.store.snapshot()["claims"][claim["run_id"]]
        result, acks, ci, verdict = self.e2e_inputs(claim, outcome["result"], outcome["ledger"]["result_sha256"],
                                                    snap_claim["delivered_at"])
        inputs = {"result": result, "acks": acks, "ci": ci, "verdict": verdict}
        change(inputs)
        return D.reduce(self.dtr, snap_claim, outcome["ledger"], inputs["result"], inputs["acks"], inputs["ci"],
                        inputs["verdict"])

    def test_e2e02_hold_verdict_keeps_reason(self):
        self.assertEqual(self.run_variant(lambda i: i["verdict"].update(verdict="HOLD", reason="needs-rework")),
                         ("REVIEW", "hold:needs-rework"))

    def test_e2e03_ci_other_head_or_skipped_job(self):
        for change in (lambda i: i["ci"].update(head_sha="2" * 40),
                       lambda i: i["ci"]["jobs"].update({"checks": "skipped"}),
                       lambda i: i["ci"]["jobs"].update({"extra": "cancelled"})):
            self.setUp()
            self.assertEqual(self.run_variant(change), ("HOLD", "ci"))

    def test_e2e04_executor_ack_missing_or_foreign(self):
        for change in (lambda i: i.update(acks=i["acks"][1:]), lambda i: i["acks"][0].update(author="Codex")):
            self.setUp()
            self.assertEqual(self.run_variant(change), ("UNCERTAIN", "ack_missing"))

    def test_e2e05_pass_by_executor_or_without_review_ack(self):
        self.assertEqual(self.run_variant(lambda i: i["verdict"].update(author="Claude")),
                         ("REVIEW", "verdict_rejected"))
        self.setUp()
        self.assertEqual(self.run_variant(lambda i: i.update(acks=i["acks"][:1])), ("HOLD", "review_ack"))

    def test_e2e06_ns17_ns18_verdict_keys_must_match(self):
        for key, value in (("result_sha256", "1" * 64), ("head_sha", "3" * 40), ("ci_run_id", 1),
                           ("run_id", "ad-other"), ("revision", 2), ("reviewer", "Claude")):
            self.setUp()
            self.assertEqual(self.run_variant(lambda i: i["verdict"]["keys"].update({key: value})),
                             ("REVIEW", "verdict_rejected"))
        self.setUp()
        self.assertEqual(self.run_variant(lambda i: None), ("ACCEPTED", "pass"))

    def test_e2e07_crash_then_late_ack_result_ci_and_pass(self):
        claim = self.claim()
        self.crash_after_transport(self.env, self.dtr, self.pin, claim)
        rep = reply_for(self.dtr, claim["run_id"])
        self.env.store.record_late(claim["run_id"], rep["result_sha256"], "fixture:e2e07")
        status = self.env.ledger.status(claim["run_id"])
        snap_claim = dict(self.env.store.snapshot()["claims"][claim["run_id"]], delivered_at=NOW)
        result, acks, ci, verdict = self.e2e_inputs(claim, rep["result"], rep["result_sha256"], NOW)
        for stage in ((None, None, None, None), (acks[:1], None, None, None), (acks[:1], result, None, None),
                      (acks[:1], result, ci, None), (acks, result, ci, verdict)):
            self.assertEqual(D.reduce(self.dtr, snap_claim, status, stage[1], stage[0], stage[2], stage[3]),
                             ("UNCERTAIN", "dispatch_outcome_unknown"))
        self.assertIn("late_evidence", [e["event"] for e in self.env.store.snapshot()["events"]])


def _crash_child(directory):
    job = json.loads((Path(directory) / "job.json").read_text(encoding="utf-8"))
    paths = [Path(p) for p in job["paths"]]

    def clock():
        return job["now"]
    ledger = Ledger(paths[0], paths[1], clock=clock)
    store = D.ClaimStore(paths[2], paths[3], clock=clock)
    transport = D.FakeTransport(Path(job["calls"]), after=lambda _: os._exit(137))
    D.deliver(store, job["claim"], job["dtr"], job["pin"], ledger, transport, clock=clock)
    os._exit(3)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash-child"]:
        _crash_child(sys.argv[2])
    unittest.main()
