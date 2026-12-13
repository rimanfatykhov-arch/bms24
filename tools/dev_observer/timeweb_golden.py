#!/usr/bin/env python3
"""Verify the pinned CLI in a loopback-only Linux network namespace.

The default capture always refuses the request. With --positive, the broker
may send one POST to a second loopback server returning synthetic SSE.
"""

import argparse
from contextlib import closing, contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
from threading import Thread
import time

from runner import LIMIT, RESULT_SCHEMA, encoded
from test_timeweb_protocol import binding, limits, record, response
from timeweb_cli import launch_cli, profile_sha256, start_cli, stop_group
from timeweb_ledger import Ledger
from timeweb_protocol import (
    PINNED_CLI_SHA256, PINNED_CLI_VERSION, RESULT, SYNTHETIC_INSTRUCTIONS, SYNTHETIC_PROMPT,
    ProtocolError, canonical_json, project_request, projection_sha256, reserve_cost,
)
from timeweb_runner import ROUTE, FixtureBroker, joint_outcome, serve


GOLDEN_MODEL = "bdo-fixture-alpha"


def fixture():
    messages = [
        {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}
        for role, text in (("developer", SYNTHETIC_INSTRUCTIONS), ("user", SYNTHETIC_PROMPT))
    ]
    incoming = {"input": messages}
    profile = {**record(), "requested_model_id": GOLDEN_MODEL,
               "input_sha256": hashlib.sha256(canonical_json(incoming)).hexdigest()}
    expected = canonical_json({
        **incoming, "model": GOLDEN_MODEL, "stream": True, "store": False,
        "max_output_tokens": limits()["max_output"],
        "text": {"format": {"type": "json_schema", "name": "codex_output_schema",
                            "strict": True, "schema": RESULT_SCHEMA}},
    })
    return profile, expected


@contextmanager
def loopback(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def capture(rows):
    profile, expected = fixture()

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format, *_args):
            pass

        def handle_request(self):
            if self.command == "POST" and self.path == ROUTE:
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= LIMIT:
                        raise ValueError
                    raw = self.rfile.read(size)
                    body = json.loads(raw)
                    try:
                        projected = project_request(profile, limits(), raw)
                        projection = "accepted" if projected == expected else "unexpected_projection"
                    except ProtocolError as error:
                        projection = error.code
                    tools, includes = body.get("tools"), body.get("include")
                    row = {"route": "responses", "fields": sorted(body),
                           "model_matches": body.get("model") == GOLDEN_MODEL, "projection": projection,
                           "empty_tools": tools == [],
                           "tools_sha256": hashlib.sha256(canonical_json(tools)).hexdigest(),
                           "reasoning_sha256": hashlib.sha256(canonical_json(body.get("reasoning"))).hexdigest(),
                           "tools_count": len(tools) if isinstance(tools, list) else None,
                           "tool_choice": body.get("tool_choice") if body.get("tool_choice") in ("auto", "none") else None,
                           "reasoning_type": type(body.get("reasoning")).__name__,
                           "include_count": len(includes) if isinstance(includes, list) else None,
                           "includes_encrypted_reasoning": isinstance(includes, list) and
                           "reasoning.encrypted_content" in includes}
                    rows.append(row)
                except (ValueError, AttributeError, OSError):
                    rows.append({"route": "responses", "invalid_body": True})
            else:
                rows.append({"route": "unexpected", "method": "POST" if self.command == "POST" else "other"})
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET = do_CONNECT = handle_request

    with loopback(Handler) as port:
        yield port


@contextmanager
def fake_gateway(expected, profile, posts):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format, *_args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            received = self.rfile.read(size) if 0 < size <= LIMIT else b""
            exact = self.path == ROUTE and received == expected and not self.headers.get("Authorization")
            posts.append({"canonical_match": exact, "sha256": hashlib.sha256(received).hexdigest()})
            status, headers, body = response(profile) if exact else (422, {}, b"")
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with loopback(Handler) as port:
        yield port


