"""Loopback-only CLI transport for the synthetic Timeweb broker evaluation."""

import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import signal
import socket
import subprocess
from threading import Thread
import time

from runner import LIMIT, RESULT_SCHEMA, SESSION, encoded, process_output
from timeweb_protocol import SYNTHETIC_INSTRUCTIONS, SYNTHETIC_PROMPT, canonical_json, projection_sha256


PORT_PLACEHOLDER = "http://127.0.0.1:{port}/v1"
MAX_IDLE_SECONDS = 90
STOP_SECONDS = 5
DISABLED_FEATURES = (
    "shell_tool", "hooks", "enable_mcp_apps", "skill_search", "multi_agent", "multi_agent_v2",
    "view_image", "goals", "default_mode_request_user_input",
)
MODEL_CATALOG_ENTRY = {
    "slug": "{approved_model}", "display_name": "BDO fixture", "visibility": "hide",
    "supported_in_api": True, "priority": 0, "shell_type": "disabled",
    "default_reasoning_level": "none",
    "supported_reasoning_levels": [{"effort": "none", "description": "Synthetic fixture"}],
    "base_instructions": SYNTHETIC_INSTRUCTIONS, "support_verbosity": False,
    "supports_reasoning_summary_parameter": False, "truncation_policy": {"mode": "tokens", "limit": 4096},
    "context_window": 4096, "input_modalities": ["text"], "experimental_supported_tools": [],
}


def profile_settings():
    return {
        "model_provider": "bdo_fixture",
        "model": "{approved_model}",
        "model_catalog_json": "{fixture_catalog_file}",
        "model_providers.bdo_fixture.name": "BDO fixture",
        "model_providers.bdo_fixture.base_url": PORT_PLACEHOLDER,
        "model_providers.bdo_fixture.env_key": "BDO_FIXTURE_TOKEN",
        "model_providers.bdo_fixture.wire_api": "responses",
        "model_providers.bdo_fixture.request_max_retries": 0,
        "model_providers.bdo_fixture.stream_max_retries": 0,
        "model_providers.bdo_fixture.supports_websockets": False,
        "model_providers.bdo_fixture.requires_openai_auth": False,
        "model_providers.bdo_fixture.stream_idle_timeout_ms": 90_000,
        "approval_policy": "never",
        "web_search": "disabled",
        "tools.experimental_request_user_input.enabled": False,
        "include_environment_context": False,
        "include_permissions_instructions": False,
        "include_apps_instructions": False,
        "include_collaboration_mode_instructions": False,
        "skills.include_instructions": False,
        "instructions": SYNTHETIC_INSTRUCTIONS,
        "model_reasoning_effort": "none",
        "model_reasoning_summary": "none",
    }


def profile_sha256():
    return hashlib.sha256(canonical_json({
        "settings": profile_settings(), "disabled_features": DISABLED_FEATURES,
        "fixture_catalog_entry": MODEL_CATALOG_ENTRY, "projection_sha256": projection_sha256(),
    })).hexdigest()


def cli_arguments(cli, port, model, schema):
    settings = profile_settings()
    settings["model"] = model
    settings["model_catalog_json"] = str(schema.with_name("models.fixture.json"))
    settings["model_providers.bdo_fixture.base_url"] = PORT_PLACEHOLDER.format(port=port)
    argv = [str(cli), "exec", "--ignore-user-config", "--strict-config", "--ephemeral",
            "--skip-git-repo-check", "--json", "--sandbox", "read-only", "--output-schema", str(schema)]
    for feature in DISABLED_FEATURES:
        argv.extend(("--disable", feature))
    for name, value in settings.items():
        argv.extend(("-c", name + "=" + json.dumps(value)))
    argv.append(SYNTHETIC_PROMPT)
    return argv


def decode(raw):
    def unique(pairs):
        value = dict(pairs)
        if len(pairs) != len(value):
            raise ValueError("duplicate key")
        return value

    return json.loads(raw, object_pairs_hook=unique)


