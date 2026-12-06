"""Offline tests for the CLOUD-1a contract validator (stdlib unittest; PyYAML optional).

Run: python -m unittest discover -s cloud/tests -v
Optional: set BMS24_REG002_ZIP=<path to the original REG-002 ZIP> to re-verify the package.
These tests prove contract and fixture consistency only; they are not runtime,
restore (G3) or application ACL evidence.
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import cloud_contracts as cc  # noqa: E402

try:
    import yaml
except ImportError:  # optional; only for the YAML == JSON check
    yaml = None


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cc.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class ContextMixin(object):
    @classmethod
    def setUpClass(cls):
        cls.ctx = cc.build_context(cc.REPO_ROOT)
        cls.fixtures = cc.load_fixtures(cc.FIXTURES)

    def codes_for(self, payload, catalog=None):
        report = cc.Report()
        cc.check_payload(payload, self.ctx, report, "test", catalog)
        return report.codes()

    def base_payload(self):
        return copy.deepcopy(self.fixtures["P01_hybrid_ab"]["payload"])


class SuiteTests(ContextMixin, unittest.TestCase):
    def test_validate_exit_zero(self):
        code, out, _ = run_cli("validate")
        self.assertEqual(code, cc.EXIT_OK, out)
        self.assertIn("RESULT OK", out)

    def test_contracts_clean(self):
        report = cc.Report()
        cc.check_contracts(self.ctx, report)
        self.assertEqual(report.lines(), [])

    def test_every_fixture_meets_expectation(self):
        report = cc.Report()
        results = cc.run_fixtures(self.ctx, self.fixtures, report)
        self.assertTrue(results)
        for row in results:
            self.assertTrue(row["pass"], row)

    def test_negatives_fail_with_exactly_expected_codes(self):
        for fid, data in sorted(self.fixtures.items()):
            if data["_kind"] != "negative":
                continue
            catalog = cc.apply_patch(self.ctx["catalog"], data["catalog"]) if "catalog" in data else None
            with self.subTest(fixture=fid):
                self.assertEqual(self.codes_for(data["payload"], catalog), sorted(data["expect"]["violations"]))

    def test_required_negative_coverage(self):
        wanted = {"INV_CROSS_WORKSPACE_REFERENCE", "INV_IMMUTABLE_FIELD", "INV_DANGLING_REFERENCE", "SCHEMA_ENUM",
                  "INV_LEGACY_MAPPING_AMBIGUOUS", "INV_DEPENDENCY_CYCLE", "INV_BUNDLE_CYCLE", "INV_IDEMPOTENCY_CONFLICT",
                  "INV_PROVENANCE_MISSING", "INV_RAW_SECRET"}
        covered = set()
        for data in self.fixtures.values():
            covered |= set(data["expect"].get("violations", []))
        self.assertFalse(wanted - covered)

    def test_fixture_versions(self):
        for data in self.fixtures.values():
            self.assertEqual(data["fixture_version"], "0.1.1")
            self.assertEqual(data["payload"]["payload_version"], "bms24.cloud.exchange/0.1.1")

    def test_json_output_is_stable(self):
        first = run_cli("--json", "validate")
        second = run_cli("--json", "validate")
        self.assertEqual(first, second)
        doc = json.loads(first[1])
        self.assertEqual(doc["exit_code"], 0)
        self.assertEqual(doc["validator_version"], cc.VALIDATOR_VERSION)


class SemanticTests(ContextMixin, unittest.TestCase):
    def test_registry_part_is_a_valid_reg002_exchange_document(self):
        package_schema = cc.Schema(cc.load_json(cc.PKG_SCHEMA))
        self.assertEqual(package_schema.validate(self.base_payload()["registry"]), [])

    def test_package_required_field_enforced(self):
        payload = self.base_payload()
        del payload["registry"]["customers"][0]["updated_at"]
        self.assertEqual(self.codes_for(payload), ["SCHEMA_REQUIRED"])

    def test_cloud1a_field_inside_registry_rejected(self):
        payload = self.base_payload()
        payload["registry"]["application_instances"][0]["isolation"] = "shared"
        self.assertEqual(self.codes_for(payload), ["SCHEMA_ADDITIONAL_PROPERTY"])

    def test_shared_only_application_cannot_be_workspace_bound(self):
        payload = self.base_payload()
        academy = [i for i in payload["registry"]["application_instances"] if i["application_code"] == "academy"][0]
        academy["workspace_uuid"] = payload["registry"]["workspaces"][0]["workspace_uuid"]
        self.assertEqual(self.codes_for(payload), ["INV_ISOLATION_RULE"])

    def test_job_idempotency_conflict_within_registry(self):
        payload = self.base_payload()
        jobs = payload["registry"]["provisioning_jobs"]
        job = dict(jobs[0], job_uuid="40000000-000b-4000-8000-000000000099")
        jobs.append(job)
        first = payload["extensions"]["provisioning_jobs"][jobs[0]["job_uuid"]]
        payload["extensions"]["provisioning_jobs"][job["job_uuid"]] = dict(first, request_hash=hashlib.sha256(b"different").hexdigest())
        payload["registry"]["audit_events"].append(dict(
            payload["registry"]["audit_events"][0], audit_uuid="50000000-0000-4000-8000-000000000099",
            target_id=job["job_uuid"], target_type="provisioning_job", workspace_uuid=job["workspace_uuid"]))
        self.assertEqual(self.codes_for(payload), ["INV_IDEMPOTENCY_CONFLICT"])

    def test_private_key_value_detected(self):
        payload = self.base_payload()
        payload["registry"]["customers"][0]["metadata"] = {"note": "-----BEGIN RSA PRIVATE KEY-----"}
        self.assertEqual(self.codes_for(payload), ["INV_RAW_SECRET"])

    def test_base_payload_clean(self):
        self.assertEqual(self.codes_for(self.base_payload()), [])

    def test_extension_for_unknown_record_is_dangling(self):
        payload = self.base_payload()
        payload["extensions"]["entitlements"]["10000000-000b-4000-8000-000000000777"] = {"source_type": "trial"}
        self.assertEqual(self.codes_for(payload), ["INV_DANGLING_REFERENCE"])

    def test_timestamps_with_offsets_compare_by_instant(self):
        payload = self.base_payload()
        payload["as_of"] = "2026-11-01T11:00:00+02:00"
        self.assertEqual(self.codes_for(payload), [])
        payload["as_of"] = "2026-11-01T10:59:59+02:00"
        self.assertIn("INV_SNAPSHOT_MISMATCH", self.codes_for(payload))

    def test_audit_in_other_workspace(self):
        payload = self.base_payload()
        for event in payload["registry"]["audit_events"]:
            if event["target_type"] == "integration_connection":
                event["workspace_uuid"] = payload["registry"]["workspaces"][0]["workspace_uuid"]
        self.assertEqual(self.codes_for(payload), ["INV_CROSS_WORKSPACE_REFERENCE"])

    def test_snapshot_rejects_non_mgmt_codes(self):
        payload = self.base_payload()
        payload["entitlement_snapshots"][0]["codes"].append("erp.application")
        self.assertEqual(self.codes_for(payload), ["INV_SNAPSHOT_MISMATCH"])

    # Codex review of ea34a16 (#205): ownership of commercial results and job targets, impossible dates.
    def _ws(self, payload, letter):
        return [w["workspace_uuid"] for w in payload["registry"]["workspaces"] if w["workspace_uuid"].startswith(letter)][0]

    def test_commercial_result_of_other_workspace_rejected(self):
        payload = self.base_payload()
        event = dict(payload["commercial_events"][0], delivery_id="d-a", workspace_uuid=self._ws(payload, "a"), idempotency_key="k-a")
        payload["commercial_events"].append(event)
        self.assertEqual(self.codes_for(payload), ["INV_CROSS_WORKSPACE_REFERENCE"])

    def test_commercial_event_for_unknown_workspace_is_dangling(self):
        payload = self.base_payload()
        payload["commercial_events"][0]["workspace_uuid"] = "b0000000-000b-4000-8000-000000000999"
        self.assertEqual(self.codes_for(payload), ["INV_DANGLING_REFERENCE"])

    def test_job_target_instance_of_other_workspace_rejected(self):
        payload = self.base_payload()
        job = payload["registry"]["provisioning_jobs"][0]
        erp_a = [i for i in payload["registry"]["application_instances"]
                 if i["application_code"] == "erp" and i.get("workspace_uuid") == self._ws(payload, "a")][0]
        job["target_type"], job["target_id"] = "application_instance", erp_a["instance_uuid"]
        self.assertEqual(self.codes_for(payload), ["INV_CROSS_WORKSPACE_REFERENCE"])

    def test_job_target_shared_instance_rejected(self):
        payload = self.base_payload()
        job = payload["registry"]["provisioning_jobs"][0]
        shared = [i for i in payload["registry"]["application_instances"] if i.get("workspace_uuid") is None][0]
        job["target_type"], job["target_id"] = "application_instance", shared["instance_uuid"]
        self.assertEqual(self.codes_for(payload), ["INV_CROSS_WORKSPACE_REFERENCE"])

    def test_job_target_other_workspace_rejected(self):
        payload = self.base_payload()
        job = payload["registry"]["provisioning_jobs"][0]
        job["target_type"], job["target_id"] = "workspace", self._ws(payload, "a")
        self.assertNotEqual(job["workspace_uuid"], job["target_id"])
        self.assertEqual(self.codes_for(payload), ["INV_CROSS_WORKSPACE_REFERENCE"])

    def test_impossible_dates_are_schema_format_not_traceback(self):
        for value in ("2026-02-30T00:00:00Z", "2026-02-29T00:00:00Z", "2026-11-01T24:00:00Z",
                      "2026-11-01T10:60:00Z", "2026-11-01T10:00:00+24:00", "2026-13-01T00:00:00Z"):
            payload = self.base_payload()
            payload["as_of"] = value
            with self.subTest(as_of=value):
                self.assertEqual(self.codes_for(payload), ["SCHEMA_FORMAT"])
        registry_date = self.base_payload()
        registry_date["registry"]["customers"][0]["created_at"] = "2026-04-31T00:00:00Z"
        self.assertEqual(self.codes_for(registry_date), ["SCHEMA_FORMAT"])

    # Codex review of 776db35 (#209): fractional seconds and a trailing newline in date-time values.
    def _closed_job(self, closed_at, created_at, reactivated_at=None):
        """P04 with workspace A closed at closed_at and its job created at created_at, same second allowed."""
        payload = copy.deepcopy(self.fixtures["P04_closed_then_reactivated"]["payload"])
        ws = self._ws(payload, "a")
        payload["registry"]["workspaces"][0]["closed_at"] = closed_at
        job = [j for j in payload["registry"]["provisioning_jobs"] if j["job_uuid"] == "40000000-000a-4000-8000-000000000001"][0]
        job["created_at"] = created_at
        events = payload["registry"]["audit_events"]
        for event in events:
            if event["target_id"] == ws and event["action"] == "cloud.workspace.closed":
                event["occurred_at"] = closed_at
            if event["target_id"] == job["job_uuid"]:
                event["occurred_at"] = created_at
        reactivation = [e for e in events if e["action"] == "cloud.workspace.reactivated" and e["target_id"] == ws][0]
        if reactivated_at is None:
            events.remove(reactivation)
        else:
            reactivation["occurred_at"] = reactivated_at
        return payload

    def test_job_after_closure_in_same_second_without_reactivation_rejected(self):
        self.assertEqual(self.codes_for(self._closed_job("2026-11-15T00:00:00.100Z", "2026-11-15T00:00:00.900Z")),
                         ["INV_CLOSED_WORKSPACE_JOB"])
        # Digits beyond microseconds still order the instants; offsets are normalised to UTC.
        self.assertEqual(self.codes_for(self._closed_job("2026-11-15T00:00:00.1000001Z", "2026-11-15T00:00:00.1000002Z")),
                         ["INV_CLOSED_WORKSPACE_JOB"])
        self.assertEqual(self.codes_for(self._closed_job("2026-11-15T00:00:00.100Z", "2026-11-15T03:00:00.900+03:00")),
                         ["INV_CLOSED_WORKSPACE_JOB"])

    def test_job_at_or_before_closure_in_same_second_allowed(self):
        for closed_at, created_at in (("2026-11-15T00:00:00.100Z", "2026-11-15T00:00:00.100Z"),
                                      ("2026-11-15T00:00:00.100Z", "2026-11-15T00:00:00.1Z"),
                                      ("2026-11-15T00:00:00.900Z", "2026-11-15T00:00:00.100Z"),
                                      ("2026-11-15T00:00:00.5Z", "2026-11-15T00:00:00Z")):
            with self.subTest(closed_at=closed_at, created_at=created_at):
                self.assertEqual(self.codes_for(self._closed_job(closed_at, created_at)), [])

    def test_job_after_closure_with_reactivation_in_same_second_allowed(self):
        payload = self._closed_job("2026-11-15T00:00:00.100Z", "2026-11-15T00:00:00.900Z",
                                   reactivated_at="2026-11-15T00:00:00.500Z")
        self.assertEqual(self.codes_for(payload), [])
        late = self._closed_job("2026-11-15T00:00:00.100Z", "2026-11-15T00:00:00.900Z",
                                reactivated_at="2026-11-15T00:00:00.950Z")
        self.assertEqual(self.codes_for(late), ["INV_CLOSED_WORKSPACE_JOB"])

    def test_ts_orders_fractional_seconds_exactly(self):
        self.assertLess(cc.ts("2026-11-15T00:00:00.100Z"), cc.ts("2026-11-15T00:00:00.900Z"))
        self.assertEqual(cc.ts("2026-11-15T00:00:00.1Z"), cc.ts("2026-11-15T00:00:00.100Z"))
        self.assertEqual(cc.ts("2026-11-15T00:00:00Z"), cc.ts("2026-11-15T03:00:00+03:00"))
        self.assertLess(cc.ts("2026-11-15T00:00:00.999999999Z"), cc.ts("2026-11-15T00:00:01Z"))
        # Beyond float precision (17 significant digits): a float-based fraction would compare these equal.
        self.assertLess(cc.ts("2026-11-15T00:00:00.1Z"), cc.ts("2026-11-15T00:00:00.100000000000000000001Z"))
        self.assertLess(cc.ts("2026-11-15T00:00:00.1000000000000000000001Z"),
                        cc.ts("2026-11-15T00:00:00.1000000000000000000002Z"))
        self.assertLess(cc.ts("2026-11-15T00:00:00.99999999999999999999Z"), cc.ts("2026-11-15T00:00:01Z"))
        self.assertEqual(cc.ts("2026-11-15T00:00:00.100000000000000000000Z"), cc.ts("2026-11-15T00:00:00.1Z"))

    def test_as_of_with_trailing_newline_is_schema_format(self):
        clean = self.base_payload()
        self.assertEqual(self.codes_for(clean), [])
        for suffix in ("\n", "\r\n", " ", "\t"):
            payload = self.base_payload()
            payload["as_of"] = clean["as_of"] + suffix
            with self.subTest(suffix=suffix):
                self.assertEqual(self.codes_for(payload), ["SCHEMA_FORMAT"])
        leading = self.base_payload()
        leading["as_of"] = "\n" + clean["as_of"]
        self.assertEqual(self.codes_for(leading), ["SCHEMA_FORMAT"])
        registry_date = self.base_payload()
        registry_date["registry"]["customers"][0]["created_at"] += "\n"
        self.assertEqual(self.codes_for(registry_date), ["SCHEMA_FORMAT"])

    def test_formats_reject_trailing_newline(self):
        for name, value in (("date-time", "2026-11-01T09:00:00Z"), ("date-time", "2026-11-01T09:00:00.5+03:00"),
                            ("uuid", "a0000000-000a-4000-8000-000000000001"), ("uri", "https://example.invalid/x")):
            with self.subTest(format=name, value=value):
                self.assertTrue(cc.format_ok(name, value))
                self.assertFalse(cc.format_ok(name, value + "\n"))

    # Independent review of c7c5715 (#209): the same "$"-before-final-"\n" and Unicode-\d class outside `format`.
    LINE_BREAKS = ("\n", "\r\n", "\r", " ", "\t", " ")
    ARABIC_INDIC_2026 = "٢٠٢٦"

    def test_schema_pattern_rejects_trailing_line_break(self):
        clean = self.base_payload()
        self.assertEqual(clean["registry"]["workspaces"][0]["slug"], "synthetic-a")
        self.assertEqual(self.codes_for(clean), [])
        for suffix in self.LINE_BREAKS:
            payload = self.base_payload()
            payload["registry"]["workspaces"][0]["slug"] += suffix
            with self.subTest(suffix=suffix):
                self.assertEqual(self.codes_for(payload), ["SCHEMA_PATTERN"])
        leading = self.base_payload()
        leading["registry"]["workspaces"][0]["slug"] = "\nsynthetic-a"
        self.assertEqual(self.codes_for(leading), ["SCHEMA_PATTERN"])

    def test_secretref_must_be_the_whole_string(self):
        clean = self.base_payload()
        ref = clean["registry"]["integration_connections"][0]["credential_reference"]
        self.assertEqual(ref, "secretref://synthetic/b/bitrix")
        self.assertEqual(self.codes_for(clean), [])
        for value in [ref + s for s in self.LINE_BREAKS] + ["\n" + ref, ref + "\nplain-secret", "secretref://٢x"]:
            payload = self.base_payload()
            payload["registry"]["integration_connections"][0]["credential_reference"] = value
            with self.subTest(value=value):
                self.assertEqual(self.codes_for(payload), ["INV_RAW_SECRET"])

    def test_date_time_rejects_non_ascii_digits(self):
        for value in (self.ARABIC_INDIC_2026 + "-11-20T00:00:00Z", "2026-11-20T00:00:00.٥Z",
                      "2026-11-20T00:00:00+0٣:00", "２０２６-11-20T00:00:00Z"):
            payload = self.base_payload()
            payload["as_of"] = value
            with self.subTest(as_of=value):
                self.assertEqual(self.codes_for(payload), ["SCHEMA_FORMAT"])
                self.assertFalse(cc.format_ok("date-time", value))

    def test_date_time_rejects_a_non_ascii_digit_in_every_position(self):
        """Year, month, day, hour, minute, second, fraction and both offset fields, one digit at a time."""
        valid = "2026-11-20T10:20:30.5+03:00"
        self.assertTrue(cc.format_ok("date-time", valid))
        positions = [i for i, char in enumerate(valid) if char.isdigit()]
        self.assertEqual(len(positions), 19)
        for index in positions:
            for zero in ("٠", "０"):  # Arabic-Indic and fullwidth digits of the same value
                value = valid[:index] + chr(ord(zero) + int(valid[index])) + valid[index + 1:]
                with self.subTest(position=index, value=value):
                    self.assertFalse(cc.format_ok("date-time", value))
                    payload = self.base_payload()
                    payload["as_of"] = value
                    self.assertEqual(self.codes_for(payload), ["SCHEMA_FORMAT"])
                    registry_date = self.base_payload()
                    registry_date["registry"]["customers"][0]["created_at"] = value
                    self.assertEqual(self.codes_for(registry_date), ["SCHEMA_FORMAT"])

    def test_formats_are_ascii_only(self):
        self.assertTrue(cc.format_ok("uuid", "a0000000-000a-4000-8000-000000000001"))
        self.assertFalse(cc.format_ok("uuid", "a0000000-000a-4000-8000-00000000000١"))
        self.assertTrue(cc.format_ok("uri", "https://example.invalid/x?y=1"))
        for bad in ("https://example.invalid/é", "https://example.invalid/a b",
                    "https://example.invalid/a b", "https://example.invalid/x\r\n"):
            with self.subTest(uri=bad):
                self.assertFalse(cc.format_ok("uri", bad))

    def _catalog_codes(self, code):
        catalog = copy.deepcopy(self.ctx["catalog"])
        extra = copy.deepcopy([d for d in catalog["definitions"] if d["code"] == "mgmt.core"][0])
        extra.update(code=code, depends_on=[])
        catalog["definitions"].append(extra)
        report = cc.Report()
        cc.check_catalog(catalog, report, "test")
        return report.codes()

    def test_entitlement_code_shape_is_whole_string_ascii(self):
        self.assertNotIn("INV_NAMESPACE", self._catalog_codes("mgmt.synthetic_extra"))
        for code in ["mgmt.synthetic_extra" + s for s in self.LINE_BREAKS] + ["mgmt.synthetic_١", "\nmgmt.x"]:
            with self.subTest(code=code):
                self.assertIn("INV_NAMESPACE", self._catalog_codes(code))


class CliTests(unittest.TestCase):
    def test_no_command_is_usage_error(self):
        self.assertEqual(run_cli()[0], cc.EXIT_USAGE)

    def test_unknown_option_is_usage_error(self):
        self.assertEqual(run_cli("validate", "--nope")[0], cc.EXIT_USAGE)

    def test_check_missing_file_is_usage_error(self):
        code, _, err = run_cli("check", os.path.join(HERE, "does-not-exist.json"))
        self.assertEqual(code, cc.EXIT_USAGE)
        self.assertIn("USAGE_ERROR", err)

    def test_check_unparseable_file_is_usage_error(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "broken.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            self.assertEqual(run_cli("check", path)[0], cc.EXIT_USAGE)
        finally:
            shutil.rmtree(tmp)

    def test_check_valid_and_invalid_payload(self):
        fixtures = cc.load_fixtures(cc.FIXTURES)
        tmp = tempfile.mkdtemp()
        try:
            good = os.path.join(tmp, "good.json")
            bad = os.path.join(tmp, "bad.json")
            with open(good, "w", encoding="utf-8") as handle:
                json.dump(fixtures["P01_hybrid_ab"]["payload"], handle)
            with open(bad, "w", encoding="utf-8") as handle:
                json.dump(fixtures["N01_cross_tenant_a_to_b"]["payload"], handle)
            self.assertEqual(run_cli("check", good)[0], cc.EXIT_OK)
            code, out, _ = run_cli("check", bad)
            self.assertEqual(code, cc.EXIT_VIOLATIONS)
            self.assertIn("INV_CROSS_WORKSPACE_REFERENCE", out)
        finally:
            shutil.rmtree(tmp)

    def test_non_ascii_value_diagnostic_prints_on_a_legacy_console(self):
        """N36 printed to a cp1251 stdout (Windows console) is a diagnostic, not a UnicodeEncodeError."""
        payload = cc.load_fixtures(cc.FIXTURES)["N36_non_ascii_digits_date"]["payload"]
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "n36.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            for argv in (("check", path), ("--json", "check", path)):
                raw = io.BytesIO()
                console = io.TextIOWrapper(raw, encoding="cp1251", errors="strict", newline="\n")
                with contextlib.redirect_stdout(console), contextlib.redirect_stderr(io.StringIO()):
                    code = cc.main(list(argv))
                console.flush()
                text = raw.getvalue().decode("ascii")
                with self.subTest(argv=argv):
                    self.assertEqual(code, cc.EXIT_VIOLATIONS)
                    self.assertIn("SCHEMA_FORMAT", text)
                    self.assertIn("\\u0662", text)
            doc = json.loads(run_cli("--json", "check", path)[1])
            self.assertIn("٢", doc["violations"][0]["message"])  # JSON escapes, the value is intact
        finally:
            shutil.rmtree(tmp)

    def test_missing_fixture_folder_is_usage_error(self):
        self.assertEqual(run_cli("validate", "--fixtures", os.path.join(HERE, "nope"))[0], cc.EXIT_USAGE)

    def test_broken_fixture_expectation_is_violation(self):
        tmp = tempfile.mkdtemp()
        try:
            shutil.copytree(cc.FIXTURES, os.path.join(tmp, "fx"))
            path = os.path.join(tmp, "fx", "negative", "N01_cross_tenant_a_to_b.json")
            with open(path, encoding="utf-8") as handle:
                doc = json.load(handle)
            doc["expect"]["violations"] = ["INV_RAW_SECRET"]
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(doc, handle)
            code, out, _ = run_cli("validate", "--fixtures", os.path.join(tmp, "fx"))
            self.assertEqual(code, cc.EXIT_VIOLATIONS)
            self.assertIn("FIXTURE_EXPECTATION scope=fixture:N01_cross_tenant_a_to_b", out)
        finally:
            shutil.rmtree(tmp)


class SchemaSubsetTests(unittest.TestCase):
    def test_unsupported_keyword_fails_closed(self):
        schema = cc.Schema({"type": "object", "properties": {"a": {"type": "string", "oneOf": []}}})
        self.assertEqual(schema.keyword_errors(), [("#/properties/a", "oneOf")])

    def test_unknown_format_fails_closed(self):
        self.assertEqual(cc.Schema({"type": "string", "format": "email"}).keyword_errors(), [("#", "format:email")])

    def test_nullable_pattern_applies_only_to_strings(self):
        schema = cc.Schema({"type": ["string", "null"], "pattern": "^x$"})
        self.assertEqual(schema.validate(None), [])
        self.assertEqual(schema.validate("x"), [])
        self.assertEqual([e[0] for e in schema.validate("y")], ["SCHEMA_PATTERN"])

    def test_pattern_is_ecma_search_without_implicit_anchors(self):
        unanchored = cc.Schema({"type": "string", "pattern": "b+"})
        self.assertEqual(unanchored.validate("abbc"), [])  # search, not match: the schema sets anchors
        self.assertEqual(unanchored.validate("ab\n"), [])
        self.assertEqual([e[0] for e in unanchored.validate("ac")], ["SCHEMA_PATTERN"])
        anchored = cc.Schema({"type": "string", "pattern": "^x$"})
        self.assertEqual(anchored.validate("x"), [])
        for bad in ("x\n", "x\r\n", "x\r", "x ", "\nx"):
            self.assertEqual([e[0] for e in anchored.validate(bad)], ["SCHEMA_PATTERN"], repr(bad))
        digits = cc.Schema({"type": "string", "pattern": "^\\d+$"})
        self.assertEqual(digits.validate("2026"), [])
        self.assertEqual([e[0] for e in digits.validate("٢٠٢٦")], ["SCHEMA_PATTERN"])
        dot = cc.Schema({"type": "string", "pattern": "^a.b$"})
        self.assertEqual(dot.validate("a-b"), [])
        for terminator in ("\n", "\r", " ", " "):
            self.assertEqual([e[0] for e in dot.validate("a%sb" % terminator)], ["SCHEMA_PATTERN"], repr(terminator))
        self.assertEqual(cc.Schema({"type": "string", "pattern": "^[$.]+$"}).validate("$.$"), [])  # literal in a class

    def test_every_contract_pattern_is_anchored_and_unchanged(self):
        """All schema patterns in contracts are ^...$: the rewrite only drops Python's final-"\\n" leniency."""
        found = []

        def walk(node):
            if isinstance(node, dict):
                if isinstance(node.get("pattern"), str):
                    found.append(node["pattern"])
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)
        for path in (cc.SCHEMA, cc.PKG_SCHEMA, cc.PKG_MODEL):
            walk(cc.load_json(path))
        self.assertTrue(found)
        for pattern in found:
            with self.subTest(pattern=pattern):
                self.assertTrue(pattern.startswith("^") and pattern.endswith("$"))
                self.assertEqual(cc.ecma_pattern(pattern).pattern, pattern[:-1] + "\\Z")

    def test_untranslatable_pattern_fails_closed(self):
        for pattern in ("^\\s+$", "\\S", "[^]", "[]", "x\\", "\\Ax\\Z", "x\\Z", "\\Ax", "[]a]",
                        "[^]a]", "(?P<n>x)", "(?i)x", "[a"):
            with self.subTest(pattern=pattern):
                schema = cc.Schema({"type": "string", "pattern": pattern})
                self.assertEqual(schema.keyword_errors(), [("#", "pattern:%s" % pattern)])
                self.assertEqual([e[0] for e in schema.validate("x")], ["SCHEMA_PATTERN"])

    def test_date_time_format_is_a_real_instant(self):
        schema = cc.Schema({"type": "string", "format": "date-time"})
        for good in ("2028-02-29T00:00:00Z", "2026-11-01T23:59:59.5+14:00", "2026-11-01T00:00:00-23:59"):
            self.assertEqual(schema.validate(good), [], good)
        for bad_value in ("2026-02-29T00:00:00Z", "2026-02-30T00:00:00Z", "2026-11-01T24:00:00Z",
                          "2026-11-01T00:00:60Z", "2026-11-01T00:00:00+24:00", "2026-11-01T00:00:00+05:60",
                          "0000-01-01T00:00:00Z"):
            self.assertEqual([e[0] for e in schema.validate(bad_value)], ["SCHEMA_FORMAT"], bad_value)

    def test_boolean_is_not_integer(self):
        self.assertEqual([e[0] for e in cc.Schema({"type": "integer"}).validate(True)], ["SCHEMA_TYPE"])

    def test_any_of_format_and_bounds(self):
        schema = cc.Schema({"anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}]})
        self.assertEqual(schema.validate(None), [])
        self.assertEqual(schema.validate("2026-11-28T10:00:00+03:00"), [])
        self.assertEqual([e[0] for e in schema.validate("2026-11-28")], ["SCHEMA_ANY_OF"])
        bounded = cc.Schema({"type": ["integer", "null"], "minimum": 0, "maximum": 100})
        self.assertEqual([e[0] for e in bounded.validate(101)], ["SCHEMA_MAXIMUM"])
        self.assertEqual([e[0] for e in bounded.validate(-1)], ["SCHEMA_MINIMUM"])
        self.assertEqual(bounded.validate(None), [])

    def test_additional_properties_schema(self):
        schema = cc.Schema({"type": "object", "additionalProperties": {"type": "integer"}})
        self.assertEqual([e[0] for e in schema.validate({"a": 1, "b": "x"})], ["SCHEMA_TYPE"])

    def test_imported_schema_fully_supported(self):
        self.assertEqual(cc.Schema(cc.load_json(cc.PKG_SCHEMA)).keyword_errors(), [])

    def test_vocabulary_drift_detected(self):
        ctx = cc.build_context(cc.REPO_ROOT)
        ctx["schema"].doc["$defs"]["entitlement_ext"]["properties"]["source_type"]["enum"].append("gift")
        report = cc.Report()
        cc.check_contracts(ctx, report)
        self.assertIn("MODEL_ENUM_DRIFT", report.codes())


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.ctx = cc.build_context(cc.REPO_ROOT)

    def codes(self):
        report = cc.Report()
        cc.check_contracts(self.ctx, report)
        return report.codes()

    @unittest.skipUnless(yaml, "PyYAML not installed; YAML == JSON NOT RUN")
    def test_yaml_equals_json(self):
        with open(os.path.join(cc.IMPORTED, "bms_cloud_registry_mvp_v0.1.yaml"), encoding="utf-8") as handle:
            self.assertEqual(yaml.safe_load(handle), cc.load_json(cc.PKG_MODEL))

    def test_imported_bytes_match_manifest(self):
        for member in self.ctx["manifest"]["selected_members"]:
            self.assertEqual(cc.sha256_file(os.path.join(cc.REPO_ROOT, member["import_target"])), member["sha256"])

    def test_hash_mismatch_detected(self):
        self.ctx["manifest"]["selected_members"][0]["sha256"] = "0" * 64
        self.assertIn("PKG_HASH_MISMATCH", self.codes())

    def test_package_internal_drift_detected(self):
        self.ctx["package_schema"]["$defs"]["cloudWorkspace"]["required"].remove("slug")
        self.assertIn("PKG_MODEL_DRIFT", self.codes())

    def test_overlay_must_map_nine_entities(self):
        del self.ctx["overlay"]["entities"]["audit_event"]
        self.ctx["model"] = cc.Model(self.ctx["package"], self.ctx["package_schema"], self.ctx["overlay"])
        self.assertIn("MODEL_ENTITY_MAPPING", self.codes())

    def test_reconciliation_resolution_checked(self):
        self.ctx["reconciliation"]["transcription_differences"][0]["resolution"] = "ignored"
        self.assertIn("RECON_RESOLUTION", self.codes())

    def test_reconciliation_summary_consistent(self):
        recon = cc.load_json(cc.RECONCILIATION)
        rows = recon["transcription_differences"]
        self.assertEqual(recon["summary"]["differences"], len(rows))
        for resolution in cc.RESOLUTIONS:
            self.assertEqual(recon["summary"][resolution], sum(1 for r in rows if r["resolution"] == resolution))
        self.assertEqual(recon["summary"]["package_files_changed"], 0)

    def test_manifest_records_import(self):
        manifest = cc.load_json(cc.MANIFEST)
        self.assertEqual(manifest["import"]["state"], "IMPORTED")
        self.assertEqual(manifest["import"]["members_verified"], "PASS")
        self.assertEqual(manifest["package"]["sha256"], "093fa2936bc9f32c2828f9acfb2459de37fc221701319d1b9a6e91a699da28f3")
        self.assertEqual(len(manifest["selected_members"]), 4)

    def test_zip_and_png_not_in_repository(self):
        for folder, _, files in os.walk(cc.CLOUD_DIR):
            for name in files:
                self.assertFalse(name.lower().endswith((".zip", ".png")), os.path.join(folder, name))

    @unittest.skipUnless(os.environ.get("BMS24_REG002_ZIP"), "set BMS24_REG002_ZIP to verify the original package")
    def test_original_zip_verifies(self):
        ok, lines = cc.verify_reg002(os.environ["BMS24_REG002_ZIP"], cc.load_json(cc.MANIFEST))
        self.assertTrue(ok, lines)


class MoodleCrossCheckTests(unittest.TestCase):
    def _fake_repo(self, mutate=None):
        tmp = tempfile.mkdtemp()
        mapping = cc.load_json(cc.MAPPING)
        for rel in mapping["moodle_sources"].values():
            target = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy(os.path.join(cc.REPO_ROOT, rel), target)
        if mutate:
            mutate(tmp, mapping)
        return tmp

    def _edit(self, root, rel, old, new):
        path = os.path.join(root, rel)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(old, text)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new))

    def test_drift_in_moodle_status_list_detected(self):
        tmp = self._fake_repo(lambda root, m: self._edit(
            root, m["moodle_sources"]["workspace_mapping_service"],
            "['pending', 'active', 'degraded', 'suspended', 'closed', 'error']",
            "['pending', 'active', 'suspended', 'closed', 'error']"))
        try:
            report = cc.Report()
            cc.check_contracts(cc.build_context(tmp), report)
            self.assertIn("MAPPING_TARGET_UNKNOWN", report.codes())
        finally:
            shutil.rmtree(tmp)

    def test_new_legacy_tariff_code_needs_mapping(self):
        tmp = self._fake_repo(lambda root, m: self._edit(
            root, m["moodle_sources"]["bms_tariff_catalog_service"],
            "'bms.ai_operations']", "'bms.ai_operations', 'bms.new_limit']"))
        try:
            report = cc.Report()
            cc.check_contracts(cc.build_context(tmp), report)
            self.assertIn("INV_LEGACY_MAPPING_MISSING", report.codes())
        finally:
            shutil.rmtree(tmp)

    def test_unreadable_moodle_source_is_usage_error(self):
        tmp = tempfile.mkdtemp()
        try:
            self.assertEqual(run_cli("--repo-root", tmp, "validate")[0], cc.EXIT_USAGE)
        finally:
            shutil.rmtree(tmp)


