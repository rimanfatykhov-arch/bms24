"""Synthetic contract tests for the BDO Timeweb CLI broker."""

from copy import deepcopy
from hashlib import sha256
import json
import unittest

from runner import LIMIT, RESULT_SCHEMA
from timeweb_protocol import (
    FAKE_ENDPOINT, RESULT, SYNTHETIC_INSTRUCTIONS, SYNTHETIC_PROMPT, ProtocolError, canonical_json, disabled_capabilities_only,
    parse_response, project_request, reserve_cost, select_profile,
)


def input_fields():
    return {
        "instructions": SYNTHETIC_INSTRUCTIONS,
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": SYNTHETIC_PROMPT}]}],
    }


def record():
    return {
        "provider": "timeweb-gateway",
        "protocol": "responses",
        "route": "A",
        "requested_model_id": "fixture/sum-v1",
        "actual_model_id": "fixture/sum-v1-resolved",
        "model_approval_sha256": "a" * 64,
        "endpoint": FAKE_ENDPOINT,
        "fallback": False,
        "upstream": "Synthetic upstream",
        "jurisdiction": "Synthetic jurisdiction",
        "terms_ref": "fixture-terms-v1",
        "tariff": {"currency": "RUB", "date": "2026-12-02", "source": "fixture-tariff-v1",
                   "input_kopecks_per_million": 2_500, "output_kopecks_per_million": 12_500},
        "max_output_tokens": 512,
        "input_sha256": sha256(canonical_json(input_fields())).hexdigest(),
        "input_token_bound": 120,
    }


def registry():
    return {"commit": "b" * 40, "models": [record()]}


def binding(model=None):
    if model is None:
        model = record()
    fields = ("provider", "protocol", "route", "requested_model_id", "actual_model_id", "model_approval_sha256")
    return {
        **{key: model[key] for key in fields},
        "registry_commit": "b" * 40,
        "registry_record_sha256": sha256(canonical_json(model)).hexdigest(),
    }


def limits():
    return {"max_calls": 1, "max_input": 256, "max_output": 200, "max_total": 456, "max_kopecks": 4}


def request(model=None):
    if model is None:
        model = record()
    return canonical_json({
        **input_fields(),
        "model": model["requested_model_id"],
        "stream": True,
        "store": False,
        "reasoning": None,
        "tools": [],
        "tool_choice": "none",
        "parallel_tool_calls": False,
        "include": [],
        "text": {"format": {"type": "json_schema", "name": "codex_output_schema",
                            "strict": True, "schema": RESULT_SCHEMA}},
    })


def golden_request(model=None):
    return {
        **json.loads(request(model)), "tool_choice": "auto", "parallel_tool_calls": True,
        "include": ["reasoning.encrypted_content"], "reasoning": {"effort": "none"},
        "prompt_cache_key": "12345678-1234-1234-1234-123456789abc",
        "client_metadata": {"thread_id": "12345678-1234-1234-1234-123456789abc"},
    }


def rejected_golden_requests(model=None):
    cases = (
        ("tools", [{"type": "function", "name": "fixture_sentinel"}], "CLI_CAPABILITY_NOT_ALLOWED"),
        ("tools", {}, "CLI_CAPABILITY_NOT_ALLOWED"),
        ("tool_choice", "required", "CLI_CAPABILITY_NOT_ALLOWED"),
        ("parallel_tool_calls", 1, "CLI_CAPABILITY_NOT_ALLOWED"),
        ("reasoning", {"effort": "none", "summary": "auto"}, "CLI_CAPABILITY_NOT_ALLOWED"),
        ("include", ["reasoning.encrypted_content", "unknown"], "CLI_CAPABILITY_NOT_ALLOWED"),
        ("prompt_cache_key", "fixture_canary", "CLIENT_METADATA_INVALID"),
        ("client_metadata", {"unknown": "fixture_canary"}, "CLIENT_METADATA_INVALID"),
        ("client_metadata", {"thread_id": {}}, "CLIENT_METADATA_INVALID"),
        *((key, "fixture_canary", "REQUEST_FIELDS_INVALID") for key in (
            "previous_response_id", "metadata", "user", "service_tier", "truncation", "background", "stream_options"
        )),
    )
    for key, value, code in cases:
        yield key, {**golden_request(model), key: value}, code
    broken = golden_request(model)
    broken["input"][0]["id"] = "fixture_canary"
    yield "message_id", broken, "INPUT_MESSAGE_ID_INVALID"


