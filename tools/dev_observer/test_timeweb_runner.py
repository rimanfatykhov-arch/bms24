"""Verify the synthetic GO → CLI → broker → ledger path."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from runner import CARD, Blocked, digest, encoded
from scheduler import WEB, build_plan
from test_timeweb_protocol import binding, limits, record, request, response
from timeweb_cli import group_empty, profile_settings, read_events, stop_group
from timeweb_ledger import Ledger
from timeweb_runner import ADAPTER, Inputs, RESULT, SOURCE_SITE, execute, runner_revision


SESSION_ID = "12345678-1234-1234-1234-123456789abc"
SUCCEEDED_CLI = {"status": "REVIEW_READY", "session_id": SESSION_ID, "result": RESULT}
RUNNER_SHA = "e" * 40


def http_call(port, token, body, *, method="POST", path="/v1/responses", headers=None):
    supplied = {"Content-Type": "application/json"}
    if token is not None:
        supplied["Authorization"] = "Bearer " + token
    supplied.update(headers or {})
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        connection.request(method, path, body=body, headers=supplied)
        reply = connection.getresponse()
        return reply.status, reply.read()


class TimewebRunnerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.git("init", "--initial-branch=main", "--quiet")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "--quiet", "-m", "fixture")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.ledger = Ledger(self.root / "control" / "ledger.sqlite", self.root / "anchor" / "anchor.sqlite")
        self.ledger.initialize()
        self.actual_posts = []
        self.launches = []
        self.clock = datetime.now(timezone.utc)
        self.model = record()
        self.max_limits = limits()
        self.approve()
        fake_revision = patch("timeweb_runner.runner_revision", return_value=RUNNER_SHA)
        fake_revision.start()
        self.addCleanup(fake_revision.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.workspace), *args], stderr=subprocess.DEVNULL).decode()

    def write(self, name, value):
        path = self.root / (name + ".json")
        path.write_bytes(encoded(value))
        return path, digest(path.read_bytes())

    def test_T03_revision_requires_clean_runner_source(self):
        self.assertEqual(runner_revision(self.workspace), self.base)
        source = self.workspace / "source.py"
        source.write_text("fixture = 1\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "runner_checkout_dirty"):
            runner_revision(self.workspace)
        self.git("add", "--", "source.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--quiet", "-m", "tracked fixture")
        self.assertEqual(runner_revision(self.workspace), self.git("rev-parse", "HEAD").strip())
        source.write_text("fixture = 2\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "runner_checkout_dirty"):
            runner_revision(self.workspace)

    def approve(self, registry_models=None, **overrides):
        item = {"number": 1, "kind": "issue", "executor": "Codex", "head": self.base,
                "tree": None, "base": None, "dependencies": []}
        snapshot = dict(schema_version=1, main=self.base, complete=True, consistent=True, fresh=True, errors=[],
                        collected_at=self.clock.isoformat(), observations=[item],
                        findings=[dict(item, status="READY", reason="observed_preconditions_met")])
        queue = dict(schema_version=1, main=self.base, registry_ref=WEB + "/issues/198",
                     priorities_ref=WEB + "/issues/205",
                     tasks=[dict(item, action="continue_work", branch="feat/synthetic", priority=0, hold=False)])
        plan = build_plan(snapshot, queue, self.clock)
        workspace_proof = dict(workspace=str(self.workspace), observed_at=self.clock.isoformat(),
                               state="vacant", session_id=None)
        permission = {"decision": "GO", "mode": "fake-only", "scope": "fixture-model",
                      "requested_model_id": self.model["requested_model_id"],
                      "protocol": self.model["protocol"], "route": self.model["route"]}
        model_approval, self.model["model_approval_sha256"] = self.write("model_approval", permission)
        models = [self.model] if registry_models is None else registry_models
        registry, _ = self.write("registry", {"commit": "b" * 40, "models": models})
        cli = self.root / "cli-fixture"
        cli.write_bytes(b"synthetic pinned binary")
        files = {}
        self.go = {
            "schema_version": 2, "mode": "fake-only", "decision": "GO", "adapter": ADAPTER,
            "card": CARD["task"], "result": "result.json", "repository": WEB, "actor": "Codex",
            "reviewer": "Claude", "number": 1, "approval_id": "fixture-approval", "base_sha": self.base,
            "runner_sha": RUNNER_SHA, "workspace": str(self.workspace), "worker_id": "fixture-worker",
            "source_site": SOURCE_SITE, "not_before": (self.clock - timedelta(seconds=1)).isoformat(),
            "expires_at": (self.clock + timedelta(minutes=10)).isoformat(),
            "binding": binding(self.model), "limits": self.max_limits, "binary_sha256": digest(cli.read_bytes()),
            "profile_sha256": digest(encoded(profile_settings())),
        }
        for name, value in (("snapshot", snapshot), ("queue", queue), ("plan", plan), ("session", workspace_proof)):
            files[name], self.go[name + "_sha256"] = self.write(name, value)
        self.go.update(overrides)
        approval, approval_sha = self.write("approval", self.go)
        self.inputs = Inputs(approval, approval_sha, **files, registry=registry, model_approval=model_approval,
                             cli=cli, worker_id="fixture-worker")

    def upstream(self, body):
        self.actual_posts.append(json.loads(body))
        return response(self.model)

    def loopback_cli(self, _cli, port, model, token, cutoff, _scratch):
        self.assertEqual(model, self.model["requested_model_id"])
        self.assertGreater(cutoff, time.monotonic())
        self.launches.append(model)
        status, wire = http_call(port, token, request(self.model))
        self.assertEqual(status, 200)
        self.assertIn(b"event: response.completed", wire)
        return dict(SUCCEEDED_CLI), True

    def run_with(self, executor=None):
        return execute(self.inputs, self.ledger, self.upstream, executor=executor or self.loopback_cli)

    def never_launch(self, *_args):
        self.fail("unexpected launch")

    def assert_provider_rejection(self, upstream_status, provider_body, expected_code):
        def rejecting_upstream(body):
            self.actual_posts.append(json.loads(body))
            return upstream_status, {"content-type": "application/json"}, provider_body

        def rejected_cli(_cli, port, model, token, _cutoff, _scratch):
            self.launches.append(model)
            body = request(self.model)
            self.assertEqual(http_call(port, token, body), (400, b""))
            self.assertEqual(http_call(port, token, body), (400, b""))
            return {"status": "FAILED"}, True

        receipt = execute(self.inputs, self.ledger, rejecting_upstream, executor=rejected_cli)
        self.assertEqual(receipt["status"], "RECOVERY_REQUIRED")
        self.assertEqual(receipt["reason"], "dispatch_outcome_unknown")
        self.assertEqual(receipt["provider_error_code"], expected_code)
        self.assertTrue(receipt["stop_confirmed"])
        self.assertGreater(receipt["reserved_cost_kopecks"], 0)
        self.assertRegex(receipt["request_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("fixture-private-diagnostic", str(receipt))
        self.assertNotIn("token", receipt)

        restarted = Ledger(self.ledger.control, self.ledger.anchor)
        self.assertEqual(restarted.status(receipt["run_id"]), receipt)
        repeated = execute(self.inputs, restarted, rejecting_upstream, executor=self.never_launch)
        self.assertEqual(repeated, receipt)
        self.approve(approval_id="fixture-second-approval")
        new_approval = execute(self.inputs, restarted, rejecting_upstream, executor=self.never_launch)
        self.assertEqual(new_approval, {"status": "BLOCKED", "reason": "workspace_busy"})
        self.assertEqual(self.launches, [self.model["requested_model_id"]])
        self.assertEqual(len(self.actual_posts), 1)

    def test_T01_two_models_each_with_one_go_and_receipt(self):
        primary = self.model
        alternate = deepcopy(primary)
        alternate["requested_model_id"] = "fixture/alternate"
        alternate["actual_model_id"] = "fixture/alternate-resolved"
        alternate["tariff"]["output_kopecks_per_million"] = 20_000
        permission = {"decision": "GO", "mode": "fake-only", "scope": "fixture-model",
                      "requested_model_id": alternate["requested_model_id"],
                      "protocol": alternate["protocol"], "route": alternate["route"]}
        alternate["model_approval_sha256"] = digest(encoded(permission))
        models = [primary, alternate]
        self.approve(models)
        first = self.run_with()
        self.assertEqual(first["status"], "REVIEW_READY")
        self.assertEqual(first["result_sha256"], digest(encoded(RESULT)))
        self.assertEqual(first["provider"]["actual_model_id"], self.model["actual_model_id"])
        self.assertEqual(first["provider"]["actual_cost"], "UNKNOWN")
        self.assertEqual(self.run_with(self.never_launch), first)
        self.model = alternate
        self.max_limits["max_kopecks"] = 6
        self.approve(models, approval_id="second-approval")
        second = self.run_with()
        self.assertEqual(second["status"], "REVIEW_READY")
        self.assertGreater(second["provider"]["reserved_cost"], first["provider"]["reserved_cost"])
        self.assertNotEqual(second["registry_record_sha256"], first["registry_record_sha256"])
        self.assertEqual([body["model"] for body in self.actual_posts], ["fixture/sum-v1", "fixture/alternate"])

    def test_T02_invalid_windows_and_expiry_at_broker(self):
        for field, stamp in (("not_before", self.clock + timedelta(seconds=15)),
                             ("expires_at", self.clock - timedelta(seconds=2))):
            with self.subTest(field=field):
                self.approve(**{field: stamp.isoformat()})
                self.assertEqual(self.run_with(self.never_launch)["reason"], "approval_outside_window")
        self.approve()

        def late(_cli, port, _model, token, cutoff, _scratch):
            with patch("timeweb_runner.time.monotonic", return_value=cutoff + 1):
                self.assertEqual(http_call(port, token, request(self.model))[0], 400)
            return {"status": "TIMED_OUT"}, True

        self.assertNotEqual(self.run_with(late)["status"], "REVIEW_READY")
        self.assertEqual(self.actual_posts, [])

    def test_T03_modified_plan_binary_worker_and_revision_fail_before_launch(self):
        self.inputs.plan.write_bytes(b"{}")
        self.assertEqual(self.run_with(self.never_launch)["reason"], "scheduler_inputs_changed")
        self.approve()
        self.inputs.cli.write_bytes(b"modified")
        self.assertEqual(self.run_with(self.never_launch)["reason"], "cli_binary_changed")
        self.approve(runner_sha="a" * 40)
        self.assertEqual(self.run_with(self.never_launch)["reason"], "runner_revision_changed")
        self.approve()
        self.inputs = replace(self.inputs, worker_id="other-fixture")
        self.assertEqual(self.run_with(self.never_launch)["reason"], "approval_owner_or_worker")
        self.assertEqual(self.actual_posts, [])

    def test_T03_exact_go_digest_base_and_checkout_scope_block_reservation(self):
        with patch.object(self.ledger, "reserve", side_effect=AssertionError("unexpected reservation")):
            approval = self.inputs.approval
            approval.write_bytes(approval.read_bytes() + b"\n")
            self.assertEqual(self.run_with(self.never_launch)["reason"], "approval_identity")

            self.approve(base_sha="c" * 40)
            self.assertEqual(self.run_with(self.never_launch)["reason"], "task_identity")

            outside = self.root / "other-root" / "work"
            outside.mkdir(parents=True)
            self.approve(workspace=str(outside))
            self.assertEqual(self.run_with(self.never_launch)["reason"], "workspace_isolation")
        self.assertEqual(self.actual_posts, [])

    def test_T06_wrong_route_or_host_cannot_reopen_attempt(self):
        self.approve(source_site="external-fixture")
        self.assertEqual(self.run_with(self.never_launch)["reason"], "approval_owner_or_worker")
        self.approve()

        def alternate(_cli, port, _model, token, _cutoff, _scratch):
            self.assertEqual(http_call(port, token, b"", method="GET", path="/v1/models")[0], 400)
            self.assertEqual(http_call(port, token, request(), headers={"Host": "another.invalid"})[0], 400)
            self.assertEqual(http_call(port, token, request())[0], 400)
            return dict(SUCCEEDED_CLI), True

        self.assertNotEqual(self.run_with(alternate)["status"], "REVIEW_READY")
        self.assertEqual(self.actual_posts, [])

    def test_T07_missing_model_go_or_broker_credential(self):
        self.inputs.model_approval.write_bytes(b"{}")
        self.assertEqual(self.run_with(self.never_launch)["reason"], "model_approval_mismatch")
        self.approve()

        def missing(_cli, port, _model, _token, _cutoff, _scratch):
            status, body = http_call(port, None, request())
            self.assertEqual((status, body), (400, b""))
            return {"status": "BLOCKED"}, True

        self.assertEqual(self.run_with(missing)["status"], "BLOCKED")
        self.assertEqual(self.actual_posts, [])

    def test_T08_http_401_records_rejected_credential(self):
        self.assert_provider_rejection(401, b'{"message":"fixture-private-diagnostic"}', "CREDENTIAL_REJECTED")

    def test_T08_http_402_records_unavailable_funds(self):
        self.assert_provider_rejection(402, b'{"message":"fixture-private-diagnostic"}', "FUNDS_UNAVAILABLE")

    def test_T08_http_403_records_denied_access(self):
        self.assert_provider_rejection(403, b'{"message":"fixture-private-diagnostic"}', "ACCESS_DENIED")

    def test_T08_http_422_records_typed_key_limit_exhaustion(self):
        self.assert_provider_rejection(422, b'{"error":{"code":"KEY_LIMIT_EXHAUSTED"}}', "KEY_LIMIT_EXHAUSTED")

    def test_T08_http_422_with_unrecognized_body_records_generic_rejection(self):
        unknown = b'{"error":{"code":"fixture-private-diagnostic","message":"key limit exhausted"}}'
        self.assert_provider_rejection(422, unknown, "PROVIDER_REQUEST_REJECTED")

    def test_T10_http_429_keeps_one_held_attempt(self):
        self.assert_provider_rejection(429, b'{"message":"fixture-private-diagnostic"}', "PROVIDER_RATE_LIMIT")

    def test_T10_http_503_keeps_one_held_attempt(self):
        self.assert_provider_rejection(503, b'{"message":"fixture-private-diagnostic"}', "PROVIDER_HTTP_FAILURE")

    def test_T18_forged_cli_result_keeps_posted_attempt_held(self):
        def forged(*args):
            self.loopback_cli(*args)
            return dict(SUCCEEDED_CLI, result=dict(RESULT, total=38)), True

        outcome = self.run_with(forged)
        self.assertEqual(outcome["status"], "RECOVERY_REQUIRED")
        self.assertEqual(self.run_with(self.never_launch), outcome)
        self.assertEqual(len(self.actual_posts), 1)

    def test_T20_bad_auth_and_exception_do_not_leak_credential_or_payload(self):
        captured = []

        def invalid(_cli, port, _model, token, _cutoff, _scratch):
            captured.extend([token, "fixture-secret-canary"])
            status, body = http_call(port, captured[-1], b'{"value":"fixture-secret-canary"}')
            self.assertEqual((status, body), (400, b""))
            raise OSError("fixture-secret-canary")

        outcome = self.run_with(invalid)
        self.assertNotEqual(outcome["status"], "REVIEW_READY")
        for canary in captured:
            self.assertNotIn(canary, json.dumps(outcome))
            for path in self.root.rglob("*.sqlite*"):
                self.assertNotIn(canary.encode(), path.read_bytes())
        self.assertEqual(self.actual_posts, [])

    def test_T22_unproven_stop_keeps_valid_response_held(self):
        def unproven(*args):
            self.loopback_cli(*args)
            return dict(SUCCEEDED_CLI), False

        outcome = self.run_with(unproven)
        self.assertEqual(outcome["status"], "RECOVERY_REQUIRED")
        self.assertEqual(self.run_with(self.never_launch), outcome)
        self.assertEqual(len(self.actual_posts), 1)


@unittest.skipUnless(sys.platform == "linux", "Linux process group evidence")
class TimewebProcessTest(unittest.TestCase):
    def test_T11_heartbeat_only_times_out_and_stops_descendants(self):
        leaf = "import time; time.sleep(20)"
        middle = ("import subprocess,sys,time;"
                  f"subprocess.Popen([sys.executable,'-c',{leaf!r}]);"
                  "time.sleep(20)")
        parent = ("import subprocess,sys,time;"
                  f"subprocess.Popen([sys.executable,'-c',{middle!r}]);"
                  "time.sleep(.2);"
                  "print('{\"type\":\"heartbeat\"}',flush=True);time.sleep(20)")
        process = subprocess.Popen([sys.executable, "-c", parent], start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            outcome = read_events(process, time.monotonic() + 2, idle_seconds=0.5)
            self.assertEqual(outcome["status"], "TIMED_OUT")
            self.assertFalse(group_empty(process.pid))
        finally:
            stopped = stop_group(process)
            process.stdout.close()
        self.assertTrue(stopped)
        self.assertTrue(group_empty(process.pid))

    def test_T22_exited_parent_does_not_count_as_stopped_group(self):
        child = "import time; time.sleep(20)"
        parent = f"import subprocess,sys;subprocess.Popen([sys.executable,'-c',{child!r}])"
        process = subprocess.Popen([sys.executable, "-c", parent], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertEqual(process.wait(timeout=2), 0)
            self.assertFalse(group_empty(process.pid))
            with patch("timeweb_cli.group_empty", side_effect=OSError):
                self.assertFalse(stop_group(process))
        finally:
            self.assertTrue(stop_group(process))


if __name__ == "__main__":
    unittest.main()
