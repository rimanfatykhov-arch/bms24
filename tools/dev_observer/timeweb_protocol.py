"""Validate the BDO Timeweb CLI contract against a synthetic provider fixture."""

from copy import deepcopy
from datetime import date
import hashlib
import json
from math import isfinite
import re

from runner import CARD, LIMIT, RESULT_SCHEMA, SESSION


FAKE_ENDPOINT = "https://timeweb.fixture.invalid/v1/responses"
SYNTHETIC_PROMPT = (
    "Return JSON with the task and the sum of values in this synthetic card: " + json.dumps(CARD)
)
SYNTHETIC_INSTRUCTIONS = "Return one JSON object for this synthetic calculation."
PINNED_CLI_VERSION = "0.171.0-alpha.13.2"
PINNED_CLI_SHA256 = "13f4960291147ba63dca2508920962f97dccf8710e11cb931125048b5436e9b2"
RESULT = {"task": CARD["task"], "total": sum(CARD["values"])}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
SHA40 = re.compile(r"[0-9a-f]{40}")
SHA64 = re.compile(r"[0-9a-f]{64}")
MODEL_BINDING_FIELDS = {
    "provider", "protocol", "route", "requested_model_id", "actual_model_id", "model_approval_sha256"
}
RECORD_FIELDS = MODEL_BINDING_FIELDS | {
    "endpoint", "fallback", "upstream", "jurisdiction", "terms_ref", "tariff",
    "max_output_tokens", "input_sha256", "input_token_bound"
}
TARIFF_FIELDS = {
    "currency", "date", "source", "input_kopecks_per_million", "output_kopecks_per_million"
}
LIMIT_FIELDS = {"max_calls", "max_input", "max_output", "max_total", "max_kopecks"}
DISABLED_FIELDS = {
    "tools": [], "tool_choice": "none", "parallel_tool_calls": False, "include": [], "reasoning": None
}
REQUEST_FIELDS = {"model", "stream", "store", "text", "input"}
INPUT_FIELDS = ("input", "instructions")
REQUEST_OPTIONAL_FIELDS = {"instructions", "max_output_tokens"}
GOLDEN_FIELDS = set(DISABLED_FIELDS) | {"prompt_cache_key", "client_metadata"}
CLIENT_METADATA_FIELDS = {
    "root_turn_id", "session_id", "thread_id", "turn_id", "x-codex-installation-id",
    "x-codex-turn-metadata", "x-codex-window-id",
}
CLIENT_MESSAGE_ID = re.compile("msg_" + SESSION.pattern)
CLIENT_METADATA_MAX_CHARS = 4096
SERVICE_FIELDS = {"request_country", "access_programs"}
GOLDEN_OPTIONS = {
    "tool_choice": "auto", "parallel_tool_calls": True, "include": ["reasoning.encrypted_content"],
}
TOOLS_SHA256 = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
REASONING_SHA256 = "46f7c4181ee20025527d6d8982728a568fdd15ca8425e2965a2b2d7eff5275e2"
REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}
USAGE_FIELDS = {"input_tokens", "output_tokens", "total_tokens"}


class ProtocolError(ValueError):
    """Expose a fixed error code without reflecting request or response data."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _require(condition, code):
    if not condition:
        raise ProtocolError(code)


def canonical_json(value):
    """Return canonical bytes used to pin a registry record and an approved input."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def projection_sha256():
    return _digest({
        "cli_version": PINNED_CLI_VERSION, "cli_sha256": PINNED_CLI_SHA256,
        "required_fields": sorted(REQUEST_FIELDS), "approved_optional_fields": sorted(REQUEST_OPTIONAL_FIELDS),
        "discarded_golden_fields": sorted(GOLDEN_FIELDS), "presence_only_fields": sorted(SERVICE_FIELDS),
        "client_metadata_fields": sorted(CLIENT_METADATA_FIELDS),
        "client_metadata_value_max_chars": CLIENT_METADATA_MAX_CHARS,
        "cache_key_pattern": SESSION.pattern, "discarded_message_id_pattern": CLIENT_MESSAGE_ID.pattern,
        "disabled_options": DISABLED_FIELDS, "golden_options": GOLDEN_OPTIONS,
        "tools_sha256": TOOLS_SHA256, "reasoning_sha256": REASONING_SHA256,
        "reasoning_efforts": sorted(REASONING_EFFORTS), "reasoning_summary": "none",
        "upstream_fields": sorted(REQUEST_FIELDS | REQUEST_OPTIONAL_FIELDS),
    })


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _known_id(pattern, value):
    return _matches(pattern, value) and value.lower() != "unknown"


