"""Synthetic Jilin fixtures: no real entities, menu IDs or network access."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from pmos.adapters import jilin
from pmos.adapters.jilin import (audit_rows, classify_two_rules_grids, compare_table, decode, decode_pages,
                                 display_equal, publication_items)
from pmos.contracts import canonical
from pmos.faults import Fault
from pmos.sampling_decoders import SampleDecoder
from pmos.spec import DatasetSpec


def packet(rows, *, family="mybatis", page=1, size=3, total=None, **extra):
    total = len(rows) if total is None else total
    data = {"total": total, "pages": (total + size - 1) // size}
    if family == "mybatis":
        data.update(records=rows, current=page, size=size)
    else:
        data.update(list=rows, pageNum=page, pageSize=size, size=len(rows))
    return json.dumps({"status": 0, "data": data, **extra}, ensure_ascii=False).encode()


MYBATIS = {"shape": "mybatis_page", "required_row_fields": ["date", "name", "value"]}
ROWS = [{"date": "2026-01-01", "name": "合成节点甲", "value": "0", "optional": None},
        {"date": "2026-01-01", "name": "合成节点乙", "value": "-2.125"},
        {"date": "2026-01-01", "name": "合成节点乙", "value": "-2.125"}]


class JilinAdapters(unittest.TestCase):
    def test_keeps_order_zero_negative_null_missing_and_duplicates(self):
        value = decode(packet(ROWS), MYBATIS)
        self.assertEqual(value.rows, ROWS)
        self.assertEqual(value.pagination["duplicate_rows_preserved"], 1)
        self.assertIsNone(value.rows[0]["optional"])
        self.assertNotIn("optional", value.rows[1])
        self.assertIsNone(value.unit)
        self.assertFalse(value.empty)

    def test_audit_distinguishes_missing_null_empty_zero_and_negative(self):
        result = audit_rows([{}, {"v": None}, {"v": ""}, {"v": "0"}, {"v": "-2.125"}, {"v": True}], ["v"])
        self.assertEqual(result["fields"]["v"], {"missing": 1, "null": 1, "empty_string": 1,
                         "zero": 1, "negative": 1, "non_numeric": 1, "numeric_count": 2, "numeric_sum": "-2.125"})
        self.assertFalse(result["numeric_sums_are_business_totals"])

    def test_empty_mybatis_page(self):
        result = decode(packet([]), MYBATIS)
        self.assertTrue(result.empty)
        self.assertTrue(result.pagination["all_pages_verified"])
        self.assertEqual(result.pagination["reported_pages"], 0)

    def test_licence_candidate_decodes_the_native_list_and_rejects_publications(self):
        dataset = Path(__file__).resolve().parents[1] / "provinces/jilin/datasets/JL593.json"
        spec = json.loads(dataset.read_bytes())
        contract = spec["source"]["decoder_contract"]
        rows = [{"licenseCodeT": "合成许可证", "licenseCodeS": None}]
        result = decode(json.dumps({"status": 0, "data": rows}).encode(), contract)
        self.assertEqual(result.rows, rows)
        self.assertIsNone(result.pagination)
        self.assertTrue(decode(b'{"status":0,"data":[]}', contract).empty)
        with self.assertRaisesRegex(Fault, "object_rows_required"):
            decode(packet([{"guid": "synthetic"}], family="pagehelper"), contract)
        with self.assertRaisesRegex(Fault, "required_row_field_missing"):
            decode(b'{"status":0,"data":[{"licenseCodeT":null}]}', contract)
        self.assertEqual(spec["status"], "candidate")

    def test_iso_day_echo_is_required_on_every_row(self):
        contract = {**MYBATIS, "response_period_fields": ["date"], "response_period_format": "iso_day",
                    "expected_period": "2026-01-01"}
        self.assertEqual(decode(packet(ROWS), contract).rows, ROWS)
        for value in ("2026-01-02", "2026-01-01junk", "2026-01-01T00:00:00", 20260101, None, False):
            with self.subTest(value=value), self.assertRaisesRegex(Fault, "jilin_period_echo_mismatch"):
                decode(packet([ROWS[0], {**ROWS[1], "date": value}]), contract)
        with self.assertRaisesRegex(Fault, "jilin_period_echo_mismatch"):
            decode(packet([{"name": "合成", "value": "0"}]), contract)

    def test_compact_month_echo_is_exact_and_preserves_original_value(self):
        contract = {"shape": "mybatis_page", "response_period_fields": ["month"],
                    "response_period_format": "compact_month", "expected_period": "2026-01"}
        rows = [{"month": "202601", "value": "0"}]
        self.assertEqual(decode(packet(rows), contract).rows, rows)
        for value in ("202602", "2026-01", "20260131", 202601, "202613"):
            with self.subTest(value=value), self.assertRaisesRegex(Fault, "jilin_period_echo_mismatch"):
                decode(packet([*rows, {"month": value}]), contract)

    def test_period_contract_rejects_missing_noncanonical_or_wrong_kind_expected_period(self):
        fields = {**MYBATIS, "response_period_fields": ["date"], "response_period_format": "iso_day"}
        for value in (None, "2026-01", "2026-01-1", "2026-02-30", 20260101):
            with self.subTest(period=value), self.assertRaisesRegex(Fault, "jilin_period_echo_expected_period_invalid"):
                decode(packet(ROWS), {**fields, "expected_period": value})
        for patch in ({"response_period_format": None}, {"response_period_fields": "date"},
                      {"response_period_fields": ["date", "date"]}):
            with self.subTest(patch=patch), self.assertRaisesRegex(Fault, "jilin_period_echo_contract_invalid"):
                decode(packet(ROWS), {**fields, "expected_period": "2026-01-01", **patch})

    def test_empty_response_cannot_supply_date_but_undated_schema_is_unchanged(self):
        contract = {**MYBATIS, "response_period_fields": ["date"], "response_period_format": "iso_day",
                    "expected_period": "2026-01-01"}
        self.assertTrue(decode(packet([]), contract).empty)
        rows = [{"date": None, "name": "合成", "value": "0"}]
        self.assertEqual(decode(packet(rows), MYBATIS).rows, rows)

    def test_bounded_sampler_validates_each_page_against_selected_period(self):
        spec = SimpleNamespace(id="JL001", request={"pagination": {"page_size": 1}},
                               source={"decoder_contract": {**MYBATIS, "response_period_fields": ["date"],
                                                            "response_period_format": "iso_day"}})
        a, b = [SimpleNamespace(spec=spec, period="2026-01-01", page=p, dimensions_key="") for p in (1, 2)]
        decoder = SampleDecoder(jilin, [a, b])
        decoder.select(a)
        self.assertEqual(decoder.decode(packet(ROWS[:1], size=1, total=2)).rows, ROWS[:1])
        decoder.select(b)
        with self.assertRaisesRegex(Fault, "jilin_period_echo_mismatch"):
            decoder.decode(packet([{**ROWS[1], "date": "2026-01-02"}], page=2, size=1, total=2))
        self.assertIsNone(decoder.aggregate)
        self.assertEqual(decoder.decode(packet(ROWS[1:2], page=2, size=1, total=2)).rows, ROWS[1:2])
        self.assertEqual(decoder.aggregate["rows"], 2)

    def test_required_row_field_missing_fails(self):
        bad = deepcopy(ROWS)
        del bad[1]["value"]
        with self.assertRaisesRegex(Fault, "required_row_field_missing"):
            decode(packet(bad), MYBATIS)

    def test_empty_only_contract_cannot_silently_accept_unreviewed_nonempty_rows(self):
        contract = {**MYBATIS, "nonempty_schema_observed": False}
        self.assertTrue(decode(packet([]), contract).empty)
        with self.assertRaisesRegex(Fault, "nonempty_schema_not_yet_observed"):
            decode(packet(ROWS), contract)

    def test_missing_records_not_an_empty_page(self):
        raw = json.dumps({"status": 0, "data": {"total": 0, "current": 1, "size": 10, "pages": 0}}).encode()
        with self.assertRaisesRegex(Fault, "records_field_missing"):
            decode(raw, MYBATIS)

    def test_http_200_business_errors_and_nested_permission(self):
        for body in ({"status": 40302, "data": None}, {"status": 40301, "data": None},
                     {"status": 0, "data": {"code": 40302, "data": None, "message": "拒绝"}},
                     {"code": 500, "success": False, "data": {"records": []}}):
            with self.subTest(body=body), self.assertRaises(Fault):
                decode(json.dumps(body).encode(), MYBATIS)

    def test_http_failure_precedes_valid_body(self):
        for status in (401, 403, 412, 429, 500):
            with self.subTest(status=status), self.assertRaises(Fault):
                decode(packet(ROWS), MYBATIS, http_status=status)

    def test_success_false_even_when_status_is_zero(self):
        with self.assertRaisesRegex(Fault, "success_envelope_changed"):
            decode(packet(ROWS, success=False), MYBATIS)

    def test_status_bool_is_not_integer_zero_or_one(self):
        with self.assertRaises(Fault):
            decode(packet(ROWS, status=False), MYBATIS)

    def test_settlement_code_envelope(self):
        raw = json.dumps({"code": 200, "success": True,
            "data": {"records": ROWS, "current": 1, "size": 20, "total": 3, "pages": 1}}).encode()
        self.assertEqual(decode(raw, {**MYBATIS, "status_field": "code"}).rows, ROWS)

    def test_pagehelper_transaction_code_envelope_reuses_only_the_container(self):
        value = json.loads(packet(ROWS, family="pagehelper", size=20))
        value = {"code": 200, "success": True, "data": value["data"]}
        raw = json.dumps(value).encode()
        parsed = decode(raw, {"shape": "pagehelper_page", "status_field": "code"})
        self.assertEqual(parsed.rows, ROWS)
        self.assertEqual(parsed.pagination["page_size"], 20)

    def test_declared_source_hash_is_checked(self):
        raw = packet(ROWS)
        good = {**MYBATIS, "source_sha256": hashlib.sha256(raw).hexdigest()}
        self.assertEqual(decode(raw, good).rows, ROWS)
        with self.assertRaisesRegex(Fault, "source_sha256_mismatch"):
            decode(raw, {**good, "source_sha256": "0" * 64})

    def test_inconsistent_count_page_and_size_fail(self):
        for raw in (packet(ROWS[:1], total=10), packet(ROWS, page=2), packet(ROWS, size=2),
                    packet(ROWS, page=True), packet(ROWS, size=True), packet(ROWS, total=-1)):
            with self.subTest(raw=raw), self.assertRaises(Fault):
                decode(raw, MYBATIS)

    def test_response_request_pagination_binding(self):
        for contract in ({"request_page": 2}, {"request_page_size": 200}):
            with self.subTest(contract=contract), self.assertRaisesRegex(Fault, "request_response_pagination_mismatch"):
                decode(packet(ROWS), {**MYBATIS, **contract})

    def test_native_pagehelper_reuses_capacity_not_returned_size(self):
        raw = packet(ROWS, family="pagehelper", size=20)
        result = decode(raw, {"shape": "pagehelper_page"})
        self.assertEqual(result.pagination["page_size"], 20)
        self.assertEqual(result.rows, ROWS)

    def test_member_reported_pages_equals_total_only_with_explicit_contract(self):
        value = json.loads(packet(ROWS, family="pagehelper", size=3, total=8))
        value["data"]["pages"] = 8
        raw = json.dumps(value).encode()
        with self.assertRaisesRegex(Fault, "reported_page_count_mismatch"):
            decode(raw, {"shape": "member_page"})
        parsed = decode(raw, {"shape": "member_page", "reported_pages_equals_total": True})
        self.assertEqual(parsed.pagination["reported_pages"], 8)
        self.assertEqual(parsed.pagination["expected_pages"], 3)
        self.assertFalse(parsed.pagination["all_pages_verified"])

    def test_member_diagnostic_pages_preserve_duplicate_rows_and_check_bookends(self):
        pages = []
        for number, rows in enumerate((ROWS, ROWS, ROWS[:2]), 1):
            payload = json.loads(packet(rows, family="pagehelper", size=3, total=8, page=number))
            payload["data"]["pages"] = 8 // number
            raw = canonical(payload)
            pages.append({"raw": raw, "sha256": hashlib.sha256(raw).hexdigest()})
        contract = {"shape": "member_page", "pages_diagnostic_only": True, "request_page_size": 3}
        parsed = decode_pages(pages, contract)
        self.assertTrue(parsed.pagination["all_pages_verified"])
        self.assertEqual(parsed.rows, ROWS + ROWS + ROWS[:2])
        wrong_total = json.loads(pages[-1]["raw"])
        wrong_total["data"]["total"] = 9
        with self.assertRaisesRegex(Fault, "page_row_count_mismatch"):
            decode(canonical(wrong_total), contract)
        with self.assertRaisesRegex(Fault, "request_response_pagination_mismatch"):
            decode(pages[1]["raw"], {**contract, "request_page": 1})

    def test_publication_zero_pages_is_explicit_and_keeps_ciphertext(self):
        row = {"guid": "fixture-announcement", "title": "2026年1月合成公告", "operateDate": 1767225600000,
               "content": "SYNTHETIC_CIPHERTEXT", "attachment": '[{"id":"fixture-file","name":"合成.pdf"}]'}
        raw = json.loads(packet([row], family="pagehelper", size=1000))
        raw["data"]["pages"] = 0
        body = json.dumps(raw).encode()
        with self.assertRaisesRegex(Fault, "reported_page_count_mismatch"):
            decode(body, {"shape": "publication_page"})
        parsed = decode(body, {"shape": "publication_page", "allow_zero_reported_pages": True})
        self.assertEqual(parsed.rows[0]["content"], "SYNTHETIC_CIPHERTEXT")
        self.assertIn("not_decrypted", parsed.semantic_state)
        item = publication_items(parsed.rows)[0]
        self.assertEqual((item["period"], item["period_basis"], item["published"]), ("2026-01", "title", "2026-01-01"))
        self.assertIsInstance(parsed.rows[0]["attachment"], str)

    def test_null_empty_publication_list_only_with_explicit_contract(self):
        raw = json.dumps({"status": 0, "data": {"list": None, "total": 0,
            "pageNum": 1, "pageSize": 20, "pages": 0}}).encode()
        with self.assertRaisesRegex(Fault, "object_rows_required"):
            decode(raw, {"shape": "publication_page"})
        self.assertTrue(decode(raw, {"shape": "publication_page", "allow_null_empty_list": True}).empty)

    def test_bad_attachment_json_fields_or_seconds_are_rejected(self):
        row = {"guid": "fixture", "title": "合成", "operateDate": 1767225600000, "attachment": "[]"}
        for patch in ({"attachment": "{"}, {"attachment": '[{"name":"合成.pdf"}]'},
                      {"operateDate": 1767225600}, {"operateDate": True}):
            with self.subTest(patch=patch), self.assertRaises(Fault):
                publication_items([{**row, **patch}])

    def test_multiple_attachment_references_are_preserved(self):
        row = {"guid": "fixture", "title": "2026年1月合成", "operateDate": 1767225600000,
            "attachment": [{"id": "fixture-file", "name": "合成.pdf"}, {"id": "fixture-file", "name": "合成.pdf"}]}
        self.assertEqual(len(publication_items([row])), 2)

    def test_pagination_join_keeps_duplicate_rows_and_hash_receipts(self):
        a, b = packet(ROWS[:2], size=2, total=3), packet(ROWS[2:], size=2, total=3, page=2)
        items = [{"raw": body, "sha256": hashlib.sha256(body).hexdigest()} for body in (a, b)]
        result = decode_pages(items, MYBATIS)
        self.assertEqual(result.rows, ROWS)
        self.assertTrue(result.pagination["all_pages_verified"])
        self.assertEqual(result.pagination["duplicate_rows_preserved"], 1)
        self.assertFalse(decode_pages(items[:1], MYBATIS).pagination["all_pages_verified"])

    def test_reordered_or_modified_or_unstable_pages_fail(self):
        a = packet(ROWS[:2], size=2, total=3)
        b = packet(ROWS[2:], size=2, total=3, page=2)
        receipt = lambda raw: {"raw": raw, "sha256": hashlib.sha256(raw).hexdigest()}
        for items in ([receipt(b), receipt(a)], [receipt(a), {**receipt(b), "sha256": "0" * 64}],
                      [receipt(a), receipt(packet(ROWS[2:], size=2, total=4, page=2))]):
            with self.subTest(), self.assertRaises(Fault):
                decode_pages(items, MYBATIS)

    def test_numeric_validation_uses_decimal_without_null_coercion(self):
        parsed = decode(packet(ROWS), {**MYBATIS, "numeric_fields": ["value", "optional"]})
        self.assertEqual(parsed.rows, ROWS)
        for bad in (True, "NaN", "1,200", "abc"):
            row = {**ROWS[0], "value": bad}
            with self.subTest(bad=bad), self.assertRaises(Fault):
                decode(packet([row]), {**MYBATIS, "numeric_fields": ["value"]})

    def test_unreviewed_shape_and_credential_fields_fail(self):
        with self.assertRaisesRegex(Fault, "response_shape_unreviewed"):
            decode(packet(ROWS), {"shape": "guessed"})
        with self.assertRaisesRegex(ValueError, "credential_field_forbidden"):
            decode(packet([{**ROWS[0], "token": "SYNTHETIC"}]), MYBATIS)

    def test_optional_unit_string_is_not_an_evidence_resolver(self):
        self.assertIsNone(decode(packet(ROWS), {**MYBATIS, "unit": "MW"}).unit)

    def test_comparison_preserves_zero_null_distinction_and_first_last(self):
        rows = [{"value": "0"}, {"value": None}, {"value": "-2.125"}]
        table = {"headers": ["序号", "值"], "rows": [["1", "0.000"], ["2", "--"], ["3", "-2.125"]]}
        result = compare_table(rows, table, [{"field": "value", "column": 1}])
        self.assertTrue(result["all_mapped_values_match"])
        self.assertTrue(result["first_row_match"] and result["last_row_match"])
        self.assertFalse(display_equal(None, "0"))
        self.assertFalse(result["semantic_acceptance_complete"])

    def test_comparison_removes_only_exact_repeated_headers(self):
        table = {"headers": ["值"], "rows": [["值"], ["0"], ["值"], ["-1"]]}
        result = compare_table([{"v": "0"}, {"v": "-1"}], table, [{"field": "v", "column": 0}])
        self.assertEqual(result["visible_data_rows"], 2)
        self.assertTrue(result["all_mapped_values_match"])

    def test_saved_heading_mismatch_is_not_hidden(self):
        result = compare_table([{"v": "0"}], {"headers": ["值"], "rows": [["1"]]}, [{"field": "v", "column": 0}])
        self.assertFalse(result["all_mapped_values_match"])


class JilinSpecifications(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / "provinces/jilin"
        self.plan = json.loads((self.root / "adaptation_plan.json").read_text())

    def test_plan_covers_every_candidate_and_batches_are_bounded(self):
        inventory = json.loads((self.root / "inventory.json").read_text())
        expected = {e["id"] for group in ("entries", "comprehensive_entries") for e in inventory[group]
                    if e.get("entry_kind") == "data_candidate"}
        actual = [i for batch in self.plan["batches"] for i in batch["indicators"]]
        self.assertEqual(set(actual), expected)
        self.assertEqual(len(actual), len(expected))
        self.assertEqual(len(actual), 218)
        self.assertTrue(all(5 <= len(batch["indicators"]) <= 10 for batch in self.plan["batches"]))

    def test_written_specs_load_render_and_retain_lifecycle_evidence(self):
        entries = {r["id"]: r for r in self.plan["indicators"]}
        for path in sorted((self.root / "datasets").glob("*.json")):
            with self.subTest(path=path.name):
                spec = DatasetSpec.load(path)
                self.assertIn(spec.status, ("candidate", "sampled", "verified", "enabled"))
                self.assertFalse(spec.keepalive)
                if spec.scopes:
                    self.assertTrue(spec.source["all_options_verified"])
                    self.assertRegex(spec.source["filter_coverage_sha256"], r"^[a-f0-9]{64}$")
                    for scope in spec.scopes:
                        self.assertEqual(set(scope), set(spec.source["native_filter_request_binding"]))
                        for option in scope.values():
                            self.assertRegex(option, r"^option_[a-f0-9]{64}$")
                self.assertIn(spec.id, entries)
                lifecycle = spec.source["lifecycle"]
                latest_enable = next(((i, event) for i, event in reversed(list(enumerate(spec.history)))
                                      if event.get("event") == "enabled"), None)
                if spec.status == "enabled":
                    self.assertIsNotNone(latest_enable)
                forced = spec.status == "enabled" and "force_reason" in latest_enable[1]
                if forced:
                    self.assertEqual(latest_enable[1]["force_reason"], "剩下的直接全部加进去跑")
                self.assertIs(type(lifecycle["verified"]), bool)
                if spec.status in ("candidate", "sampled"):
                    self.assertFalse(lifecycle["verified"])
                dated_samples = set()
                if spec.status == "candidate" or (forced and not lifecycle["sampled"]):
                    self.assertIsNone(lifecycle["official_attempt_id"])
                    self.assertIs(lifecycle["sampled"], False)
                else:
                    attempt = lifecycle["official_attempt_id"]
                    self.assertIs(lifecycle["sampled"], True)
                    self.assertIs(type(attempt), int)
                    self.assertGreater(attempt, 0)
                    samples = [i for i, event in enumerate(spec.history)
                               if event.get("event") == "sample_ok" and event.get("official_attempt_id") == attempt
                               and event.get("result") == "saved"]
                    self.assertTrue(samples)
                    if spec.status == "enabled":
                        self.assertLess(samples[0], latest_enable[0])
                    if spec.status == "verified":
                        self.assertTrue(any(event.get("event") == "verified" for event in spec.history[samples[0] + 1:]))
                    evidence = spec.history[:latest_enable[0]] if forced else spec.history
                    dated_samples = {event.get("period") for event in evidence
                                     if event.get("event") == "sample_ok" and event.get("result") == "saved"
                                     and type(event.get("official_attempt_id")) is int and event["official_attempt_id"] > 0
                                     and isinstance(event.get("period"), str) and event.get("sha256")}
                if forced and len(dated_samples) < 2:
                    self.assertIs(lifecycle["verified"], False)
                period = {"day": "2026-01-01", "month": "2026-01", "year": "2026", "snapshot": "2026-11-20"}[spec.period["kind"]]
                spec.build(period)
                for scope in spec.scopes:
                    prepared, = spec.build(period, scope)["prepare"]
                    self.assertEqual(prepared["args"]["filterScope"], scope)
                for script in spec.scripts():
                    self.assertTrue((self.root / "scripts" / (script + ".js")).is_file())

    def test_jilin_keeper_is_configured_by_the_handoff(self):
        config = json.loads((self.root / "province.json").read_text())
        self.assertIn(config["release"]["mode"], ("sampling", "production"))
        self.assertIsNone(config["session"]["keepalive_dataset"])

    def test_scope_aliases_do_not_contribute_duplicate_cost(self):
        for item in self.plan["indicators"]:
            if item["alias_of"]:
                with self.subTest(id=item["id"]):
                    self.assertEqual(item["cost"]["deduplicated_requests"], 0)

    def test_browser_binding_fixture(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is unavailable for synthetic page binding fixture")
        fixture = self.root / "fixtures/query_binding.mjs"
        result = subprocess.run([node, "--test", str(fixture)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class JilinPdfGrids(unittest.TestCase):
    def pdf(self):
        try:
            from reportlab.pdfgen.canvas import Canvas
        except ImportError:
            self.skipTest("ReportLab unavailable for synthetic PDF fixture")
        stream = io.BytesIO()
        canvas = Canvas(stream, pagesize=(400, 300))
        canvas.drawString(30, 260, "SYNTHETIC FIXTURE ONLY")
        for x in (30, 110, 200, 290, 370):
            canvas.line(x, 100, x, 230)
        for y in (100, 140, 180, 230):
            canvas.line(30, y, 370, y)
        for y, values in ((200, ["No", "Name", "Value", "Other"]),
                          (155, ["1", "Fixture A", "0", ""]),
                          (115, ["2", "Fixture B", "-2.5", ""])):
            for x, value in zip((35, 115, 205, 295), values):
                canvas.drawString(x, y, value)
        canvas.save()
        return stream.getvalue()

    def test_original_pdf_grid_zero_negative_and_cell_positions(self):
        try:
            import pdfplumber
        except ImportError:
            self.skipTest("pdfplumber unavailable for synthetic PDF fixture")
        raw = self.pdf()
        parsed = decode(raw, {"kind": "pdf_tables", "allowed_column_counts": [4],
                             "required_first_page_text": ["SYNTHETIC FIXTURE ONLY"]})
        self.assertEqual(parsed.rows[0]["cells"][1], ["1", "Fixture A", "0", ""])
        self.assertEqual(parsed.rows[0]["cells"][2][2], "-2.5")
        self.assertEqual(parsed.rows[0]["source_sha256"], hashlib.sha256(raw).hexdigest())
        body = classify_two_rules_grids(parsed.rows)
        self.assertTrue(body["numbered_sequence_contiguous"])
        self.assertEqual(len(body["body_rows"]), 2)
        self.assertFalse(body["numeric_columns_assigned"])

    def test_pdf_business_error_precedes_container(self):
        with self.assertRaises(Fault):
            decode(b'{"status":40302,"data":null}', {"kind": "pdf_tables"})

    def test_pdf_layout_drift_is_rejected(self):
        try:
            import pdfplumber
        except ImportError:
            self.skipTest("pdfplumber unavailable for synthetic PDF fixture")
        with self.assertRaisesRegex(Fault, "pdf_column_layout_unreviewed"):
            decode(self.pdf(), {"kind": "pdf_tables", "allowed_column_counts": [8]})

    def test_grid_classifier_preserves_merged_none_empty_and_duplicate_sequence(self):
        cells = [["序号", "值", None], ["1", "0", ""], ["1", "-1", None], ["合计", "-1", None]]
        grids = [{"page": 1, "table": 1, "column_count": 3, "cells": cells}]
        value = classify_two_rules_grids(grids)
        self.assertFalse(value["numbered_sequence_contiguous"])
        self.assertEqual(value["body_rows"][0]["cells"], ["1", "0", ""])
        self.assertEqual(value["other_rows"][0]["cells"], ["合计", "-1", None])

    def test_grid_number_with_overflowing_name_is_retained_without_renumbering(self):
        cells = [["1 合成", "0"], ["2合成", "-1"], ["2", "-2"], ["3.5", "other"]]
        result = classify_two_rules_grids([{"page": 1, "table": 1, "column_count": 2, "cells": cells}])
        self.assertEqual([r["sequence"] for r in result["body_rows"]], [1, 2, 2])
        self.assertFalse(result["numbered_sequence_contiguous"])
        self.assertEqual(result["other_rows"][0]["cells"][0], "3.5")
