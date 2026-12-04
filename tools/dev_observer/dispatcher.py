#!/usr/bin/env python3
"""AD-S1 offline Agent Dispatcher: DTR v1 + operator pin, ClaimStore, one-shot deliver over Ledger #216.

Fake-only slice. No network client, no token reading, no process launch. `deliver` is a library call
used by tests with `FakeTransport`; the CLI has no deliver command.
"""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

from policy import timestamp
from runner import encoded
from scheduler import build_plan
from timeweb_ledger import PROVIDER_ERROR_CODES, Ledger, LedgerError


TASK_ID = re.compile(r"[A-Z][A-Z0-9]{1,15}-[0-9]{2,4}[a-z]?\Z")
IDENT = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
SHA1 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
GHREF = re.compile(r"https://github\.com/rimanfatykhov-arch/bms24/(issues|pull)/[0-9]+(#issuecomment-[0-9]+)?\Z")
ACTORS = ("Claude", "Codex")
KINDS = ("pr", "issue", "docs", "synthetic")
REPOS = ("https://github.com/rimanfatykhov-arch/bms24", "https://github.com/rimanfatykhov-arch/bms24-context")
ACTIONS = ("continue_work", "independent_review", "owner_decision", "synthetic_run")
GATES = ("none", "ci_only", "executor_pilot")
OPERATIONS = ("read_repo", "edit_files_in_scope", "run_local_tests", "commit", "push_branch", "open_pr",
              "comment_ack", "comment_status", "write_private_context")
FIELDS = {"schema_version", "task_id", "revision", "title", "line", "assignment", "kind", "repository", "number",
          "exact_ref", "branch", "worktree", "action", "runner_card", "approved_scope", "gate", "limits",
          "acceptance", "dependencies", "priority", "hold", "authorization"}
PIN_FIELDS = {"schema_version", "method", "decision_ref", "approved_at", "task_id", "revision", "approved_digest",
              "executor", "reviewer", "not_before", "expires_at", "max_attempts", "cost_limit_rub",
              "approval_id", "request_sha256"}
RESULT_FIELDS = {"task_id", "revision", "run_id", "head_sha", "tree_sha", "diff_sha256"}
ACK_EVENTS = ("ack", "review_ack", "running", "blocked", "review", "accepted", "done", "uncertain")
CARD_ID = "bdo3-synthetic-sum-v1"
REQUEST_SCHEMA = "bdo-ad-request-v1"
LEASE_SECONDS = 120
LEASE_MAX = 600
MARGIN = 5
LEDGER_MAX_SECONDS = 600
EMPTY = "0" * 64