def _positive(value):
    return type(value) is int and value > 0


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _fields(value, required, optional=()):
    return isinstance(value, dict) and required <= value.keys() <= required.union(optional)


def _validate_record(record):
    _require(_fields(record, RECORD_FIELDS, {"reasoning_effort"}), "MODEL_RECORD_INVALID")
    _require(
        record["provider"] == "timeweb-gateway"
        and (record["route"], record["protocol"]) in (
            ("A", "responses"), ("B", "responses"), ("B", "chat_completions")
        )
        and record["endpoint"] == FAKE_ENDPOINT
        and record["fallback"] is False,
        "ROUTE_NOT_ALLOWED",
    )
    _require(
        all(_known_id(MODEL_ID, record[key]) for key in ("requested_model_id", "actual_model_id"))
        and all(_matches(SHA64, record[key]) for key in ("input_sha256", "model_approval_sha256"))
        and all(_text(record[key]) for key in ("upstream", "jurisdiction", "terms_ref"))
        and all(_positive(record[key]) for key in ("max_output_tokens", "input_token_bound"))
        and ("reasoning_effort" not in record or isinstance(record["reasoning_effort"], str)
             and record["reasoning_effort"] in REASONING_EFFORTS),
        "MODEL_RECORD_INVALID",
    )
    tariff = record["tariff"]
    _require(
        _fields(tariff, TARIFF_FIELDS)
        and tariff["currency"] == "RUB"
        and _text(tariff["source"])
        and all(_positive(tariff[key]) for key in ("input_kopecks_per_million", "output_kopecks_per_million")),
        "TARIFF_INVALID",
    )
    try:
        valid_date = date.fromisoformat(tariff["date"]).isoformat() == tariff["date"]
    except (ValueError, TypeError):
        valid_date = False
    _require(valid_date, "TARIFF_INVALID")


def select_profile(registry, binding):
    """Select the single approved record exactly pinned to the GO binding."""
    _require(
        _fields(binding, MODEL_BINDING_FIELDS | {"registry_commit", "registry_record_sha256"})
        and _matches(SHA40, binding["registry_commit"])
        and _matches(SHA64, binding["registry_record_sha256"]),
        "MODEL_BINDING_INVALID",
    )
    _require(
        _fields(registry, {"commit", "models"})
        and registry["commit"] == binding["registry_commit"]
        and isinstance(registry["models"], list),
        "REGISTRY_MISMATCH",
    )
    records = {}
    for record in registry["models"]:
        _validate_record(record)
        model_id = record["requested_model_id"]
        _require(model_id not in records, "MODEL_ID_DUPLICATE")
        records[model_id] = record
    _require(_matches(MODEL_ID, binding["requested_model_id"]), "MODEL_BINDING_INVALID")
    profile = records.get(binding["requested_model_id"])
    _require(profile is not None, "MODEL_NOT_APPROVED")
    _require(
        all(profile[key] == binding[key] for key in MODEL_BINDING_FIELDS)
        and _digest(profile) == binding["registry_record_sha256"],
        "MODEL_BINDING_MISMATCH",
    )
    _require(profile["route"] == "A", "ROUTE_NOT_ALLOWED")
    return deepcopy(profile)


def _cost(profile, input_tokens, output_tokens):
    tariff = profile["tariff"]
    subtotal = (
        input_tokens * tariff["input_kopecks_per_million"]
        + output_tokens * tariff["output_kopecks_per_million"]
    )
    return (subtotal + 999_999) // 1_000_000


def reserve_cost(profile, limits):
    """Calculate the worst approved charge in kopecks before sending anything."""
    _validate_record(profile)
    _require(profile["route"] == "A", "ROUTE_NOT_ALLOWED")
    _require(
        _fields(limits, LIMIT_FIELDS)
        and all(_positive(value) for value in limits.values())
        and limits["max_calls"] == 1,
        "LIMITS_INVALID",
    )
    _require(
        profile["input_token_bound"] <= limits["max_input"]
        and limits["max_output"] <= profile["max_output_tokens"]
        and limits["max_input"] + limits["max_output"] <= limits["max_total"],
        "TOKEN_BUDGET_EXCEEDED",
    )
    reserved = _cost(profile, limits["max_input"], limits["max_output"])
    _require(reserved <= limits["max_kopecks"], "COST_BUDGET_EXCEEDED")
    return reserved


