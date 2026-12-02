#!/usr/bin/env python3
"""Fingerprint one real CLI request in a loopback-only network namespace.

The capture replies with a fixed refusal. It has no upstream connection.
Only field names and the reviewed C5 compatibility discriminators are emitted.
"""

import argparse
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
from threading import Thread
import time

from runner import LIMIT, encoded
from test_timeweb_protocol import limits, record
from timeweb_cli import start_cli, stop_group
from timeweb_protocol import ProtocolError, project_request


GOLDEN_MODEL = "bdo-fixture-alpha"


@contextmanager
def capture(rows):
    profile = record()
    profile["requested_model_id"] = GOLDEN_MODEL

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format, *_args):
            pass

        def handle_request(self):
            if self.command == "POST" and self.path == "/v1/responses":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= LIMIT:
                        raise ValueError
                    raw = self.rfile.read(size)
                    body = json.loads(raw)
                    try:
                        project_request(profile, limits(), raw)
                        projection = "accepted"
                    except ProtocolError as error:
                        projection = error.code
                    tools, includes = body.get("tools"), body.get("include")
                    row = {"route": "responses", "fields": sorted(body),
                           "model_matches": body.get("model") == GOLDEN_MODEL, "projection": projection,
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

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True, type=Path)
    parser.add_argument("--cli-sha256", required=True)
    args = parser.parse_args(argv)
    cli = args.cli.resolve(strict=True)
    with cli.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != args.cli_sha256:
        parser.error("CLI SHA256 mismatch")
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
    compatible = None
    if observed:
        row = rows[0]
        compatible = (row["tools_count"] in (None, 0) and row["tool_choice"] in (None, "none")
                      and row["reasoning_type"] == "NoneType" and row["include_count"] in (None, 0))
    result = {"cli_sha256": actual, "ingress": rows,
              "ingress_sha256": hashlib.sha256(encoded(rows)).hexdigest(),
              "cli_exit": exit_code, "c5_tool_and_reasoning_compatible": compatible,
              "group_stopped": stopped, "upstream_post_count": 0}
    print(encoded(result).decode().strip())
    return 0 if stopped and observed and exit_code not in (0, None) else 1


if __name__ == "__main__":
    raise SystemExit(main())
