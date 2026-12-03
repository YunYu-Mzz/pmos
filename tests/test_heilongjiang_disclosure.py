"""Synthetic disclosure fixtures; no real data, routes or bindings."""

from decimal import Decimal
from hashlib import sha256
import json
import unittest

from pmos.adapters.heilongjiang import EmptyReceiptBinding, decode_disclosure_page, replay_disclosure_first_page
from pmos.faults import Fault


FIELDS = (("fixture_name", "fixture_value", "fixture_optional"),)


def payload(data, *, status=0):
    return json.dumps({"status": status, "message": "", "data": data}).encode()


def directory(rows, total, *, page=1, size=4, reported_pages=0, **extra):
    return payload({
        "total": total, "list": rows, "pageNum": page, "pageSize": size, "pages": reported_pages,
        "size": 0, "startRow": 0, "endRow": 0, "prePage": 0, "nextPage": 0,
        "navigatePages": 0, "navigateFirstPage": 0, "navigateLastPage": 0, "navigatepageNums": None,
        "isFirstPage": False, "isLastPage": False, "hasPreviousPage": False, "hasNextPage": False,
        **extra,
    })


def row(name, value):
    return {"fixture_name": name, "fixture_value": value, "fixture_optional": None}


def decode(raw, **overrides):
    return decode_disclosure_page(raw, **{"http_status": 200, "page": 1, "page_size": 4,
                                          "field_sets": FIELDS, **overrides})


def empty_receipt(raw, *, marker="暂无数据", expected_menu="fixture-menu"):
    original_sha = sha256(raw).hexdigest()
    receipt = json.dumps({"menu_id": "fixture-menu", "attempt_id": "fixture-attempt", "status": "queried_empty",
        "survey": {"pagination_details": [{"currentPage": 1, "pageSize": 4, "total": 0}]},
        "data": {"loading": False, "tables": [{"rows": [], "native_data": [], "empty_text": [marker]}]},
        "response_snapshots": [{"menu_id": "fixture-menu", "http_status": 200, "sha256": original_sha}],
    }).encode()
    return EmptyReceiptBinding(expected_menu, "fixture-attempt", sha256(receipt).hexdigest(), original_sha, receipt)


