"""Durable, network-free Control ledger for the explicit Timeweb pilot."""

from contextlib import closing, contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from runner import CARD, encoded
from timeweb_protocol import SERVICE_FIELDS


IDENTITY = {"run_id", "approval_id", "approval_sha256", "workspace", "worker_id", "expires_at"}
ACTIVE = {"STARTING", "SENT", "RECOVERY_REQUIRED"}
OUTCOMES = {"REVIEW_READY", "BLOCKED", "FAILED", "TIMED_OUT", "RECOVERY_REQUIRED"}
REASONS = {
    "review_ready", "verified", "completed", "blocked", "failed", "timed_out", "invalid_result",
    "prelaunch_recheck_failed", "workspace_integrity_changed", "stop_unconfirmed", "dispatch_failed",
    "dispatch_outcome_unknown", "recovery_required", "deadline_expired", "provider_rejected",
    "synthetic_verified", "cli_not_completed", "cli_and_broker_evidence_mismatch", "runner_failed",
}
PROVIDER_ERROR_CODES = {
    "CREDENTIAL_REJECTED", "FUNDS_UNAVAILABLE", "ACCESS_DENIED", "KEY_LIMIT_EXHAUSTED",
    "PROVIDER_REQUEST_REJECTED", "PROVIDER_RATE_LIMIT", "PROVIDER_HTTP_FAILURE",
}
EMPTY_DIGEST = "0" * 64
MAX_REQUEST = 1024 * 1024
MAX_SECONDS = 600
ID_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
SHA_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
REGISTRY_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
USAGE_FIELDS = {"input_tokens", "output_tokens", "total_tokens", "cached_tokens", "reasoning_tokens"}


class LedgerError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _require(condition, code):
    if not condition:
        raise LedgerError(code)


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _identifier(value):
    return type(value) is str and ID_PATTERN.fullmatch(value) is not None


def _sha256(value):
    return type(value) is str and SHA_PATTERN.fullmatch(value) is not None


def _model(value):
    return type(value) is str and MODEL_PATTERN.fullmatch(value) is not None


def _count(value):
    return type(value) is int and 0 <= value < 2**63


def _provider_receipt(value, cost):
    _require(type(value) is dict, "invalid_evidence")
    receipt = {key: value.get(key) for key in (
        "requested_model_id", "actual_model_id", "provider_request_id", "response_id",
        "reserved_cost", "estimated_cost", "actual_cost",
    )}
    _require(_model(receipt["requested_model_id"]) and _model(receipt["actual_model_id"])
             and _identifier(receipt["provider_request_id"]) and _identifier(receipt["response_id"])
             and _count(receipt["reserved_cost"]) and receipt["reserved_cost"] == cost
             and _count(receipt["estimated_cost"]) and receipt["estimated_cost"] <= cost
             and receipt["actual_cost"] == "UNKNOWN", "invalid_evidence")
    usage = value.get("usage")
    _require(type(usage) is dict, "invalid_evidence")
    counts = {key: usage.get(key) for key in USAGE_FIELDS}
    _require(all(_count(count) for count in counts.values())
             and counts["input_tokens"] + counts["output_tokens"] == counts["total_tokens"]
             and counts["cached_tokens"] <= counts["input_tokens"]
             and counts["reasoning_tokens"] <= counts["output_tokens"], "invalid_evidence")
    receipt["usage"] = counts
    return receipt


def _success_details(evidence, result_hash, cost):
    details = {"result_sha256": result_hash}
    validators = {"session_id": _identifier, "requested_model_id": _model,
                  "registry_record_sha256": _sha256,
                  "registry_commit": lambda value: type(value) is str and REGISTRY_COMMIT.fullmatch(value)}
    for key, validate in validators.items():
        if key in evidence:
            _require(validate(evidence[key]), "invalid_evidence")
            details[key] = evidence[key]
    if "result" in evidence:
        result = evidence["result"]
        expected = {"task": CARD["task"], "total": sum(CARD["values"])}
        _require(type(result) is dict and type(result.get("total")) is int and result == expected
                 and _sha(encoded(result)) == result_hash, "invalid_evidence")
        details["result"] = expected
    if "provider" in evidence:
        provider = _provider_receipt(evidence["provider"], cost)
        _require(provider["requested_model_id"] == details.get("requested_model_id"), "invalid_evidence")
        details["provider"] = provider
    return details