class Blocked(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _check(condition, code):
    if not condition:
        raise Blocked(code)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _match(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _int(value, low=0):
    return type(value) is int and value >= low


def _text(value, limit, empty=True):
    return type(value) is str and (empty or value != "") and len(value) <= limit


def _epoch(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _utc(value):
    try:
        return _match(UTC, value) and _epoch(value) > 0
    except ValueError:
        return False


# 1. DTR loading and operator pin ---------------------------------------------------------------------------

def load_dtr(raw):
    """Parse DTR bytes. Comment or ACK text is not JSON and is never parsed as an assignment (NS-04)."""
    def unique(pairs):
        _check(len({key for key, _ in pairs}) == len(pairs), "not_a_dtr")
        return dict(pairs)

    def constant(_):
        raise Blocked("not_a_dtr")

    try:
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=constant)
    except (AttributeError, UnicodeDecodeError, ValueError, RecursionError):
        raise Blocked("not_a_dtr") from None
    validate_dtr(record)
    return record


def validate_dtr(d):
    """Manual check of dispatch_task.schema.json plus the semantic rules of the first slice."""
    try:
        a, ref, scope, lim = d["assignment"], d["exact_ref"], d["approved_scope"], d["limits"]
        acc, auth, ops = d["acceptance"], d["authorization"], d["approved_scope"]["allowed_operations"]
        ok = (type(d) is dict and set(d) == FIELDS and d["schema_version"] == 1 and _int(d["schema_version"], 1)
              and _match(TASK_ID, d["task_id"]) and _int(d["revision"], 1)
              and _text(d["title"], 120, False) and _text(d["line"], 120, False)
              and type(a) is dict and set(a) == {"executor", "session_label", "source_ref"}
              and a["executor"] in ACTORS and _text(a["session_label"], 120) and _match(GHREF, a["source_ref"])
              and d["kind"] in KINDS and d["repository"] in REPOS
              and (d["number"] is None or _int(d["number"], 1))
              and type(ref) is dict and set(ref) == {"head", "base", "tree"} and _match(SHA1, ref["head"])
              and all(ref[k] is None or _match(SHA1, ref[k]) for k in ("base", "tree"))
              and (d["branch"] is None or _text(d["branch"], 200))
              and (d["worktree"] is None or _text(d["worktree"], 400))
              and d["action"] in ACTIONS and d["runner_card"] in (None, CARD_ID)
              and type(scope) is dict
              and set(scope) == {"allowed_paths", "forbidden_paths", "allowed_operations", "notes"}
              and all(type(scope[k]) is list and all(_text(p, 200) for p in scope[k])
                      for k in ("allowed_paths", "forbidden_paths"))
              and type(ops) is list and all(op in OPERATIONS for op in ops) and len(set(ops)) == len(ops)
              and _text(scope["notes"], 500) and d["gate"] in GATES
              and type(lim) is dict
              and set(lim) == {"wall_seconds", "max_attempts", "cost_limit_rub", "not_before", "expires_at"}
              and _int(lim["wall_seconds"], 1) and lim["wall_seconds"] <= 86400
              and _int(lim["max_attempts"], 1) and lim["max_attempts"] == 1
              and _int(lim["cost_limit_rub"]) and lim["cost_limit_rub"] == 0
              and _utc(lim["not_before"]) and _utc(lim["expires_at"])
              and type(acc) is dict and set(acc) == {"criteria", "reviewer", "reviewer_ref"}
              and type(acc["criteria"]) is list and acc["criteria"] and all(_text(c, 300) for c in acc["criteria"])
              and acc["reviewer"] in ACTORS and _match(GHREF, acc["reviewer_ref"])
              and type(d["dependencies"]) is list and all(_match(TASK_ID, t) for t in d["dependencies"])
              and len(set(d["dependencies"])) == len(d["dependencies"])
              and _int(d["priority"]) and type(d["hold"]) is bool
              and type(auth) is dict and set(auth) == {"decision_ref", "method", "approved_digest", "approved_at"}
              and _match(GHREF, auth["decision_ref"]) and auth["method"] in ("operator_pin", "owner_signature")
              and _match(SHA256, auth["approved_digest"]) and _utc(auth["approved_at"]))
        if d["action"] == "synthetic_run":
            ok = ok and d["kind"] == "synthetic" and d["runner_card"] == CARD_ID and lim["wall_seconds"] <= 600
        else:
            ok = ok and d["runner_card"] is None
        ok = (ok and (d["kind"] not in ("pr", "issue") or _int(d["number"], 1))
              and (not (d["action"] == "continue_work" and d["kind"] == "pr") or type(d["branch"]) is str)
              and a["executor"] != acc["reviewer"] and _epoch(lim["not_before"]) < _epoch(lim["expires_at"]))
    except (KeyError, TypeError, AttributeError):
        ok = False
    _check(ok, "invalid_dtr")
    return d


def dtr_digest(dtr):
    return _sha(encoded({key: value for key, value in dtr.items() if key != "authorization"}))


def render_request(dtr):
    """Deterministic bytes of the single request; the pin locks their SHA256."""
    return encoded({"request_schema": REQUEST_SCHEMA, "task_id": dtr["task_id"], "revision": dtr["revision"],
                    "approved_digest": dtr["authorization"]["approved_digest"], "runner_card": dtr["runner_card"],
                    "executor": dtr["assignment"]["executor"], "repository": dtr["repository"],
                    "branch": dtr["branch"], "exact_ref": dtr["exact_ref"]})


def verify_pin(dtr, pin):
    validate_dtr(dtr)
    auth = dtr["authorization"]
    _check(auth["method"] == "operator_pin", "unsupported_authorization")
    digest = dtr_digest(dtr)
    _check(digest == auth["approved_digest"], "pin_mismatch")
    _check(type(pin) is dict and set(pin) == PIN_FIELDS, "pin_mismatch")
    expected = {"schema_version": 1, "method": "operator_pin", "decision_ref": auth["decision_ref"],
                "approved_at": auth["approved_at"], "task_id": dtr["task_id"], "revision": dtr["revision"],
                "approved_digest": digest, "executor": dtr["assignment"]["executor"],
                "reviewer": dtr["acceptance"]["reviewer"], "not_before": dtr["limits"]["not_before"],
                "expires_at": dtr["limits"]["expires_at"], "max_attempts": 1, "cost_limit_rub": 0}
    _check(all(type(pin[k]) is type(v) and pin[k] == v for k, v in expected.items())
           and _match(IDENT, pin["approval_id"]) and _match(SHA256, pin["request_sha256"]), "pin_mismatch")
    _check(_sha(render_request(dtr)) == pin["request_sha256"], "request_mismatch")
    return {"state": "READY", "request_sha256": pin["request_sha256"], "approval_sha256": _sha(encoded(pin))}


# 2. DTR -> queue v1 -------------------------------------------------------------------------------------

def compile_queue(dtrs, main):
    """Only synthetic_run compiles (to continue_work). Returns queue v1, blocked rows and the edge journal."""
    by_id = {d["task_id"]: d for d in dtrs}
    graph = {t: set(d["dependencies"]) for t, d in by_id.items()}
    remaining = dict(graph)
    while True:
        ready = [t for t, deps in remaining.items() if not deps & remaining.keys()]
        if not ready:
            break
        for t in ready:
            del remaining[t]
    blocked, journal, rows = {t: "dependency_cycle" for t in remaining}, [], []
    first = min(by_id) if by_id else None
    for t in sorted(by_id):
        d = by_id[t]
        if t in blocked:
            continue
        if d["action"] != "synthetic_run":
            blocked[t] = "unsupported_task"
            continue
        if (d["assignment"]["source_ref"], d["authorization"]["decision_ref"]) != (
                by_id[first]["assignment"]["source_ref"], by_id[first]["authorization"]["decision_ref"]):
            blocked[t] = "ref_mismatch"
            continue
        for dep in sorted(graph[t]):
            if by_id.get(dep, {}).get("action") != "synthetic_run":
                blocked[t] = "dependency_unmapped"
                journal.append({"edge": [t, dep], "reason": "dependency_unmapped"})
        if t not in blocked:
            rows.append({"number": d["number"], "executor": d["assignment"]["executor"],
                         "reviewer": d["acceptance"]["reviewer"], "action": "continue_work", "hold": d["hold"],
                         "priority": d["priority"], "dependencies": sorted(by_id[x]["number"] for x in graph[t]),
                         "branch": d["branch"], **d["exact_ref"]})
    queue = {"schema_version": 1, "main": main,
             "registry_ref": by_id[first]["assignment"]["source_ref"] if first else None,
             "priorities_ref": by_id[first]["authorization"]["decision_ref"] if first else None, "tasks": rows}
    return queue, [{"task_id": t, "status": "BLOCKED", "reason": r} for t, r in sorted(blocked.items())], journal


# 3. ClaimStore: one hash-chained journal; claims, occupancy and stop flags are its projections ------------

def _fold(events):
    claims, stops, closed = {}, {}, None
    for e in events:
        kind, claim = e["event"], claims.get(e.get("run_id"))
        if kind == "claim":
            claims[e["run_id"]] = dict(e, state="CLAIMED")
        elif kind == "heartbeat":
            claim["lease_expires_at"] = e["lease_expires_at"]
        elif kind == "release":
            claim["state"] = "RELEASED"
        elif kind == "delivered":
            claim.update(delivered_at=e["at"], outcome=e["status"])
        elif kind == "stop":
            stops[e["scope"]] = e["at"]
        elif kind == "closed":
            closed = e["reason"]
    return claims, stops, closed


class _State:
    def __init__(self, epoch, sequence, digest, events):
        self.epoch, self.sequence, self.digest, self.events = epoch, sequence, digest, events
        self.base = (sequence, digest)


class ClaimStore:
    def __init__(self, path, anchor, *, clock=time.time, timeout=5.0):
        self.path, self.anchor = Path(path).absolute(), Path(anchor).absolute()
        self._clock, self._timeout = clock, timeout

    def initialize(self):
        _check(self.path.parent != self.anchor.parent, "anchor_inside_store")
        _check(not self.path.exists() and not self.anchor.exists(), "already_initialized")
        epoch = secrets.token_hex(16)
        for path in (self.path, self.anchor):
            path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(self.path))) as db, db:
            db.execute("CREATE TABLE epoch (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
            db.execute("CREATE TABLE journal (sequence INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
            db.execute("INSERT INTO epoch VALUES(1, ?)", (epoch,))
        with closing(sqlite3.connect(str(self.anchor))) as db, db:
            db.execute("CREATE TABLE checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT NOT NULL, "
                       "sequence INTEGER NOT NULL, digest TEXT NOT NULL)")
            db.execute("INSERT INTO checkpoint VALUES(1, ?, 0, ?)", (epoch, EMPTY))

    def _connect(self, path):
        _check(path.is_file(), "store_missing")
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=self._timeout, isolation_level=None)
            db.execute("PRAGMA synchronous = FULL")
            return db
        except sqlite3.Error:
            raise Blocked("store_unavailable") from None

    def _load(self, db):
        with closing(self._connect(self.anchor)) as anchor:
            expected = anchor.execute("SELECT epoch, sequence, digest FROM checkpoint WHERE id=1").fetchone()
        epoch = db.execute("SELECT value FROM epoch WHERE id=1").fetchone()
        digest, sequence, events = EMPTY, 0, []
        try:
            for row, payload in db.execute("SELECT sequence, payload FROM journal ORDER BY sequence"):
                sequence += 1
                _check(row == sequence and isinstance(payload, bytes), "store_mismatch")
                events.append(json.loads(payload))
                digest = _sha(bytes.fromhex(digest) + payload)
        except (ValueError, TypeError):
            raise Blocked("store_mismatch") from None
        _check(epoch is not None and expected is not None and (epoch[0], sequence, digest) == tuple(expected),
               "store_mismatch")
        return _State(epoch[0], sequence, digest, events)

    @staticmethod
    def _append(db, state, event):
        payload = _canon(event)
        db.execute("INSERT INTO journal VALUES(?, ?)", (state.sequence + 1, payload))
        state.sequence += 1
        state.digest = _sha(bytes.fromhex(state.digest) + payload)
        state.events.append(event)

    @contextmanager
    def _tx(self):
        """BEGIN IMMEDIATE; clock read under the lock; anchor advanced before COMMIT. Any exit without
        reaching the end (exception, BaseException, process death) leaves SQLite to roll back."""
        with closing(self._connect(self.path)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                raise Blocked("store_busy") from None
            state = self._load(db)
            yield db, state, self._clock()
            if (state.sequence, state.digest) != state.base:
                with closing(self._connect(self.anchor)) as anchor, anchor:
                    changed = anchor.execute(
                        "UPDATE checkpoint SET sequence=?, digest=? WHERE id=1 AND epoch=? AND sequence=? AND digest=?",
                        (state.sequence, state.digest, state.epoch) + state.base).rowcount
                    _check(changed == 1, "anchor_conflict")
            db.execute("COMMIT")

    def snapshot(self):
        with closing(self._connect(self.path)) as db:
            db.execute("BEGIN")
            state = self._load(db)
        claims, stops, closed = _fold(state.events)
        markers = sum(1 for e in state.events if e["event"] == "transport_invoked")
        return {"claims": claims, "stops": stops, "closed": closed, "events": state.events, "markers": markers}

    def claim(self, dtr, slot, *, lease_seconds=LEASE_SECONDS):
        validate_dtr(dtr)
        _check(_match(IDENT, slot) and _int(lease_seconds, 1) and lease_seconds <= LEASE_MAX, "invalid_claim")
        _check(type(dtr["branch"]) is str and dtr["branch"] != "", "branch_unconfirmed")
        key = {"task_id": dtr["task_id"], "revision": dtr["revision"], "workspace": workspace(dtr), "slot": slot,
               "approved_digest": dtr["authorization"]["approved_digest"]}
        with self._tx() as (db, state, now):
            claims, _, closed = _fold(state.events)
            _check(closed is None, "closed")
            for c in claims.values():
                if c["state"] != "CLAIMED":
                    continue
                if all(c[k] == v for k, v in key.items()):
                    return _public(c)
                _check((c["task_id"], c["revision"]) != (key["task_id"], key["revision"])
                       and c["workspace"] != key["workspace"] and c["slot"] != slot, "claimed")
            event = dict(key, event="claim", run_id="ad-" + secrets.token_hex(12), epoch=state.epoch,
                         fence=state.sequence + 1, lease_expires_at=now + lease_seconds, at=now)
            self._append(db, state, event)
        return _public(dict(event, state="CLAIMED"))

    def heartbeat(self, run_id, fence, *, lease_seconds=LEASE_SECONDS):
        _check(_int(lease_seconds, 1) and lease_seconds <= LEASE_MAX, "invalid_claim")
        with self._tx() as (db, state, now):
            claim = _fold(state.events)[0].get(run_id)
            _check(claim is not None and claim["state"] == "CLAIMED" and type(fence) is int
                   and claim["fence"] == fence, "fence_mismatch")
            _check(claim["lease_expires_at"] > now, "lease_expired")
            self._append(db, state, {"event": "heartbeat", "run_id": run_id, "lease_expires_at": now + lease_seconds,
                                     "at": now})
        return now + lease_seconds

    def set_stop(self, scope):
        _check(scope in ("global", "quota") or _match(TASK_ID, scope), "invalid_scope")
        with self._tx() as (db, state, now):
            self._append(db, state, {"event": "stop", "scope": scope, "at": now})

    def release(self, run_id, ledger):
        """Operator release; refused while Ledger holds the run as STARTING, SENT or RECOVERY_REQUIRED."""
        with self._tx() as (db, state, now):
            claim = _fold(state.events)[0].get(run_id)
            _check(claim is not None and claim["state"] == "CLAIMED", "claim_invalid")
            try:
                held = ledger.status(run_id)["status"] not in ("REVIEW_READY", "BLOCKED", "FAILED", "TIMED_OUT")
            except LedgerError as error:
                _check(error.code == "unknown_run", error.code)
                held = False
            _check(not held, "slot_held")
            self._append(db, state, {"event": "release", "run_id": run_id, "at": now})

    def record_late(self, run_id, evidence_sha256, source):
        _check(_match(SHA256, evidence_sha256) and _text(source, 200, False), "invalid_evidence")
        with self._tx() as (db, state, now):
            self._append(db, state, {"event": "late_evidence", "run_id": run_id, "sha256": evidence_sha256,
                                     "source": source, "at": now})

    def close(self, reason):
        with self._tx() as (db, state, now):
            self._append(db, state, {"event": "closed", "reason": reason, "at": now})


def workspace(dtr):
    return "{}#{}".format(dtr["repository"], dtr["branch"])


def _public(claim):
    return {k: claim[k] for k in ("run_id", "epoch", "fence", "lease_expires_at", "task_id", "revision",
                                  "workspace", "slot", "state")}


# 4-5. deliver and the test-only transport ---------------------------------------------------------------

class FakeTransport:
    """Test-only synchronous transport. Records every call durably outside the ClaimStore transaction."""

    def __init__(self, record, reply=None, *, before=None, after=None):
        self.record, self.reply, self.before, self.after = Path(record), reply, before, after

    def send(self, request):
        if self.before:
            self.before(request)
        with self.record.open("a", encoding="ascii") as stream:
            stream.write(json.dumps({"sha256": _sha(request), "hex": request.hex()}) + "\n")
            stream.flush()
        if self.after:
            self.after(request)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply(request) if callable(self.reply) else self.reply

    def calls(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="ascii").splitlines()]


def view_state(view):
    status = view.get("status")
    if status == "REVIEW_READY":
        return "REVIEW", "review_ready"
    if status in ("BLOCKED", "FAILED", "TIMED_OUT"):
        return "BLOCKED", view.get("reason", status.lower())
    return "UNCERTAIN", view.get("reason", "outcome_unknown")


def _outcome(state, reason, **extra):
    return dict({"state": state, "reason": reason, "delivered": False}, **extra)


def _result_ok(result, dtr, run_id):
    return (type(result) is dict and set(result) == RESULT_FIELDS and result["task_id"] == dtr["task_id"]
            and result["revision"] == dtr["revision"] and result["run_id"] == run_id
            and _match(SHA1, result["head_sha"]) and _match(SHA1, result["tree_sha"])
            and _match(SHA256, result["diff_sha256"]))


def _gate(claim, ref, dtr, pin, stops, closed, now):
    if closed:
        return "closed"
    if (claim is None or claim["state"] != "CLAIMED" or claim["fence"] != ref.get("fence")
            or (claim["task_id"], claim["revision"], claim["approved_digest"])
            != (dtr["task_id"], dtr["revision"], dtr["authorization"]["approved_digest"])):
        return "claim_invalid"
    if "global" in stops or dtr["task_id"] in stops:
        return "stopped"
    if "quota" in stops:
        return "quota"
    if claim["lease_expires_at"] <= now + MARGIN:
        return "lease_expired"
    if not _epoch(pin["not_before"]) <= now < _epoch(pin["expires_at"]):
        return "window"
    return None


def deliver(store, claim, dtr, pin, ledger, transport, *, clock=time.time):
    """The only send point: §2.1 steps 1-5 on one Ledger #216. Never retries; never calls finish late."""
    phase = {"ledger": False}
    try:
        approval = verify_pin(dtr, pin)
        request = render_request(dtr)
        _check(_sha(request) == pin["request_sha256"], "request_mismatch")
        with store._tx() as (db, state, now):
            return _deliver_locked(store, db, state, now, claim, dtr, pin, approval, request, ledger, transport,
                                   clock, phase)
    except Blocked as error:
        if phase["ledger"]:
            raise
        return _outcome("BLOCKED", error.code)


def _deliver_locked(store, db, state, now, claim, dtr, pin, approval, request, ledger, transport, clock, phase):
    run_id = claim["run_id"]
    claims, stops, closed = _fold(state.events)
    current = claims.get(run_id)
    reason = _gate(current, claim, dtr, pin, stops, closed, now)
    if reason:
        store._append(db, state, {"event": "blocked", "run_id": run_id, "reason": reason, "at": now})
        return _outcome("BLOCKED", reason)
    expires = min(_epoch(pin["expires_at"]), current["lease_expires_at"])
    identity = {"run_id": run_id, "approval_id": pin["approval_id"], "approval_sha256": approval["approval_sha256"],
                "workspace": current["workspace"], "worker_id": current["slot"], "expires_at": expires}
    deadline = min(expires, clock() + LEDGER_MAX_SECONDS)
    phase["ledger"] = True
    try:
        permit = ledger.reserve(identity, 0)
    except LedgerError as error:
        try:
            view = ledger.status(run_id)
        except LedgerError as missing:
            if missing.code != "unknown_run":
                return _outcome("UNCERTAIN", missing.code)
            # O3: no Ledger record, so finish could only answer unknown_run; refuse without finish.
            store._append(db, state, {"event": "blocked", "run_id": run_id, "reason": error.code, "at": now})
            return _outcome("BLOCKED", error.code)
        # O2: same run_id with another identity (e.g. extended lease) -> approval_conflict; no dispatch.
        return _outcome(*view_state(view), ledger=view, refusal=error.code)
    if "token" not in permit:
        return _outcome(*view_state(permit), ledger=permit)

    def send():
        _check(_sha(request) == pin["request_sha256"], "request_mismatch")
        _check(current["lease_expires_at"] > store._clock(), "lease_expired")
        store._append(db, state, {"event": "transport_invoked", "run_id": run_id})
        return transport.send(request)

    try:
        reply, failure = ledger.dispatch(run_id, permit["token"], request, send), None
    except LedgerError as error:
        reply, failure = None, error.code
    result, late = None, False
    try:  # N3: a busy or broken Ledger here must still end in a fail-closed outcome, not an exception.
        unsent = failure == "deadline_expired" and ledger.status(run_id).get("status") == "STARTING"
    except LedgerError:
        unsent = False
    if unsent:
        evidence = {"status": "BLOCKED", "reason": "deadline_expired"}
    elif failure:
        evidence = {"status": "FAILED", "reason": "dispatch_failed"}
    elif type(reply) is dict and reply.get("provider_error_code") in PROVIDER_ERROR_CODES:
        evidence = {"status": "FAILED", "reason": reply["provider_error_code"]}
    elif (type(reply) is dict and _result_ok(reply.get("result"), dtr, run_id)
          and reply.get("result_sha256") == _sha(encoded(reply["result"]))):
        result, late = reply["result"], clock() >= deadline
        evidence = ({"status": "FAILED", "reason": "deadline_expired"} if late else
                    {"status": "REVIEW_READY", "reason": "review_ready", "result_sha256": reply["result_sha256"]})
    else:
        evidence = {"status": "FAILED", "reason": "invalid_result"}
    try:
        receipt = ledger.finish(run_id, evidence, stop_confirmed=True)
    except LedgerError as error:
        receipt = {"status": "RECOVERY_REQUIRED", "reason": error.code}
    at = store._clock()
    if late:  # O1: a result returned after the Ledger deadline is late evidence, never REVIEW_READY.
        store._append(db, state, {"event": "late_evidence", "run_id": run_id, "source": "transport",
                                  "sha256": _sha(encoded(result)), "at": at})
    store._append(db, state, {"event": "delivered", "run_id": run_id, "status": receipt["status"],
                              "reason": receipt["reason"], "at": at})
    return dict(_outcome(*view_state(receipt), ledger=receipt, result=None if late else result), delivered=True)


# 6-7. reducer and reconcile -----------------------------------------------------------------------------

def render_ack(run_id, event):
    _check(_match(IDENT, run_id) and event in ACK_EVENTS, "invalid_ack")
    return "**AD {}** · run `{}`\n<!-- bdo-ad:{}:{} -->\n".format(event, run_id, run_id, event)


def _ci_ok(ci, result):
    jobs, required = ci.get("jobs"), ci.get("required")
    return (type(jobs) is dict and type(required) is list and required and ci.get("head_sha") == result["head_sha"]
            and ci.get("conclusion") == "success" and all(jobs.get(name) == "success" for name in required)
            and not set(jobs.values()) & {"cancelled", "skipped", "timed_out"})


def reduce(dtr, claim, ledger_status, runner_receipt, ack, ci, verdict):
    """Pure DTR state. Ledger RECOVERY_REQUIRED wins over any late evidence, ACK or verdict."""
    if claim is None:
        return "READY", "pinned"
    if ledger_status is None:
        return "BLOCKED", "not_dispatched"
    state, reason = view_state(ledger_status)
    if state != "REVIEW":
        return state, reason
    run_id, executor, reviewer = claim["run_id"], dtr["assignment"]["executor"], dtr["acceptance"]["reviewer"]
    if ledger_status.get("run_id") != run_id or not _match(SHA256, ledger_status.get("request_sha256")):
        return "UNCERTAIN", "receipt_mismatch"
    if ack is None:
        return "DELIVERED", "awaiting_ack"
    mine = [a for a in ack if a.get("body") == render_ack(run_id, "ack")]
    if len(mine) != 1 or mine[0].get("author") != executor or not mine[0].get("at", 0) > claim["delivered_at"]:
        return "UNCERTAIN", "ack_missing"
    if runner_receipt is None:
        return "ACKED", "awaiting_result"
    if (not _result_ok(runner_receipt, dtr, run_id)
            or _sha(encoded(runner_receipt)) != ledger_status.get("result_sha256")):
        return "UNCERTAIN", "result_mismatch"
    if ci is None:
        return "REVIEW", "awaiting_ci"
    if not _ci_ok(ci, runner_receipt):
        return "HOLD", "ci"
    review = [a for a in ack if a.get("body") == render_ack(run_id, "review_ack")]
    if len(review) != 1 or review[0].get("author") != reviewer or reviewer == executor:
        return ("REVIEW", "awaiting_review_ack") if not review and verdict is None else ("HOLD", "review_ack")
    if verdict is None:
        return "REVIEW", "awaiting_verdict"
    expected = {"task_id": dtr["task_id"], "revision": dtr["revision"],
                "digest": dtr["authorization"]["approved_digest"], "run_id": run_id,
                "request_sha256": ledger_status["request_sha256"], "result_sha256": ledger_status["result_sha256"],
                "head_sha": runner_receipt["head_sha"], "tree_sha": runner_receipt["tree_sha"],
                "diff_sha256": runner_receipt["diff_sha256"], "ci_run_id": ci.get("ci_run_id"), "reviewer": reviewer}
    at = verdict.get("at", 0)
    if (verdict.get("keys") != expected or verdict.get("author") != reviewer or reviewer == executor
            or not (at > review[0].get("at", 0) and at > ci.get("at", 0))
            or verdict.get("verdict") not in ("PASS", "HOLD")):
        return "REVIEW", "verdict_rejected"
    if verdict["verdict"] == "HOLD":
        return "REVIEW", "hold:{}".format(verdict.get("reason"))
    return ("DONE" if dtr["kind"] == "docs" else "ACCEPTED"), "pass"


def reconcile(store, ledger, *, apply=True):
    """Read-only against Ledger: status() only, never reserve/dispatch/finish. Holds every claim."""
    try:
        snap = store.snapshot()
    except Blocked as error:
        return {"closed": error.code, "runs": []}
    runs = []
    for run_id, claim in sorted(snap["claims"].items()):
        if claim["state"] != "CLAIMED":
            continue
        try:
            state, reason = view_state(ledger.status(run_id))
        except LedgerError as error:
            if error.code in ("store_mismatch", "anchor_conflict"):
                if apply and snap["closed"] is None:
                    store.close("ledger_" + error.code)
                return {"closed": "ledger_" + error.code, "runs": runs}
            state, reason = ("BLOCKED", "not_dispatched") if error.code == "unknown_run" else ("UNCERTAIN", error.code)
        runs.append({"run_id": run_id, "state": state, "reason": reason, "held": True})
    return {"closed": snap["closed"], "runs": runs}


# 8. CLI (dry-run by default; no deliver, no token reading) ----------------------------------------------

def _read(path):
    return Path(path).read_bytes()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "plan", "claim", "heartbeat", "stop", "reconcile", "status"):
        p = sub.add_parser(name)
        if name in ("validate", "claim"):
            p.add_argument("--dtr", required=True)
            p.add_argument("--pin", required=True)
        if name in ("claim", "heartbeat", "stop", "reconcile", "status"):
            p.add_argument("--store", required=True)
            p.add_argument("--store-anchor", required=True)
        if name in ("claim", "heartbeat", "stop", "reconcile"):
            p.add_argument("--apply", action="store_true")
    sub.choices["plan"].add_argument("--dtr", action="append", required=True)
    sub.choices["plan"].add_argument("--snapshot", required=True)
    sub.choices["plan"].add_argument("--as-of", required=True)
    sub.choices["claim"].add_argument("--slot", required=True)
    sub.choices["claim"].add_argument("--init", action="store_true")
    sub.choices["heartbeat"].add_argument("--run-id", required=True)
    sub.choices["heartbeat"].add_argument("--fence", required=True, type=int)
    sub.choices["stop"].add_argument("--scope", required=True)
    sub.choices["reconcile"].add_argument("--ledger", required=True)
    sub.choices["reconcile"].add_argument("--ledger-anchor", required=True)
    args = parser.parse_args(argv)
    try:
        out = _run(args)
    except (Blocked, LedgerError) as error:
        out = {"state": "BLOCKED", "reason": error.code}
    except (OSError, ValueError):
        out = {"state": "BLOCKED", "reason": "input_error"}
    print(json.dumps(out, sort_keys=True, ensure_ascii=False))
    return 1 if out.get("state") == "BLOCKED" else 0