def _unique_pairs(pairs):
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("duplicate key")
    return mapping


def _reject_constant(_constant):
    raise ValueError("invalid number")


def _finite_float(number):
    value = float(number)
    if not isfinite(value):
        raise ValueError("invalid number")
    return value


def _json_object(raw, code):
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        value = json.loads(raw, object_pairs_hook=_unique_pairs,
                           parse_constant=_reject_constant, parse_float=_finite_float)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError(code) from None
    _require(isinstance(value, dict), code)
    return value


def _approved_input(body):
    content = {key: body[key] for key in INPUT_FIELDS if key in body}
    if "instructions" in content:
        _require(_text(content["instructions"]), "INPUT_INVALID")
    supplied = content.get("input")
    if isinstance(supplied, str):
        _require(supplied == SYNTHETIC_PROMPT, "INPUT_NOT_SYNTHETIC")
        return content
    _require(isinstance(supplied, list) and bool(supplied), "INPUT_INVALID")
    messages = []
    for message in supplied:
        _require(
            _fields(message, {"type", "role", "content"}, {"id"})
            and message["type"] == "message"
            and message["role"] in ("developer", "system", "user")
            and isinstance(message["content"], list)
            and bool(message["content"])
            and all(_fields(part, {"type", "text"}) and part["type"] == "input_text" and _text(part["text"])
                    for part in message["content"]),
            "INPUT_INVALID",
        )
        if "id" in message:
            _require(_matches(CLIENT_MESSAGE_ID, message["id"]), "INPUT_MESSAGE_ID_INVALID")
        messages.append({key: message[key] for key in ("type", "role", "content")})
    _require(
        [message["content"] for message in messages if message["role"] == "user"]
        == [[{"type": "input_text", "text": SYNTHETIC_PROMPT}]],
        "INPUT_NOT_SYNTHETIC",
    )
    content["input"] = messages
    return content


def _validate_schema(text):
    _require(_fields(text, {"format"}), "SCHEMA_MISMATCH")
    output_format = text["format"]
    _require(
        _fields(output_format, {"type", "name", "strict", "schema"})
        and output_format["type"] == "json_schema"
        and output_format["name"] == "codex_output_schema"
        and output_format["strict"] is True
        and canonical_json(output_format["schema"]) == canonical_json(RESULT_SCHEMA),
        "SCHEMA_MISMATCH",
    )


def disabled_capabilities_only(body):
    return all(field not in body or (type(body[field]) is type(disabled) and body[field] == disabled)
               for field, disabled in DISABLED_FIELDS.items())


def _validate_golden_fields(body):
    if "tools" in body:
        _require(type(body["tools"]) is list and _digest(body["tools"]) == TOOLS_SHA256,
                 "CLI_CAPABILITY_NOT_ALLOWED")
    if "reasoning" in body and body["reasoning"] is not None:
        _require(type(body["reasoning"]) is dict and _digest(body["reasoning"]) == REASONING_SHA256,
                 "CLI_CAPABILITY_NOT_ALLOWED")
    for field, golden in GOLDEN_OPTIONS.items():
        if field in body:
            value = body[field]
            _require(type(value) is type(golden) and (value == golden or value == DISABLED_FIELDS[field]),
                     "CLI_CAPABILITY_NOT_ALLOWED")
    if "prompt_cache_key" in body:
        _require(_matches(SESSION, body["prompt_cache_key"]), "CLIENT_METADATA_INVALID")
    if "client_metadata" in body:
        metadata = body["client_metadata"]
        _require(_fields(metadata, set(), CLIENT_METADATA_FIELDS)
                 and all(isinstance(value, str) and 0 < len(value) <= CLIENT_METADATA_MAX_CHARS
                         for value in metadata.values()),
                 "CLIENT_METADATA_INVALID")