def positive(cli, model, expected):
    posts = []
    with tempfile.TemporaryDirectory(prefix="bdo-c5-smoke-") as directory, fake_gateway(expected, model, posts) as port:
        root = Path(directory)
        scratch = root / "scratch"
        scratch.mkdir()
        ledger = Ledger(root / "control" / "ledger.sqlite", root / "anchor" / "anchor.sqlite")
        ledger.initialize()
        identity = {"run_id": "c5-smoke", "approval_id": "c5-synthetic",
                    "approval_sha256": hashlib.sha256(b"c5-synthetic").hexdigest(), "workspace": str(scratch),
                    "worker_id": "fixture-worker", "expires_at": int(time.time()) + 35}
        reserved = ledger.reserve(identity, reserve_cost(model, limits()))
        cutoff = time.monotonic() + 30

        def post(body):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
                connection.request("POST", ROUTE, body=body, headers={"Content-Type": "application/json"})
                upstream = connection.getresponse()
                return upstream.status, upstream.getheaders(), upstream.read(LIMIT + 1)

        broker = FixtureBroker(ledger, identity["run_id"], reserved["token"], model, limits(), cutoff, post)
        with serve(broker) as broker_port:
            outcome, stopped = launch_cli(cli, broker_port, GOLDEN_MODEL, reserved["token"], cutoff, scratch)
        evidence = joint_outcome(outcome, broker, {"binding": binding(model)})
        receipt = ledger.finish(identity["run_id"], evidence, stop_confirmed=stopped)
    exact = len(posts) == 1 and posts[0]["canonical_match"] and posts[0]["sha256"] == receipt.get("request_sha256")
    success = (exact and stopped and receipt["status"] == "REVIEW_READY" and receipt["result"] == RESULT
               and receipt["projection_sha256"] == projection_sha256())
    return {"status": "PASS" if success else "FAIL", "cli": outcome["status"], "cli_reason": outcome["reason"],
            "broker_failure": broker.failure, "group_stopped": stopped, "upstream_post_count": len(posts),
            "upstream_canonical_match": exact, "upstream_fields": sorted(json.loads(expected)) if exact else [],
            "receipt": receipt}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True, type=Path)
    parser.add_argument("--cli-sha256", required=True)
    parser.add_argument("--positive", action="store_true")
    args = parser.parse_args(argv)
    cli = args.cli.resolve(strict=True)
    with cli.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != args.cli_sha256 or actual != PINNED_CLI_SHA256:
        parser.error("CLI SHA256 mismatch")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        parser.error("loopback-only network namespace required")
    identity = {"cli_version": PINNED_CLI_VERSION, "cli_sha256": actual,
                "profile_sha256": profile_sha256(), "projection_sha256": projection_sha256()}
    if args.positive:
        result = positive(cli, *fixture())
        print(encoded({**identity, **result}).decode().strip())
        return 0 if result["status"] == "PASS" else 1
    rows = []
    with tempfile.TemporaryDirectory(prefix="bdo-golden-") as work, capture(rows) as port:
        cutoff = time.monotonic() + 30
        process, blocked = start_cli(cli, port, GOLDEN_MODEL, secrets.token_hex(32),
                                     cutoff, Path(work), stdout=subprocess.DEVNULL)
        if blocked:
            parser.error(process["reason"])
        try:
            exit_code = process.wait(timeout=max(0.001, cutoff - time.monotonic()))
        except subprocess.TimeoutExpired:
            exit_code = None
        finally:
            stopped = stop_group(process)
    observed = len(rows) == 1 and rows[0].get("model_matches", False)
    result = {**identity, "ingress": rows,
              "ingress_sha256": hashlib.sha256(encoded(rows)).hexdigest(),
              "cli_exit": exit_code, "c5_projection_compatible": observed and rows[0]["projection"] == "accepted",
              "group_stopped": stopped, "upstream_post_count": 0}
    print(encoded(result).decode().strip())
    return 0 if stopped and result["c5_projection_compatible"] and exit_code not in (0, None) else 1


if __name__ == "__main__":
    raise SystemExit(main())
