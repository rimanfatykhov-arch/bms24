"""Run the Timeweb A contract against an injected simulator only.

The broker exposes loopback in an isolated test namespace. There is deliberately
no network transport for Gateway, provider credential lookup or deployment command.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Lock, Thread
import time

from policy import fresh, sha, timestamp
from runner import CARD, LIMIT, SESSION, Blocked, clean_checkout, digest, encoded, now, require, session_clear
from scheduler import WEB, build_plan
from timeweb_cli import launch_cli, profile_sha256
from timeweb_ledger import LedgerError
from timeweb_protocol import (
    PINNED_CLI_SHA256, ProtocolError, parse_response, project_request, projection_sha256, reserve_cost, select_profile,
)


ADAPTER = "codex-cli-broker-synthetic"
SOURCE_SITE = "office-simulator"
ROUTE = "/v1/responses"
RESULT = {"task": CARD["task"], "total": sum(CARD["values"])}
MAX_SECONDS = 600
GO_FIELDS = {
    "schema_version", "mode", "decision", "adapter", "card", "result", "repository", "actor", "reviewer",
    "number", "approval_id", "not_before", "expires_at", "base_sha", "runner_sha", "binary_sha256",
    "profile_sha256", "projection_sha256", "plan_sha256", "snapshot_sha256", "queue_sha256", "session_sha256", "workspace",
    "worker_id", "source_site", "binding", "limits",
}


@dataclass(frozen=True)
class Inputs:
    approval: Path
    approval_sha256: str
    plan: Path
    snapshot: Path
    queue: Path
    session: Path
    registry: Path
    model_approval: Path
    cli: Path
    worker_id: str


def load(path):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate key")
        return data

    def nonfinite(_value):
        raise ValueError("nonfinite number")

    require(path.is_file() and not path.is_symlink(), "input_unavailable")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    require(len(raw) <= LIMIT, "input_too_large")
    value = json.loads(raw, object_pairs_hook=unique, parse_constant=nonfinite)
    require(type(value) is dict, "input_must_be_object")
    return value, digest(raw)


def runner_revision(root=None):
    if root is None:
        root = Path(__file__).resolve().parents[2]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")

    def inspect(*args):
        return subprocess.check_output(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
                                       timeout=15, stderr=subprocess.DEVNULL, env=env)

    revision = inspect("rev-parse", "HEAD")
    require(not inspect("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"),
            "runner_checkout_dirty")
    require(inspect("rev-parse", "HEAD") == revision, "runner_revision_changed")
    return revision.decode().strip()


def binary_digest(cli):
    require(cli.is_absolute() and cli.resolve(strict=True) == cli and cli.is_file(), "invalid_cli_path")
    with cli.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def authorize(args):
    go, approval_sha = load(args.approval)
    current = now()
    require(set(go) == GO_FIELDS and approval_sha == args.approval_sha256
            and type(go["schema_version"]) is int and go["schema_version"] == 2, "approval_identity")
    require((go["mode"], go["decision"], go["adapter"], go["card"], go["result"]) ==
            ("fake-only", "GO", ADAPTER, CARD["task"], "result.json"), "approval_scope")
    require((go["repository"], go["actor"], go["reviewer"], go["worker_id"], go["source_site"]) ==
            (WEB, "Codex", "Claude", args.worker_id, SOURCE_SITE), "approval_owner_or_worker")
    require(isinstance(go["approval_id"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", go["approval_id"])
            and isinstance(args.worker_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", args.worker_id)
            and type(go["number"]) is int, "invalid_approval_fields")
    begins = timestamp(go["not_before"])
    expires = timestamp(go["expires_at"])
    require(begins and expires and begins <= current < expires, "approval_outside_window")

    plan, plan_sha = load(args.plan)
    snapshot, snapshot_sha = load(args.snapshot)
    queue, queue_sha = load(args.queue)
    require((go["plan_sha256"], go["snapshot_sha256"], go["queue_sha256"]) ==
            (plan_sha, snapshot_sha, queue_sha), "scheduler_inputs_changed")
    require(all(type(doc.get("schema_version")) is int and doc["schema_version"] == 1
                for doc in (plan, snapshot, queue)), "scheduler_schema")
    planned_at = timestamp(plan.get("as_of"))
    require(planned_at and fresh(plan["as_of"], current, timedelta(minutes=10)), "stale_plan")
    require(build_plan(snapshot, queue, planned_at) == plan, "scheduler_plan_mismatch")
    current_plan = build_plan(snapshot, queue, current)
    matches = [row for row in current_plan["recommendations"] if row["number"] == go["number"]]
    require(not current_plan["diagnostics"] and len(matches) == 1, "task_blocked_or_unassigned")
    task = matches[0]
    require((task["actor"], task["executor"], task["kind"], task["action"]) ==
            ("Codex", "Codex", "issue", "continue_work")
            and sha(go["base_sha"]) == task["head"] == current_plan["main"], "task_identity")
    workspace = Path(go["workspace"])
    require(workspace.is_absolute() and workspace.resolve(strict=True) == workspace and
            workspace.parent == args.approval.resolve(strict=True).parent, "workspace_isolation")
    clean_checkout(workspace, go["base_sha"])
    session_clear(args.session, workspace, now(), go["session_sha256"])
    require(go["runner_sha"] == runner_revision(), "runner_revision_changed")
    require(go["binary_sha256"] == PINNED_CLI_SHA256 == binary_digest(args.cli), "cli_binary_changed")
    require(go["projection_sha256"] == projection_sha256(), "cli_projection_changed")
    require(go["profile_sha256"] == profile_sha256(), "cli_profile_changed")

    registry, _ = load(args.registry)
    profile = select_profile(registry, go["binding"])
    permission, permission_sha = load(args.model_approval)
    require(permission_sha == go["binding"]["model_approval_sha256"]
            and permission == {"decision": "GO", "mode": "fake-only", "scope": "fixture-model",
                               "requested_model_id": go["binding"]["requested_model_id"],
                               "protocol": go["binding"]["protocol"], "route": go["binding"]["route"]},
            "model_approval_mismatch")
    cost = reserve_cost(profile, go["limits"])
    cutoff = time.monotonic() + min(MAX_SECONDS, (expires - now()).total_seconds())
    require(time.monotonic() < cutoff, "approval_outside_window")
    return go, approval_sha, workspace, profile, cost, cutoff


class FixtureBroker:
    def __init__(self, ledger, run_id, token, profile, limits, cutoff, upstream):
        self.ledger = ledger
        self.run_id = run_id
        self.token = token
        self.profile = profile
        self.limits = limits
        self.cutoff = cutoff
        self.upstream = upstream
        self.host = None
        self.failure = None
        self.receipt = None
        self.lock = Lock()
        self.request_lock = Lock()

    def reject(self, code):
        with self.lock:
            if self.failure is None:
                self.failure = code

    def receive(self, method, path, headers, raw):
        require(self.failure is None and self.receipt is None, "broker_attempt_closed")
        require(method == "POST" and path == ROUTE and headers.get_all("Host") == [self.host],
                "broker_route_rejected")
        require(len(raw) <= LIMIT and headers.get_all("Content-Type") == ["application/json"],
                "broker_content_rejected")
        supplied = headers.get_all("Authorization")
        require(supplied is not None and len(supplied) == 1 and
                hmac.compare_digest(supplied[0].encode(), ("Bearer " + self.token).encode()),
                "broker_credential_rejected")
        require(time.monotonic() < self.cutoff, "broker_deadline")
        presence = set()
        body = project_request(self.profile, self.limits, raw, presence=presence)

        def send():
            require(time.monotonic() < self.cutoff, "broker_deadline")
            return self.upstream(body)

        status, response_headers, response_body = self.ledger.dispatch(
            self.run_id, self.token, body, send,
            projection={"projection_sha256": projection_sha256(), "service_fields_present": sorted(presence)},
        )
        require(time.monotonic() < self.cutoff, "broker_deadline")
        receipt = parse_response(self.profile, self.limits, status, response_headers, response_body)
        with self.lock:
            self.receipt = receipt
        return response_body


@contextmanager
def serve(broker):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format, *_args):
            pass

        def handle_request(self):
            with broker.request_lock:
                self.handle_attempt()

        def send_error(self, _code, _message=None, _explain=None):
            broker.reject("broker_invalid_http")
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def handle_attempt(self):
            try:
                if self.command == "POST":
                    lengths = self.headers.get_all("Content-Length")
                    require(lengths is not None and len(lengths) == 1 and
                            re.fullmatch(r"[0-9]{1,7}", lengths[0]) and
                            not self.headers.get_all("Transfer-Encoding"), "broker_content_length")
                    length = int(lengths[0])
                    require(0 < length <= LIMIT, "broker_content_length")
                    self.connection.settimeout(min(5, max(0.001, broker.cutoff - time.monotonic())))
                    body = self.rfile.read(length)
                    require(len(body) == length, "broker_truncated_body")
                else:
                    body = b""
                response = broker.receive(self.command, self.path, self.headers, body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
            except (Blocked, ProtocolError, LedgerError, OSError, ValueError, TypeError) as error:
                # Never echo request buffers, auth, or simulator exception details.
                broker.reject(error.code if isinstance(error, (ProtocolError, LedgerError)) else
                              str(error) if isinstance(error, Blocked) else "broker_transport_error")
                try:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass

        do_POST = do_GET = do_CONNECT = do_DELETE = do_OPTIONS = do_HEAD = do_PATCH = do_PUT = do_TRACE = handle_request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_address[1]
        broker.host = f"127.0.0.1:{port}"
        server_thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        server_thread.start()
        try:
            yield port
        finally:
            server.shutdown()
            server_thread.join()


def failure(reason):
    return {"status": "BLOCKED", "reason": reason}


def joint_outcome(cli_outcome, broker, go):
    if broker.failure or cli_outcome.get("status") != "REVIEW_READY":
        status = cli_outcome.get("status")
        if status not in ("BLOCKED", "FAILED", "TIMED_OUT"):
            status = "FAILED"
        # Launcher and broker generate fixed diagnostic codes. Do not copy arbitrary
        # error text from an executor into the ledger or public receipt.
        return {"status": status, "reason": broker.failure or "cli_not_completed"}
    session = cli_outcome.get("session_id")
    result = cli_outcome.get("result")
    if (not broker.receipt or not isinstance(session, str) or not SESSION.fullmatch(session)
            or type(result) is not dict or type(result.get("total")) is not int or result != RESULT
            or broker.receipt.get("result") != result):
        return {"status": "FAILED", "reason": "cli_and_broker_evidence_mismatch"}
    binding = go["binding"]
    return {"status": "REVIEW_READY", "reason": "synthetic_verified", "session_id": session,
            "result_sha256": digest(encoded(result)), "result": result,
            "registry_commit": binding["registry_commit"], "registry_record_sha256": binding["registry_record_sha256"],
            "requested_model_id": binding["requested_model_id"], "provider": broker.receipt}


def execute(args, ledger, simulator, *, executor=launch_cli):
    """Run one validated fake GO, using a local callable as the only upstream."""
    try:
        go, approval_sha, workspace, profile, cost, cutoff = authorize(args)
        # Repeat mutable evidence checks before reserving or handing a credential out.
        confirmed_go, confirmed_sha, _, _, _, confirmed_cutoff = authorize(args)
        require(go == confirmed_go and approval_sha == confirmed_sha, "approval_changed")
        cutoff = min(cutoff, confirmed_cutoff)
        run_id = digest(encoded([WEB, go["number"], go["actor"], go["base_sha"], go["approval_id"]]))
        expires_at = timestamp(go["expires_at"]).timestamp()
        identity = {"run_id": run_id, "approval_id": go["approval_id"], "approval_sha256": approval_sha,
                    "workspace": str(workspace), "worker_id": go["worker_id"], "expires_at": int(expires_at)}
        reserved = ledger.reserve(identity, cost)
    except Blocked as error:
        return failure(str(error))
    except (ProtocolError, LedgerError) as error:
        return failure(error.code)
    except (KeyError, OSError, TypeError, ValueError, RecursionError, subprocess.SubprocessError):
        return failure("invalid_local_inputs")
    if "token" not in reserved:
        return reserved

    outcome, stopped = {"status": "FAILED", "reason": "runner_interrupted"}, False
    try:
        final_go, final_sha, _, _, _, final_cutoff = authorize(args)
        require(final_go == go and final_sha == approval_sha, "approval_changed")
        cutoff = min(cutoff, final_cutoff)
        stopped = True
        broker = FixtureBroker(ledger, run_id, reserved["token"], profile, go["limits"], cutoff, simulator)
        with tempfile.TemporaryDirectory(prefix="bdo-fixture-") as directory, serve(broker) as port:
            stopped = False
            cli, stopped = executor(args.cli, port, go["binding"]["requested_model_id"], reserved["token"],
                                    cutoff, Path(directory))
        clean_checkout(workspace, go["base_sha"])
        outcome = joint_outcome(cli, broker, go)
    except (Blocked, LedgerError, ProtocolError, OSError, ValueError, TypeError, subprocess.SubprocessError):
        outcome = {"status": "FAILED", "reason": "runner_failed"}
    try:
        return ledger.finish(run_id, outcome, stop_confirmed=stopped is True)
    except LedgerError:
        return {"status": "RECOVERY_REQUIRED", "reason": "journal_finish_unverified"}