class Reg002Tests(unittest.TestCase):
    """verify-reg002 behaviour with a synthetic ZIP and manifest."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.members = {"a.yaml": b"model: synthetic\n", "b.json": b"{\"synthetic\": true}\n", "skip.png": b"\x89PNG"}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _zip(self, members):
        path = os.path.join(self.tmp, "pkg.zip")
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in members.items():
                archive.writestr("REG-002/" + name, data)
        return path

    def _manifest(self, zip_path, members):
        with open(zip_path, "rb") as handle:
            blob = handle.read()
        return {"package": {"sha256": hashlib.sha256(blob).hexdigest(), "size_bytes": len(blob)},
                "selected_members": [{"name": n, "sha256": hashlib.sha256(d).hexdigest()} for n, d in members.items()]}

    def test_pass_extracts_only_selected(self):
        path = self._zip(self.members)
        selected = {k: v for k, v in self.members.items() if k != "skip.png"}
        out = os.path.join(self.tmp, "out")
        ok, lines = cc.verify_reg002(path, self._manifest(path, selected), out)
        self.assertTrue(ok, lines)
        self.assertEqual(sorted(os.listdir(out)), ["a.yaml", "b.json"])

    def test_tampered_member_fails_and_does_not_extract(self):
        path = self._zip(self.members)
        manifest = self._manifest(path, {"a.yaml": b"original\n"})
        out = os.path.join(self.tmp, "out")
        ok, lines = cc.verify_reg002(path, manifest, out)
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(out))
        self.assertTrue(any(line.startswith("FAIL member a.yaml") for line in lines))

    def test_wrong_zip_hash_fails(self):
        path = self._zip(self.members)
        manifest = self._manifest(path, {"a.yaml": self.members["a.yaml"]})
        manifest["package"]["sha256"] = "0" * 64
        self.assertFalse(cc.verify_reg002(path, manifest)[0])

    def test_duplicate_or_missing_member_fails(self):
        path = os.path.join(self.tmp, "dup.zip")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("x/a.yaml", b"1")
            archive.writestr("y/a.yaml", b"1")
        manifest = self._manifest(path, {"a.yaml": b"1", "missing.json": b""})
        ok, lines = cc.verify_reg002(path, manifest)
        self.assertFalse(ok)
        self.assertIn("FAIL member a.yaml found 2 times", lines)
        self.assertIn("FAIL member missing.json found 0 times", lines)

    def test_missing_zip_is_usage_error(self):
        code, _, _ = run_cli("verify-reg002", "--zip", os.path.join(self.tmp, "absent.zip"))
        self.assertEqual(code, cc.EXIT_USAGE)


if __name__ == "__main__":
    unittest.main()