def _run(args):
    if args.command == "plan":
        snapshot = json.loads(_read(args.snapshot))
        as_of = timestamp(args.as_of)
        _check(as_of is not None, "invalid_as_of")
        queue, blocked, journal = compile_queue([load_dtr(_read(p)) for p in args.dtr], snapshot.get("main"))
        return {"queue": queue, "blocked": blocked, "journal": journal, "plan": build_plan(snapshot, queue, as_of)}
    if args.command in ("validate", "claim"):
        dtr, pin = load_dtr(_read(args.dtr)), json.loads(_read(args.pin))
        checked = verify_pin(dtr, pin)
        if args.command == "validate" or not args.apply:
            return dict(checked, dry_run=args.command == "claim")
    store = ClaimStore(args.store, args.store_anchor)
    if args.command == "status":
        snap = store.snapshot()
        return {"claims": snap["claims"], "stops": snap["stops"], "closed": snap["closed"], "markers": snap["markers"]}
    if args.command == "reconcile":
        return reconcile(store, Ledger(Path(args.ledger), Path(args.ledger_anchor)), apply=args.apply)
    if not args.apply:
        return {"state": "DRY_RUN", "command": args.command}
    if args.command == "claim":
        if args.init:
            store.initialize()
        return store.claim(dtr, args.slot)
    if args.command == "heartbeat":
        return {"lease_expires_at": store.heartbeat(args.run_id, args.fence)}
    store.set_stop(args.scope)
    return {"stop": args.scope}


if __name__ == "__main__":
    raise SystemExit(main())