def project_request(profile, limits, raw, *, presence=None):
    """Validate CLI ingress and produce the exact fake upstream request body."""
    reserve_cost(profile, limits)
    _require(type(raw) is bytes and 0 < len(raw) <= LIMIT, "REQUEST_SIZE_INVALID")
    body = _json_object(raw, "REQUEST_JSON_INVALID")
    _require(
        _fields(body, REQUEST_FIELDS, REQUEST_OPTIONAL_FIELDS | GOLDEN_FIELDS | SERVICE_FIELDS),
        "REQUEST_FIELDS_INVALID",
    )
    _require(body["model"] == profile["requested_model_id"], "REQUEST_MODEL_MISMATCH")
    _require(body["stream"] is True and body["store"] is False, "STREAM_POLICY_VIOLATION")
    _validate_golden_fields(body)
    max_output = limits["max_output"]
    if "max_output_tokens" in body:
        _require(
            type(body["max_output_tokens"]) is int and body["max_output_tokens"] == max_output,
            "OUTPUT_CAP_MISMATCH",
        )
    _validate_schema(body["text"])
    approved_input = _approved_input(body)
    _require(_digest(approved_input) == profile["input_sha256"], "INPUT_BINDING_MISMATCH")
    projected = {
        **approved_input,
        "model": profile["requested_model_id"],
        "stream": True,
        "store": False,
        "max_output_tokens": max_output,
        "text": body["text"],
    }
    if "reasoning_effort" in profile:
        projected["reasoning"] = {"effort": profile["reasoning_effort"]}
    if presence is not None:
        presence.update(SERVICE_FIELDS.intersection(body))
    return canonical_json(projected)


def _response_headers(headers):
    if isinstance(headers, dict):
        headers = headers.items()
    else:
        _require(isinstance(headers, (tuple, list)), "RESPONSE_HEADERS_INVALID")
    values = {}
    for pair in headers:
        _require(
            isinstance(pair, (tuple, list)) and len(pair) == 2 and all(isinstance(part, str) for part in pair),
            "RESPONSE_HEADERS_INVALID",
        )
        name, value = pair
        name = name.lower()
        _require(name not in values and "\r" not in value and "\n" not in value, "RESPONSE_HEADERS_INVALID")
        values[name] = value.strip()
    return values


def _http_error(status, headers, body):
    if status == 422:
        if headers.get("content-type", "").lower() == "application/json":
            try:
                details = _json_object(body, "PROVIDER_REQUEST_REJECTED")
            except ProtocolError:
                details = {}
            if details == {"error": {"code": "KEY_LIMIT_EXHAUSTED"}}:
                raise ProtocolError("KEY_LIMIT_EXHAUSTED")
        raise ProtocolError("PROVIDER_REQUEST_REJECTED")
    raise ProtocolError({
        401: "CREDENTIAL_REJECTED",
        402: "FUNDS_UNAVAILABLE",
        403: "ACCESS_DENIED",
        429: "PROVIDER_RATE_LIMIT",
    }.get(status, "PROVIDER_HTTP_FAILURE"))


def _frames(body):
    try:
        wire = body.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        raise ProtocolError("STREAM_INVALID") from None
    _require(wire.endswith("\n\n") and "\r" not in wire, "STREAM_INVALID")
    for block in wire[:-2].split("\n\n"):
        lines = block.split("\n")
        _require(
            len(lines) == 2 and lines[0].startswith("event: ") and lines[1].startswith("data: "),
            "STREAM_FRAME_INVALID",
        )
        event = _json_object(lines[1][6:], "STREAM_JSON_INVALID")
        _require(event.get("type") == lines[0][7:], "STREAM_EVENT_MISMATCH")
        yield event