def response_events(model=None, output=None):
    if model is None:
        model = record()
    if output is None:
        output = canonical_json(RESULT).decode("utf-8")
    created = {
        "id": "resp_fixture_01", "object": "response", "model": model["actual_model_id"],
        "status": "in_progress", "output": [],
    }
    item = {
        "id": "msg_fixture_01", "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": output}],
    }
    delta = {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0, "content_index": 0}
    return [
        {"type": "response.created", "response": created},
        {"type": "response.output_item.added", "output_index": 0,
         "item": {**item, "status": "in_progress", "content": []}},
        {**delta, "delta": output[:15]},
        {**delta, "delta": output[15:]},
        {"type": "response.output_item.done", "output_index": 0, "item": deepcopy(item)},
        {"type": "response.completed",
         "response": {**created, "status": "completed", "output": [item],
                      "usage": {"input_tokens": 140, "output_tokens": 30, "total_tokens": 170,
                                "input_tokens_details": {"cached_tokens": 0},
                                "output_tokens_details": {"reasoning_tokens": 12}}}},
    ]


def sse(events):
    return b"".join(
        b"event: " + event["type"].encode("ascii") + b"\ndata: " + canonical_json(event) + b"\n\n"
        for event in events
    )


def response(model=None):
    return 200, {
        "Content-Type": "text/event-stream; charset=utf-8",
        "X-Timeweb-Attempted-Fallbacks": "0",
        "X-Fixture-Request-Id": "fixture_request_01",
    }, sse(response_events(model))