def group_empty(group_id):
    """Inspect Linux process state. Reaped processes and zombies cannot do more work."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if int(fields[2]) == group_id and fields[0] not in ("Z", "X"):
            return False
    return True


def stop_group(process, *, seconds=STOP_SECONDS):
    """Stop the disposable offline process group, including surviving descendants."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        return False
    stop_at = time.monotonic() + seconds
    try:
        process.wait(timeout=seconds)
        while not group_empty(process.pid):
            if time.monotonic() >= stop_at:
                return False
            time.sleep(0.01)
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return False
    return True


def read_events(process, cutoff, *, idle_seconds=MAX_IDLE_SECONDS):
    events = Queue(maxsize=16)
    reader = Thread(target=process_output, args=(process.stdout, events), daemon=True)
    reader.start()
    session = None
    result = None
    completed = False
    size = 0
    idle_at = time.monotonic() + idle_seconds
    try:
        while True:
            remaining = min(idle_at, cutoff) - time.monotonic()
            if remaining <= 0:
                raise Empty
            raw = events.get(timeout=remaining)
            if raw is None:
                if completed and process.wait(timeout=max(0.001, cutoff - time.monotonic())) == 0:
                    return {"status": "REVIEW_READY", "reason": "cli_completed", "session_id": session,
                            "result": result}
                return {"status": "FAILED", "reason": "cli_no_successful_exit"}
            size += len(raw)
            if completed or size > LIMIT:
                return {"status": "FAILED", "reason": "cli_event_after_terminal_or_limit"}
            event = decode(raw)
            kind = event.get("type")
            if kind == "heartbeat":
                continue
            if kind == "thread.started":
                value = event.get("thread_id")
                if session is not None or not isinstance(value, str) or not SESSION.fullmatch(value):
                    return {"status": "FAILED", "reason": "cli_invalid_session"}
                session = value
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event.get("item", {})
                if not session or item.get("type") not in ("agent_message", "reasoning"):
                    return {"status": "FAILED", "reason": "cli_unexpected_action"}
                if kind == "item.completed" and item["type"] == "agent_message":
                    if result is not None:
                        return {"status": "FAILED", "reason": "cli_duplicate_result"}
                    result = decode(item["text"])
            elif kind == "turn.completed" and session and result is not None:
                completed = True
            elif kind != "turn.started" or not session:
                return {"status": "FAILED", "reason": "cli_unexpected_event"}
            idle_at = time.monotonic() + idle_seconds
    except (Empty, subprocess.TimeoutExpired):
        return {"status": "TIMED_OUT", "reason": "cli_deadline"}
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return {"status": "FAILED", "reason": "cli_invalid_json"}


def start_cli(cli, port, model, token, cutoff, scratch, *, stdout=subprocess.PIPE):
    # The reviewed binary may do discovery before inference. Enforce isolation even
    # with a bad CLI config. The test namespace is created by the caller.
    if os.name != "posix" or {name for _, name in socket.if_nameindex()} != {"lo"}:
        return {"status": "BLOCKED", "reason": "loopback_namespace_required"}, True
    path = scratch / "response.schema.json"
    path.write_bytes(encoded(RESULT_SCHEMA))
    # Resolve approved synthetic model IDs locally instead of accepting a generic catalog fallback.
    catalog = {"models": [{**MODEL_CATALOG_ENTRY, "slug": model}]}
    path.with_name("models.fixture.json").write_bytes(encoded(catalog))
    home = scratch / "home"
    home.mkdir(mode=0o700)
    env = {"HOME": str(home), "CODEX_HOME": str(home), "PATH": os.defpath,
           "TMPDIR": str(scratch), "BDO_FIXTURE_TOKEN": token, "RUST_LOG": "off"}
    if time.monotonic() >= cutoff:
        return {"status": "BLOCKED", "reason": "cli_deadline"}, True
    try:
        process = subprocess.Popen(cli_arguments(cli, port, model, path), cwd=scratch, env=env,
                                   stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return {"status": "FAILED", "reason": "cli_spawn_failed"}, True
    return process, False


def launch_cli(cli, port, model, token, cutoff, scratch):
    process, blocked = start_cli(cli, port, model, token, cutoff, scratch)
    if blocked:
        return process, True
    try:
        outcome = read_events(process, cutoff)
    finally:
        stopped = stop_group(process)
        if stopped:
            process.stdout.close()
    return outcome, stopped