class HeilongjiangDisclosureTests(unittest.TestCase):
    def test_preserves_zero_negative_null_and_duplicate_rows(self):
        rows = [row("b", 0), row("a", -2.5), row("c", "0"), row("b", 0)]
        parsed = decode(directory(rows, 9))
        self.assertEqual(parsed.rows, rows)
        self.assertIs(type(parsed.rows[0]["fixture_value"]), int)
        self.assertIs(type(parsed.rows[1]["fixture_value"]), Decimal)
        self.assertEqual(parsed.rows[2]["fixture_value"], "0")
        self.assertIsNone(parsed.rows[1]["fixture_optional"])
        self.assertEqual(parsed.pagination["expected_pages"], 3)
        self.assertFalse(parsed.pagination["last"])
        self.assertFalse(parsed.pagination["reported_has_next_page"])
        self.assertTrue(parsed.pagination["reported_pages_placeholder"])
        self.assertFalse(parsed.summary()["full_dataset_coverage_verified"])

    def test_known_total_zero_is_distinct_from_verified_ui_empty_with_no_total(self):
        explicit = decode(directory(None, 0))
        self.assertTrue(explicit.empty)
        self.assertEqual(explicit.pagination["reported_total"], 0)
        self.assertTrue(explicit.pagination["last"])
        self.assertTrue(explicit.pagination["reported_total_covered_by_selected_rows"])
        self.assertFalse(explicit.pagination["all_pages_verified"])
        raw = payload(None)
        with self.assertRaisesRegex(Fault, "bound_empty_receipt_required"):
            decode(raw)
        unreported = decode(raw, empty_receipt=empty_receipt(raw))
        self.assertTrue(unreported.empty)
        self.assertIsNone(unreported.pagination["reported_total"])
        self.assertIsNone(unreported.pagination["last"])
        self.assertIsNone(unreported.pagination["reported_total_covered_by_selected_rows"])
        self.assertFalse(unreported.pagination["all_pages_verified"])
        for kwargs in ({"page": 2}, {"page_size": 3}, {"empty_receipt": empty_receipt(raw, expected_menu="other")},
                       {"empty_receipt": empty_receipt(raw, marker="loading")},
                       {"empty_receipt": empty_receipt(payload(None) + b" ")}):
            with self.subTest(kwargs=tuple(kwargs)), self.assertRaisesRegex(Fault, "bound_empty_receipt_required"):
                decode(raw, **{"empty_receipt": empty_receipt(raw), **kwargs})
        with self.assertRaisesRegex(Fault, "null_list_with_positive_total"):
            decode(directory(None, 2))

    def test_rejects_business_error_and_http_denial_before_any_empty_override(self):
        for status, reason in ((40302, "permission_denied"), (5030, "unexpected_business_status")):
            raw = payload(None, status=status)
            with self.subTest(status=status), self.assertRaisesRegex(Fault, reason):
                decode(raw, empty_receipt=empty_receipt(raw))
        with self.assertRaisesRegex(Fault, "rate_limited"):
            decode(payload(None), http_status=429)
        with self.assertRaisesRegex(Fault, "http_200_required"):
            decode(payload(None), http_status=202)
        with self.assertRaisesRegex(Fault, "success_code_changed"):
            decode(payload(None, status="0"))

    def test_same_schema_checks_full_page_and_tail_against_expected_page(self):
        rows = [row(f"fixture-{index}", index) for index in range(5)]
        first = directory(rows[:4], 5, reported_pages=2, hasNextPage=True, nextPage=2)
        second = directory(rows[4:], 5, page=2, reported_pages=2, isLastPage=True)
        self.assertFalse(decode(first).pagination["last"])
        last = decode(second, page=2)
        self.assertTrue(last.pagination["last"])
        self.assertFalse(last.pagination["all_pages_verified"])
        self.assertEqual(last.rows, rows[4:])
        for raw, kwargs, error in (
            (first, {"page": 2}, "page_binding_changed"),
            (first, {"page_size": 5}, "page_binding_changed"),
            (directory(rows[4:], 5), {}, "page_count_changed"),
            (directory(rows[:4], 5, reported_pages=1), {}, "page_total_conflict"),
            (directory(rows[:4], 5, reported_pages=2, hasNextPage=True, nextPage=900), {}, "navigation_counters_conflict"),
            (directory(rows[4:], 5, page=2), {"page": 2}, "later_page_placeholder_unreviewed"),
            (directory(rows[:4], True), {}, "page_types_changed"),
            (directory([], 0), {}, "list_shape_changed"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(Fault, error):
                decode(raw, **kwargs)

    def test_shape_drift_does_not_get_learned_from_new_response(self):
        bad_row = row("fixture", 0)
        del bad_row["fixture_optional"]
        with self.assertRaisesRegex(Fault, "record_fields_changed"):
            decode(directory([bad_row], 1))
        with self.assertRaisesRegex(Fault, "reviewed_fields_required"):
            decode(directory([row("fixture", 0)], 1), field_sets=[])

    def test_reviewed_page_two_placeholders_still_require_exact_counters_and_rows(self):
        options = {"page": 2, "reviewed_page_two_placeholders": True}
        rows = [row("fixture-tail", 0)]
        result = decode(directory(rows, 5, page=2), **options)
        self.assertEqual(result.rows, rows)
        self.assertTrue(result.pagination["selected_page_complete"])
        self.assertFalse(result.pagination["all_pages_verified"])
        for raw, code in (
            (directory(rows, 5, page=2, size=1), "page_binding_changed"),
            (directory(rows, 9, page=2), "later_page_placeholder_unreviewed"),
            (directory(rows, 5, page=2, nextPage=3), "page_two_placeholders_changed"),
            (directory([*rows, row("fixture-extra", 0)], 5, page=2), "page_count_changed"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(Fault, code):
                decode(raw, **options)
        with self.assertRaisesRegex(Fault, "invalid_json"):
            decode(b'{"status":0,"status":0,"data":null,"message":""}')
        with self.assertRaisesRegex(Fault, "invalid_json"):
            decode(directory([row("fixture", float("nan"))], 1))
        with self.assertRaisesRegex(Fault, "invalid_json"):
            decode(directory([row("fixture", 0.5)], 1).replace(b"0.5", b"1e99999999999999999999"))
        with self.assertRaisesRegex(Fault, "page_fields_changed"):
            decode(directory([row("fixture", 0)], 1, previously_unknown_counter=0))

    def test_reviewed_alias_replays_only_the_frozen_sample_shape(self):
        contract = {"schema_version": 1, "scope": "reviewed_page_one_shape_only", "observed_page": 1,
                    "observed_page_size": 4, "row_field_sets": {"fields": list(FIELDS[0])},
                    "menus": {"HL900": {"sample_shape": "nonempty_data_list", "field_sets": ["fields"]}}}
        original = directory([row("fixture", 0)], 1)
        self.assertEqual(replay_disclosure_first_page(original, "HL900", contract, http_status=200).rows,
                         [row("fixture", 0)])
        with self.assertRaisesRegex(Fault, "reviewed_alias_required"):
            replay_disclosure_first_page(original, "HL901", contract, http_status=200)
        with self.assertRaisesRegex(Fault, "replay_shape_changed"):
            replay_disclosure_first_page(directory(None, 0), "HL900", contract, http_status=200)