class Ledger:
    def __init__(self, control: Path, anchor: Path, *, clock=time.time):
        self.control = Path(control).absolute()
        self.anchor = Path(anchor).absolute()
        self._lock_path = self.control.with_name(self.control.name + ".lock")
        self._clock = clock
        self._issued = set()
        self._returned = set()

    def _view(self, run):
        if "receipt" in run:
            return dict(run["receipt"])
        if run["state"] == "SENT":
            return {"status": "RECOVERY_REQUIRED", "reason": "dispatch_outcome_unknown"}
        if run["state"] == "STARTING" and run["identity"]["run_id"] not in self._issued:
            return {"status": "RECOVERY_REQUIRED", "reason": "start_outcome_unknown"}
        return {"status": run["state"]}

    def _check_paths(self):
        try:
            _require(self.anchor != self.control.parent and self.control.parent not in self.anchor.parents,
                     "anchor_inside_control_snapshot")
            for path in (self.control, self.anchor, self._lock_path):
                _require(not path.is_symlink() and path.resolve() == path, "invalid_store_path")
            if self.control.is_file() and self.anchor.is_file():
                _require(not self.control.samefile(self.anchor), "invalid_store_path")
        except (OSError, RuntimeError):
            raise LedgerError("invalid_store_path") from None

    @contextmanager
    def _connect(self, path):
        _require(path.is_file(), "store_missing")
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as store:
                store.execute("PRAGMA synchronous = FULL")
                store.execute("PRAGMA trusted_schema = OFF")
                yield store
        except (sqlite3.Error, OSError):
            raise LedgerError("store_unavailable") from None

    def initialize(self):
        """Explicit bootstrap. Refuse even a partially initialized pair."""
        self._check_paths()
        _require(not any(p.exists() for p in (self.control, self.anchor, self._lock_path)),
                 "already_initialized")
        try:
            self.control.parent.mkdir(parents=True, exist_ok=True)
            self.anchor.parent.mkdir(parents=True, exist_ok=True)
            self._check_paths()
            with self._lock_path.open("xb") as stream:
                stream.write(b"\0")
                stream.flush()
                os.fsync(stream.fileno())
            for path in (self.control, self.anchor):
                with path.open("xb"):
                    pass
        except OSError:
            raise LedgerError("bootstrap_failed") from None
        epoch = secrets.token_hex(16)
        with self._connect(self.control) as control, control:
            control.execute("CREATE TABLE epoch (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
            control.execute("CREATE TABLE transitions (sequence INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
            control.execute("INSERT INTO epoch VALUES(1, ?)", (epoch,))
        with self._connect(self.anchor) as anchor, anchor:
            anchor.execute("CREATE TABLE checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), "
                           "epoch TEXT NOT NULL, sequence INTEGER NOT NULL, digest TEXT NOT NULL)")
            anchor.execute("INSERT INTO checkpoint VALUES(1, ?, 0, ?)", (epoch, EMPTY_DIGEST))

    @contextmanager
    def _locked(self):
        self._check_paths()
        try:
            stream = self._lock_path.open("r+b")
        except OSError:
            raise LedgerError("store_missing") from None
        with stream:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise LedgerError("control_busy") from None
            with self._connect(self.control) as control, self._connect(self.anchor) as anchor:
                yield control, anchor

    @staticmethod
    def _load(control, anchor):
        """Recompute the Control checkpoint instead of trusting a cached head."""
        epoch = control.execute("SELECT value FROM epoch WHERE id=1").fetchone()
        expected = anchor.execute("SELECT epoch,sequence,digest FROM checkpoint WHERE id=1").fetchone()
        _require(epoch is not None and expected is not None, "store_mismatch")
        digest = EMPTY_DIGEST
        sequence = 0
        runs = {}
        try:
            for row, payload in control.execute("SELECT sequence,payload FROM transitions ORDER BY sequence"):
                sequence += 1
                _require(row == sequence and isinstance(payload, bytes), "store_mismatch")
                run = json.loads(payload)
                runs[run["identity"]["run_id"]] = run
                digest = _sha(bytes.fromhex(digest) + payload)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise LedgerError("store_mismatch") from None
        _require((epoch[0], sequence, digest) == expected, "store_mismatch")
        return expected, runs

    def _append(self, control, anchor, checkpoint, run):
        """Acknowledge this transition only once both independent commits succeed."""
        epoch, sequence, digest = checkpoint
        payload = _bytes(run)
        next_digest = _sha(bytes.fromhex(digest) + payload)
        with control:
            control.execute("INSERT INTO transitions VALUES(?, ?)", (sequence + 1, payload))
        self._advance(anchor, checkpoint, next_digest)

    @staticmethod
    def _advance(anchor, checkpoint, next_digest):
        epoch, sequence, digest = checkpoint
        with anchor:
            changed = anchor.execute(
                "UPDATE checkpoint SET sequence=?, digest=? WHERE id=1 AND epoch=? AND sequence=? AND digest=?",
                (sequence + 1, next_digest, epoch, sequence, digest),
            ).rowcount
            _require(changed == 1, "anchor_conflict")

    def reserve(self, identity: dict, cost_kopecks: int) -> dict:
        _require(type(identity) is dict and identity.keys() == IDENTITY, "invalid_identity")
        identity = dict(identity)
        expiry = identity["expires_at"]
        _require(all(_identifier(identity[key]) for key in ("run_id", "approval_id", "worker_id"))
                 and _sha256(identity["approval_sha256"])
                 and type(identity["workspace"]) is str and 0 < len(identity["workspace"]) <= 4096
                 and "\0" not in identity["workspace"] and type(expiry) in (int, float)
                 and 0 < expiry < 2**53, "invalid_identity")
        identity["workspace"] = _sha(_bytes(identity["workspace"]))
        _require(_count(cost_kopecks), "invalid_cost")
        with self._locked() as (control, anchor):
            checkpoint, runs = self._load(control, anchor)
            current = runs.get(identity["run_id"])
            if current is not None:
                _require(current["identity"] == identity and current["cost"] == cost_kopecks, "approval_conflict")
                return self._view(current)
            for run in runs.values():
                previous = run["identity"]
                _require(previous["approval_id"] != identity["approval_id"]
                         and previous["approval_sha256"] != identity["approval_sha256"], "approval_conflict")
                _require(previous["workspace"] != identity["workspace"] or run["state"] not in ACTIVE,
                         "workspace_busy")
            now = self._clock()
            _require(now < expiry, "deadline_expired")
            token = secrets.token_urlsafe(32)
            run = {"identity": identity, "cost": cost_kopecks, "state": "STARTING",
                   "deadline": min(expiry, now + MAX_SECONDS),
                   "token_sha256": _sha(token.encode("ascii"))}
            self._append(control, anchor, checkpoint, run)
            self._issued.add(identity["run_id"])
            return {"status": "STARTING", "token": token}

    def dispatch(self, run_id, token, request_bytes: bytes, send, *, projection=None):
        _require(_identifier(run_id) and _identifier(token), "permit_denied")
        _require(type(request_bytes) is bytes and 0 < len(request_bytes) <= MAX_REQUEST and callable(send),
                 "invalid_request")
        if projection is not None:
            _require(type(projection) is dict and set(projection) == {"projection_sha256", "service_fields_present"}
                     and _sha256(projection["projection_sha256"]), "invalid_evidence")
            fields = projection["service_fields_present"]
            _require(type(fields) is list and all(type(field) is str and field in SERVICE_FIELDS for field in fields)
                     and fields == sorted(set(fields)), "invalid_evidence")
            projection = {"projection_sha256": projection["projection_sha256"], "service_fields_present": fields.copy()}
        with self._locked() as (control, anchor):
            checkpoint, runs = self._load(control, anchor)
            run = runs.get(run_id)
            _require(run is not None and run["state"] == "STARTING" and run_id in self._issued
                     and hmac.compare_digest(run["token_sha256"], _sha(token.encode("ascii"))), "permit_denied")
            expiry = run["deadline"]
            _require(self._clock() < expiry, "deadline_expired")
            run = dict(run, state="SENT", request_sha256=_sha(request_bytes))
            if projection is not None:
                run["projection"] = projection
            self._append(control, anchor, checkpoint, run)
            self._issued.discard(run_id)
            _require(self._clock() < expiry, "deadline_expired")
            try:
                result = send()
            except Exception:
                raise LedgerError("dispatch_failed") from None
            self._returned.add(run_id)
            return result

    def finish(self, run_id, evidence: dict, *, stop_confirmed: bool) -> dict:
        _require(_identifier(run_id) and type(stop_confirmed) is bool and type(evidence) is dict,
                 "invalid_evidence")
        status = evidence.get("status")
        reason = evidence.get("reason")
        _require(type(status) is str and status in OUTCOMES and type(reason) is str, "invalid_evidence")
        provider_error = reason if reason in PROVIDER_ERROR_CODES else None
        result_hash = evidence.get("result_sha256")
        _require(result_hash is None or _sha256(result_hash), "invalid_evidence")
        with self._locked() as (control, anchor):
            checkpoint, runs = self._load(control, anchor)
            run = runs.get(run_id)
            _require(run is not None, "unknown_run")
            previous = run.get("receipt")
            sent = "request_sha256" in run
            finished_successfully = previous is not None and previous["status"] == "REVIEW_READY"
            success = (status == "REVIEW_READY" and sent and _sha256(result_hash)
                       and (run_id in self._returned or finished_successfully))
            if not stop_confirmed:
                status, reason = "RECOVERY_REQUIRED", "stop_unconfirmed"
            elif sent and not success:
                status, reason = "RECOVERY_REQUIRED", "dispatch_outcome_unknown"
            elif status == "REVIEW_READY" and not success:
                raise LedgerError("invalid_evidence")
            identity = run["identity"]
            receipt = {"status": status, "reason": reason if reason in REASONS else status.lower(),
                       "run_id": run_id, "approval_id": identity["approval_id"],
                       "approval_sha256": identity["approval_sha256"], "reserved_cost_kopecks": run["cost"],
                       "worker_id": identity["worker_id"], "stop_confirmed": stop_confirmed}
            if success and stop_confirmed:
                receipt.update(_success_details(evidence, result_hash, run["cost"]))
            if sent:
                receipt["request_sha256"] = run["request_sha256"]
                receipt.update(run.get("projection", {}))
                if provider_error is not None and not success:
                    receipt["provider_error_code"] = provider_error
            if previous is not None:
                _require(previous == receipt, "receipt_conflict")
                return dict(previous)
            run = dict(run, state=status, receipt=receipt)
            self._append(control, anchor, checkpoint, run)
            self._issued.discard(run_id)
            self._returned.discard(run_id)
            return dict(receipt)

    def status(self, run_id) -> dict:
        _require(_identifier(run_id), "unknown_run")
        with self._locked() as (control, anchor):
            _, runs = self._load(control, anchor)
            _require(run_id in runs, "unknown_run")
            return self._view(runs[run_id])