def _usage(value, limits):
    _require(_fields(value, USAGE_FIELDS, {"input_tokens_details", "output_tokens_details"}), "USAGE_INVALID")
    incoming, outgoing, total = (value[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
    _require(
        all(_positive(count) for count in (incoming, outgoing, total)) and incoming + outgoing == total,
        "USAGE_INVALID",
    )
    _require(
        incoming <= limits["max_input"] and outgoing <= limits["max_output"] and total <= limits["max_total"],
        "USAGE_OVER_LIMIT",
    )
    counts = {}
    for key, name, maximum in (
        ("input_tokens_details", "cached_tokens", incoming),
        ("output_tokens_details", "reasoning_tokens", outgoing),
    ):
        details = value.get(key)
        if details is None:
            count = 0
        else:
            _require(_fields(details, {name}), "USAGE_INVALID")
            count = details[name]
        _require(type(count) is int and 0 <= count <= maximum, "USAGE_INVALID")
        counts[name] = count
    return {"input_tokens": incoming, "output_tokens": outgoing, "total_tokens": total, **counts}


def _message(item, status):
    _require(
        _fields(item, {"type", "id", "role", "content"}, {"status"})
        and item["type"] == "message"
        and _matches(IDENTIFIER, item["id"])
        and item["role"] == "assistant"
        and item.get("status", status) == status
        and isinstance(item["content"], list),
        "OUTPUT_ITEM_INVALID",
    )
    return item["content"]


def _terminal_message(item):
    content = _message(item, "completed")
    _require(
        len(content) == 1 and _fields(content[0], {"type", "text"})
        and content[0]["type"] == "output_text" and _text(content[0]["text"]),
        "OUTPUT_TEXT_INVALID",
    )
    return content[0]["text"]


def _response_identity(response, wanted_model, status, response_id=None):
    required = {"id", "object", "model", "status", "output"}
    if status == "completed":
        required.add("usage")
    _require(
        _fields(response, required, {"end_turn"} if status == "completed" else ())
        and _matches(IDENTIFIER, response["id"])
        and (response_id is None or response["id"] == response_id)
        and response["object"] == "response"
        and response["status"] == status
        and isinstance(response["output"], list)
        and ("end_turn" not in response or response["end_turn"] is True),
        "RESPONSE_IDENTITY_INVALID",
    )
    _require(response["model"] == wanted_model, "RESPONSE_MODEL_MISMATCH")
    return response["id"]


def _reasoning_item(event, kind, expected_id=None):
    _require(_fields(event, {"type", "item", "output_index"})
             and event["type"] == kind and type(event["output_index"]) is int and event["output_index"] == 0,
             "REASONING_EVENT_INVALID")
    item = event["item"]
    _require(_fields(item, {"type", "id", "summary"})
             and item["type"] == "reasoning" and _matches(IDENTIFIER, item["id"])
             and (expected_id is None or item["id"] == expected_id), "REASONING_EVENT_INVALID")
    return item


def _summary_event(event, item_id, index, payload):
    _require(_fields(event, {"type", "item_id", "output_index", "summary_index", payload})
             and event["item_id"] == item_id
             and type(event["output_index"]) is int and event["output_index"] == 0
             and type(event["summary_index"]) is int and event["summary_index"] == index,
             "REASONING_EVENT_INVALID")
    return event[payload]


def _read_reasoning(first, frames):
    start = _reasoning_item(first, "response.output_item.added")
    _require(start["summary"] == [], "REASONING_EVENT_INVALID")
    item_id = start["id"]
    event = next(frames, None)
    summary = []
    while isinstance(event, dict) and event["type"] == "response.reasoning_summary_part.added":
        index = len(summary)
        _require(_summary_event(event, item_id, index, "part") == {"type": "summary_text", "text": ""},
                 "REASONING_EVENT_INVALID")
        chunks = []
        event = next(frames, None)
        while isinstance(event, dict) and event["type"] == "response.reasoning_summary_text.delta":
            chunk = _summary_event(event, item_id, index, "delta")
            _require(isinstance(chunk, str) and bool(chunk), "REASONING_EVENT_INVALID")
            chunks.append(chunk)
            event = next(frames, None)
        text = "".join(chunks)
        if isinstance(event, dict) and event["type"] == "response.reasoning_summary_text.done":
            _require(_summary_event(event, item_id, index, "text") == text, "REASONING_EVENT_INVALID")
            event = next(frames, None)
        part = {"type": "summary_text", "text": text}
        _require(isinstance(event, dict) and event["type"] == "response.reasoning_summary_part.done"
                 and _summary_event(event, item_id, index, "part") == part, "REASONING_EVENT_INVALID")
        summary.append(part)
        event = next(frames, None)
    item = _reasoning_item(event, "response.output_item.done", item_id)
    _require(item["summary"] == summary, "REASONING_EVENT_INVALID")
    return item, next(frames, None)


def _sse_response(profile, limits, body):
    frames = iter(_frames(body))
    first = next(frames, None)
    _require(_fields(first, {"type", "response"}) and first["type"] == "response.created", "CREATED_REQUIRED")
    wanted_model = profile["actual_model_id"]
    response_id = _response_identity(first["response"], wanted_model, "in_progress")
    _require(first["response"]["output"] == [], "CREATED_OUTPUT_NOT_EMPTY")
    event = next(frames, None)
    output = []
    if (isinstance(event, dict) and event["type"] == "response.output_item.added"
            and isinstance(event.get("item"), dict) and event["item"].get("type") == "reasoning"):
        _require("reasoning_effort" in profile, "REASONING_NOT_ALLOWED")
        reasoning, event = _read_reasoning(event, frames)
        output.append(reasoning)
    message_index = len(output)
    item_id = None
    if isinstance(event, dict) and event["type"] == "response.output_item.added":
        _require(
            _fields(event, {"type", "item", "output_index"})
            and type(event["output_index"]) is int and event["output_index"] == message_index
            and _message(event["item"], "in_progress") == [],
            "OUTPUT_ITEM_INVALID",
        )
        item_id = event["item"]["id"]
        event = next(frames, None)

    deltas = []
    while isinstance(event, dict) and event["type"] == "response.output_text.delta":
        _require(
            _fields(event, {"type", "item_id", "output_index", "content_index", "delta"})
            and _matches(IDENTIFIER, event["item_id"])
            and (item_id is None or event["item_id"] == item_id)
            and type(event["output_index"]) is int and event["output_index"] == message_index
            and type(event["content_index"]) is int and event["content_index"] == 0
            and isinstance(event["delta"], str) and bool(event["delta"]),
            "DELTA_INVALID",
        )
        item_id = event["item_id"]
        deltas.append(event["delta"])
        event = next(frames, None)

    _require(
        bool(deltas) and _fields(event, {"type", "item", "output_index"})
        and event["type"] == "response.output_item.done"
        and type(event["output_index"]) is int and event["output_index"] == message_index,
        "OUTPUT_ITEM_DONE_REQUIRED",
    )
    item = event["item"]
    message = _terminal_message(item)
    _require(item["id"] == item_id and message == "".join(deltas), "OUTPUT_TEXT_MISMATCH")
    output.append(item)

    terminal = next(frames, None)
    _require(
        _fields(terminal, {"type", "response"}) and terminal["type"] == "response.completed",
        "COMPLETED_REQUIRED",
    )
    response = terminal["response"]
    _response_identity(response, wanted_model, "completed", response_id)
    _require(response["output"] == output, "OUTPUT_TEXT_MISMATCH")
    _require(next(frames, None) is None, "STREAM_AFTER_TERMINAL")
    result = _json_object(message, "RESULT_INVALID")
    _require(result == RESULT and type(result["total"]) is int, "RESULT_MISMATCH")
    usage = _usage(response["usage"], limits)
    return result, usage, response_id


def parse_response(profile, limits, status, headers, body):
    """Validate the complete fake HTTP/SSE evidence and return a scrubbed receipt."""
    reserved = reserve_cost(profile, limits)
    _require(type(status) is int and 100 <= status <= 599, "HTTP_STATUS_INVALID")
    _require(type(body) is bytes and len(body) <= LIMIT, "RESPONSE_SIZE_INVALID")
    headers = _response_headers(headers)
    if status != 200:
        _http_error(status, headers, body)
    content_type = [part.strip() for part in headers.get("content-type", "").lower().split(";")]
    _require(
        content_type in (["text/event-stream"], ["text/event-stream", "charset=utf-8"]),
        "RESPONSE_MIME_INVALID",
    )
    _require(headers.get("x-timeweb-attempted-fallbacks") == "0", "FALLBACK_NOT_EXCLUDED")
    request_id = headers.get("x-fixture-request-id")
    _require(_known_id(IDENTIFIER, request_id), "PROVIDER_REQUEST_ID_UNKNOWN")
    result, usage, response_id = _sse_response(profile, limits, body)
    return {
        "result": result,
        "usage": usage,
        "requested_model_id": profile["requested_model_id"],
        "actual_model_id": profile["actual_model_id"],
        "provider_request_id": request_id,
        "response_id": response_id,
        "reserved_cost": reserved,
        "estimated_cost": _cost(profile, usage["input_tokens"], usage["output_tokens"]),
        "actual_cost": "UNKNOWN",
    }