class TimewebProtocolTest(unittest.TestCase):
    def rejected(self, expected, method, *args):
        with self.assertRaises(ProtocolError) as raised:
            method(*args)
        self.assertEqual(raised.exception.code, expected)
        self.assertEqual(str(raised.exception), expected)

    def invalid_events(self, expected, events):
        status, headers, _ = response()
        self.rejected(expected, parse_response, record(), limits(), status, headers, sse(events))

    def test_t04_selects_exact_registry_record_and_returns_separate_copy(self):
        models = registry()
        selected = select_profile(models, binding())
        self.assertEqual(selected, record())
        selected["tariff"]["date"] = "2026-12-03"
        self.assertEqual(models, registry())

    def test_t04_t05_registry_rejects_foreign_ids_snapshots_modes_and_duplicates(self):
        for field in ("actual_model_id", "model_approval_sha256", "protocol", "provider", "route",
                      "registry_record_sha256"):
            with self.subTest(field=field):
                supplied = {**binding(), field: "f" * 64}
                self.rejected("MODEL_BINDING_MISMATCH", select_profile, registry(), supplied)
        self.rejected("REGISTRY_MISMATCH", select_profile, registry(), {**binding(), "registry_commit": "f" * 40})
        self.rejected("MODEL_NOT_APPROVED", select_profile, registry(), {**binding(), "requested_model_id": "alias"})
        self.rejected("MODEL_ID_DUPLICATE", select_profile,
                      {**registry(), "models": [record(), record()]}, binding())
        alternate = {**record(), "route": "B", "requested_model_id": "fixture/alternate"}
        self.rejected("ROUTE_NOT_ALLOWED", select_profile,
                      {**registry(), "models": [record(), alternate]}, binding(alternate))
        for field, value in (("provider", "fixture-foreign"), ("protocol", "chat_completions")):
            with self.subTest(field=field):
                model = {**record(), field: value}
                self.rejected("ROUTE_NOT_ALLOWED", select_profile, {**registry(), "models": [model]}, binding(model))
        model = record()
        del model["model_approval_sha256"]
        self.rejected("MODEL_RECORD_INVALID", select_profile, {**registry(), "models": [model]}, binding())
        self.rejected("MODEL_BINDING_INVALID", select_profile, registry(),
                      {**binding(), "requested_model_id": ["fixture/sum-v1", "fixture/alternate"]})

    def test_t09_t19_registry_does_not_accept_tariff_ceiling_or_fallback_tampering(self):
        for field, value in (("date", "2026-12-03"), ("input_kopecks_per_million", 100), ("source", "different")):
            with self.subTest(field=field):
                model = record()
                model["tariff"][field] = value
                self.rejected("MODEL_BINDING_MISMATCH", select_profile, {**registry(), "models": [model]}, binding())
        for field, value in (("max_output_tokens", 513), ("input_token_bound", 119)):
            with self.subTest(field=field):
                model = {**record(), field: value}
                self.rejected("MODEL_BINDING_MISMATCH", select_profile, {**registry(), "models": [model]}, binding())
        for field, value in (("endpoint", "https://api.timeweb.ai/v1/responses"), ("fallback", True)):
            with self.subTest(field=field):
                model = {**record(), field: value}
                self.rejected("ROUTE_NOT_ALLOWED", select_profile, {**registry(), "models": [model]}, binding(model))
        unknown = {**record(), "actual_model_id": "UNKNOWN"}
        self.rejected("MODEL_RECORD_INVALID", select_profile, {**registry(), "models": [unknown]}, binding(unknown))

    def test_t09_reservation_uses_selected_tariff_and_rounds_up_in_kopecks(self):
        cheap = record()
        expensive = {**record(), "requested_model_id": "fixture/expensive",
                     "actual_model_id": "fixture/expensive-resolved"}
        expensive["tariff"]["output_kopecks_per_million"] = 100_000
        prices = {**registry(), "models": [cheap, expensive]}
        self.assertEqual(reserve_cost(select_profile(prices, binding(cheap)), limits()), 4)
        selected = select_profile(prices, binding(expensive))
        self.rejected("COST_BUDGET_EXCEEDED", reserve_cost, selected, limits())
        approved = {**limits(), "max_kopecks": 21}
        self.assertEqual(reserve_cost(selected, approved), 21)
        output = json.loads(project_request(selected, approved, request(expensive)))
        self.assertEqual(output["model"], expensive["requested_model_id"])
        receipt = parse_response(selected, approved, *response(expensive))
        self.assertEqual(receipt["actual_model_id"], expensive["actual_model_id"])
        self.assertEqual(receipt["reserved_cost"], 21)
        self.assertEqual(receipt["estimated_cost"], 4)

    def test_t09_reservation_refuses_false_integers_and_bounds(self):
        cases = (
            ("max_calls", 2, "LIMITS_INVALID"), ("max_calls", True, "LIMITS_INVALID"),
            ("max_input", 119, "TOKEN_BUDGET_EXCEEDED"), ("max_output", 513, "TOKEN_BUDGET_EXCEEDED"),
            ("max_total", 455, "TOKEN_BUDGET_EXCEEDED"), ("max_kopecks", 3, "COST_BUDGET_EXCEEDED"),
        )
        for key, value, code in cases:
            with self.subTest(key=key):
                self.rejected(code, reserve_cost, record(), {**limits(), key: value})

    def test_t21_projection_preserves_approved_input_and_strips_disabled_fields(self):
        projected = project_request(record(), limits(), request())
        self.assertEqual(projected, canonical_json({
            **input_fields(), "model": record()["requested_model_id"], "stream": True, "store": False,
            "max_output_tokens": limits()["max_output"], "text": json.loads(request())["text"],
        }))

    def test_t21_projection_rejects_capabilities_outside_the_pinned_golden(self):
        self.assertTrue(disabled_capabilities_only({}))
        self.assertTrue(disabled_capabilities_only(json.loads(request())))
        cases = (
            ("tool_choice", "required"), ("include", ["unknown"]), ("reasoning", {}),
            ("tools", [{"type": "function", "name": "fixture_sentinel"}]), ("parallel_tool_calls", "true"),
            ("parallel_tool_calls", 0), ("tools", {}), ("include", ""), ("tool_choice", "unknown"),
        )
        for key, value in cases:
            with self.subTest(key=key):
                broken = {**json.loads(request()), key: value}
                self.assertFalse(disabled_capabilities_only(broken))
                self.rejected("CLI_CAPABILITY_NOT_ALLOWED", project_request, record(), limits(), canonical_json(broken))
        alpha_shape = {**json.loads(request()), "tool_choice": "auto",
                       "include": ["reasoning.encrypted_content"], "reasoning": {}}
        self.rejected("CLI_CAPABILITY_NOT_ALLOWED", project_request, record(), limits(), canonical_json(alpha_shape))

    def test_t21_projection_rejects_incorrect_golden_and_unapproved_fields(self):
        for key, body, code in rejected_golden_requests():
            with self.subTest(key=key):
                self.rejected(code, project_request, record(), limits(), canonical_json(body))

    def test_t21_projection_strips_golden_fields_and_ids_and_pins_input_and_reasoning(self):
        body = golden_request()
        body["input"][0]["id"] = "msg_" + body["prompt_cache_key"]
        body["request_country"] = "fixture-country"
        body["access_programs"] = {"fixture_category": "fixture_value"}
        presence = set()
        expected = project_request(record(), limits(), request())
        actual = project_request(record(), limits(), canonical_json(body), presence=presence)
        self.assertEqual(actual, expected)
        self.assertEqual(presence, {"request_country", "access_programs"})
        reasoning = project_request({**record(), "reasoning_effort": "low"}, limits(), canonical_json(body))
        self.assertEqual(reasoning, canonical_json({**json.loads(expected), "reasoning": {"effort": "low"}}))
        self.rejected("MODEL_RECORD_INVALID", reserve_cost, {**record(), "reasoning_effort": "unknown"}, limits())
        body["instructions"] += " changed"
        self.rejected("INPUT_BINDING_MISMATCH", project_request, record(), limits(), canonical_json(body))

    def test_t21_reasoning_summary_requires_registry_permission_and_exact_item_sequence(self):
        events = response_events()
        summary = {"type": "summary_text", "text": "synthetic reasoning"}
        item = {"type": "reasoning", "id": "rs_fixture", "summary": [summary]}
        added = {"type": "response.output_item.added", "output_index": 0, "item": {**item, "summary": []}}
        done = {"type": "response.output_item.done", "output_index": 0, "item": item}
        part = {"item_id": item["id"], "output_index": 0, "summary_index": 0}
        sequence = [
            added,
            {**part, "type": "response.reasoning_summary_part.added", "part": {**summary, "text": ""}},
            {**part, "type": "response.reasoning_summary_text.delta", "delta": summary["text"]},
            {**part, "type": "response.reasoning_summary_text.done", "text": summary["text"]},
            {**part, "type": "response.reasoning_summary_part.done", "part": summary},
            done,
        ]
        for event in events[1:-1]:
            event["output_index"] = 1
        events[-1]["response"]["output"].insert(0, item)
        events[1:1] = sequence
        status, headers, _ = response()
        model = {**record(), "reasoning_effort": "low"}
        receipt = parse_response(model, limits(), status, headers, sse(events))
        self.assertEqual(receipt["result"], RESULT)
        self.assertNotIn(summary["text"], str(receipt))
        self.invalid_events("REASONING_NOT_ALLOWED", events)
        events[1]["item"]["encrypted_content"] = "fixture_canary"
        self.rejected("REASONING_EVENT_INVALID", parse_response, model, limits(), status, headers, sse(events))

    def test_t04_t09_t12_projection_rejects_mismatched_input_model_schema_and_limit(self):
        cases = (
            ("instructions", "different", "INPUT_BINDING_MISMATCH"),
            ("input", SYNTHETIC_PROMPT + " different", "INPUT_NOT_SYNTHETIC"),
            ("model", "fixture/other", "REQUEST_MODEL_MISMATCH"),
            ("model", ["fixture/sum-v1", "fixture/other"], "REQUEST_MODEL_MISMATCH"),
            ("stream", 1, "STREAM_POLICY_VIOLATION"),
            ("store", True, "STREAM_POLICY_VIOLATION"),
            ("max_output_tokens", limits()["max_output"] + 1, "OUTPUT_CAP_MISMATCH"),
        )
        for key, value, code in cases:
            with self.subTest(key=key):
                broken = {**json.loads(request()), key: value}
                self.rejected(code, project_request, record(), limits(), canonical_json(broken))
        broken = json.loads(request())
        broken["text"]["format"]["schema"]["additionalProperties"] = 0
        self.rejected("SCHEMA_MISMATCH", project_request, record(), limits(), canonical_json(broken))

    def test_t04_t09_t12_projection_rejects_duplicate_json_and_oversize(self):
        self.rejected("REQUEST_JSON_INVALID", project_request, record(), limits(),
                      b'{"a":1,"a":2,"secret":"fixture_canary"}')
        self.rejected("REQUEST_JSON_INVALID", project_request, record(), limits(),
                      b'{"model":"fixture/sum-v1","model":"fixture/other"}')
        self.rejected("REQUEST_JSON_INVALID", project_request, record(), limits(), b'{"x":NaN}')
        self.rejected("REQUEST_JSON_INVALID", project_request, record(), limits(), b'{"x":1e309}')
        self.rejected("REQUEST_SIZE_INVALID", project_request, record(), limits(), b"x" * (LIMIT + 1))

    def test_t09_t13_t23_sse_receipt_matches_sequence_usage_and_known_model(self):
        status, headers, body = response()
        expected = {
            "result": RESULT,
            "usage": {"input_tokens": 140, "output_tokens": 30, "total_tokens": 170,
                      "cached_tokens": 0, "reasoning_tokens": 12},
            "requested_model_id": "fixture/sum-v1",
            "actual_model_id": "fixture/sum-v1-resolved",
            "provider_request_id": "fixture_request_01",
            "response_id": "resp_fixture_01",
            "reserved_cost": 4,
            "estimated_cost": 1,
            "actual_cost": "UNKNOWN",
        }
        self.assertEqual(parse_response(record(), limits(), status, headers, body), expected)
        self.assertEqual(parse_response(record(), limits(), status, list(headers.items()),
                                        body.replace(b"\n", b"\r\n")), expected)
        self.assertEqual(parse_response(record(), limits(), status,
                                        {**headers, "X-Untrusted-Metadata": "fixture_canary"}, body), expected)

    def test_http_errors_distinguish_402_and_proved_or_unproved_422(self):
        json_header = {"content-type": "application/json"}
        for status, body, code in (
            (401, b"fixture_canary", "CREDENTIAL_REJECTED"),
            (402, b"fixture_canary", "FUNDS_UNAVAILABLE"),
            (403, b"fixture_canary", "ACCESS_DENIED"),
            (422, b'{"error":{"code":"KEY_LIMIT_EXHAUSTED"}}', "KEY_LIMIT_EXHAUSTED"),
            (422, b'{"error":{"code":"fixture_canary"}}', "PROVIDER_REQUEST_REJECTED"),
            (422, b"fixture_canary", "PROVIDER_REQUEST_REJECTED"),
            (429, b"fixture_canary", "PROVIDER_RATE_LIMIT"),
            (302, b"", "PROVIDER_HTTP_FAILURE"),
        ):
            with self.subTest(status=status, code=code):
                self.rejected(code, parse_response, record(), limits(), status, json_header, body)

    def test_t12_t19_t23_rejects_fallback_unknown_provider_id_and_wrong_mime(self):
        status, headers, body = response()
        for name, value, code in (
            ("X-Timeweb-Attempted-Fallbacks", "1", "FALLBACK_NOT_EXCLUDED"),
            ("X-Timeweb-Attempted-Fallbacks", None, "FALLBACK_NOT_EXCLUDED"),
            ("X-Timeweb-Attempted-Fallbacks", "00", "FALLBACK_NOT_EXCLUDED"),
            ("X-Fixture-Request-Id", None, "PROVIDER_REQUEST_ID_UNKNOWN"),
            ("X-Fixture-Request-Id", "UNKNOWN", "PROVIDER_REQUEST_ID_UNKNOWN"),
            ("X-Fixture-Request-Id", "unknown/header", "PROVIDER_REQUEST_ID_UNKNOWN"),
            ("Content-Type", "application/json", "RESPONSE_MIME_INVALID"),
        ):
            with self.subTest(header=name, value=value):
                modified = dict(headers)
                if value is None:
                    del modified[name]
                else:
                    modified[name] = value
                self.rejected(code, parse_response, record(), limits(), status, modified, body)
        self.rejected("RESPONSE_HEADERS_INVALID", parse_response, record(), limits(), status,
                      {**headers, "x-timeweb-attempted-fallbacks": "0"}, body)
        self.rejected("RESPONSE_HEADERS_INVALID", parse_response, record(), limits(), status,
                      [*headers.items(), ("X-Fixture-Request-Id", "fixture_request_other")], body)
        self.rejected("RESPONSE_HEADERS_INVALID", parse_response, record(), limits(), status,
                      {**headers, "X-Untrusted-Metadata": 1}, body)
        self.rejected("RESPONSE_HEADERS_INVALID", parse_response, record(), limits(), status,
                      {**headers, "X-Untrusted-Metadata": "fixture_canary\r\nX-Other: fixture"}, body)
        untrusted_id = {key: value for key, value in headers.items() if key != "X-Fixture-Request-Id"}
        self.rejected("PROVIDER_REQUEST_ID_UNKNOWN", parse_response, record(), limits(), status,
                      {**untrusted_id, "X-Request-Id": "fixture_request_01"}, body)

    def test_t13_t19_t23_rejects_model_and_response_identity_at_creation_and_completion(self):
        status, headers, _ = response()
        with_header = {**headers, "OpenAI-Model": record()["actual_model_id"]}
        for index in (0, -1):
            for value, code in (("fixture/foreign", "RESPONSE_MODEL_MISMATCH"),
                                ("UNKNOWN", "RESPONSE_MODEL_MISMATCH"),
                                (None, "RESPONSE_IDENTITY_INVALID")):
                with self.subTest(index=index, value=value):
                    events = response_events()
                    if value is None:
                        del events[index]["response"]["model"]
                    else:
                        events[index]["response"]["model"] = value
                    self.rejected(code, parse_response, record(), limits(), status, with_header, sse(events))
        events = response_events()
        events[-1]["response"]["id"] = events[0]["response"]["id"] + "_foreign"
        self.invalid_events("RESPONSE_IDENTITY_INVALID", events)

    def test_t12_t13_rejects_early_eof_bad_event_types_and_tail_after_terminal(self):
        events = response_events()
        self.invalid_events("COMPLETED_REQUIRED", events[:-1])
        self.invalid_events("OUTPUT_ITEM_DONE_REQUIRED", events[:-2] + events[-1:])
        self.invalid_events("COMPLETED_REQUIRED", events[:-1] + [{"type": "response.incomplete"}])
        self.invalid_events("OUTPUT_ITEM_DONE_REQUIRED", events[:3] + [{"type": "response.fixture_unknown"}] + events[3:])
        self.invalid_events("STREAM_AFTER_TERMINAL", events + events[-1:])
        status, headers, body = response()
        self.rejected("STREAM_INVALID", parse_response, record(), limits(), status, headers, body[:-1])
        self.rejected("STREAM_INVALID", parse_response, record(), limits(), status, headers, sse(events[:3])[:-10])
        self.rejected("STREAM_INVALID", parse_response, record(), limits(), status, headers, b"\xff\n\n")
        self.rejected("STREAM_JSON_INVALID", parse_response, record(), limits(), status, headers,
                      body.replace(b'data: {"response":', b'data: {"type":"fixture_duplicate","response":', 1))
        self.rejected("STREAM_JSON_INVALID", parse_response, record(), limits(), status, headers,
                      body + b"event: response.completed\ndata: [DONE]\n\n")
        self.rejected("STREAM_EVENT_MISMATCH", parse_response, record(), limits(), status, headers,
                      body.replace(b"event: response.created", b"event: response.foreign", 1))

    def test_t12_t13_rejects_disagreement_between_deltas_done_and_completed_text(self):
        events = response_events()
        events[2]["item_id"] = "msg_foreign"
        self.invalid_events("DELTA_INVALID", events)
        events = response_events()
        events[-2]["item"]["content"][0]["text"] += " "
        self.invalid_events("OUTPUT_TEXT_MISMATCH", events)
        events = response_events()
        events[-1]["response"]["output"][0]["content"][0]["text"] += " "
        self.invalid_events("OUTPUT_TEXT_MISMATCH", events)
        self.invalid_events("RESULT_MISMATCH", response_events(output='{"task":"bdo3-synthetic-sum-v1","total":37.0}'))
        self.invalid_events("RESULT_INVALID",
                            response_events(output='{"task":"bdo3-synthetic-sum-v1","total":37,"total":37}'))

    def test_t09_t21_rejects_usage_and_forbidden_message_event(self):
        events = response_events()
        events[-1]["response"]["usage"]["output_tokens_details"]["reasoning_tokens"] = 31
        self.invalid_events("USAGE_INVALID", events)
        events = response_events()
        events[-1]["response"]["usage"].update(output_tokens=201, total_tokens=341)
        self.invalid_events("USAGE_OVER_LIMIT", events)
        events = response_events()
        events[-1]["response"]["usage"].update(input_tokens=257, total_tokens=287)
        self.invalid_events("USAGE_OVER_LIMIT", events)
        events = response_events()
        events[-1]["response"]["usage"]["total_tokens"] = 182
        self.invalid_events("USAGE_INVALID", events)
        events = response_events()
        del events[-1]["response"]["usage"]
        self.invalid_events("RESPONSE_IDENTITY_INVALID", events)
        events = response_events()
        events[-2]["item"]["type"] = "function_call"
        self.invalid_events("OUTPUT_ITEM_INVALID", events)
        status, headers, _ = response()
        self.rejected("RESPONSE_SIZE_INVALID", parse_response, record(), limits(), status, headers, b"x" * (LIMIT + 1))


if __name__ == "__main__":
    unittest.main()
