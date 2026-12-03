"""Synthetic, offline reconciliation cases; no site routes or data."""

from dataclasses import replace
from hashlib import sha256
import unittest

from pmos.adapters.heilongjiang import decode_disclosure_page
from pmos.adapters.heilongjiang_disclosure_paging import BoundDisclosurePage, reconcile_disclosure_query
from pmos.faults import Fault

from test_heilongjiang_disclosure import directory, empty_receipt, payload


def bound(page, total, guids, *, scope="fixture-query", size=2, sequence=None, unknown=False, placeholder=False):
    if sequence is None:
        sequence = page + 4
    pages = (total + size - 1) // size
    more = page < pages and not placeholder
    rows = [{"guid": guid, "fixture_value": 0} for guid in guids]
    raw = payload(None) if unknown else directory(rows or None, total, page=page, size=size,
                                                  reported_pages=0 if placeholder else pages,
                                                  nextPage=page + 1 if more else 0, hasNextPage=more)
    artifact = decode_disclosure_page(raw, page=page, page_size=size, http_status=200,
                                     field_sets=(("guid", "fixture_value"),),
                                     empty_receipt=empty_receipt(raw) if unknown else None)
    return BoundDisclosurePage(sha256(scope.encode()).hexdigest(), sha256(raw).hexdigest(),
                               sha256(f"fixture-receipt-{sequence}".encode()).hexdigest(),
                               sequence, page, size, total, artifact)


class HeilongjiangDisclosurePagingTests(unittest.TestCase):
    def test_fixed_query_closes_after_all_pages_including_short_tail(self):
        first = bound(1, 5, ("a", "b"))
        second = bound(2, 5, ("c", "d"))
        last = bound(3, 5, ("e",))
        result = reconcile_disclosure_query((first, second, last))
        self.assertEqual((result.state, result.pages_seen, result.rows_seen), ("covered_for_current_query", 3, 5))
        self.assertEqual((result.remaining_pages, result.remaining_rows), (0, 0))

    def test_short_tail_and_false_first_page_next_flag_leave_a_gap(self):
        first = bound(1, 5, ("a", "b"), placeholder=True)
        last = bound(3, 5, ("e",))
        first_only = reconcile_disclosure_query((first,))
        self.assertEqual((first_only.remaining_pages, first_only.remaining_rows), (2, 3))
        partial = reconcile_disclosure_query((first, last))
        self.assertEqual((partial.state, partial.remaining_pages, partial.remaining_rows), ("missing_pages", 1, 2))

    def test_explicit_zero_and_missing_source_total_remain_distinct(self):
        zero = reconcile_disclosure_query((bound(1, 0, ()),))
        self.assertEqual((zero.state, zero.source_total, zero.remaining_rows), ("covered_for_current_query", 0, 0))
        unknown = reconcile_disclosure_query((bound(1, 0, (), size=4, unknown=True),))
        self.assertEqual((unknown.state, unknown.source_total, unknown.remaining_rows), ("source_total_unknown", None, None))

    def test_rejects_mixing_queries_pagers_and_totals(self):
        first = bound(1, 5, ("a", "b"))
        second = bound(2, 5, ("c", "d"))
        for wrong, code in (
            (bound(2, 5, ("c", "d"), scope="different-fixture-query"), "scope_or_total_changed"),
            (bound(2, 4, ("c", "d")), "scope_or_total_changed"),
            (replace(second, ui_total=6), "ui_total_mismatch"),
            (replace(second, ui_page=3), "ui_page_mismatch"),
            (replace(second, request_sequence=first.request_sequence), "page_provenance_invalid"),
            (replace(second, receipt_sha256=""), "page_provenance_invalid"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(Fault, code):
                reconcile_disclosure_query((first, wrong))

    def test_replayed_page_and_repeated_record_block_coverage(self):
        first = bound(1, 4, ("a", "b"))
        repeated = bound(2, 4, ("c", "b"))
        with self.assertRaisesRegex(Fault, "repeated_record_identity"):
            reconcile_disclosure_query((first, repeated))
        second = bound(2, 4, ("c", "d"))
        with self.assertRaisesRegex(Fault, "replayed_or_unordered_page"):
            reconcile_disclosure_query((first, replace(second, source_sha256=first.source_sha256)))
        with self.assertRaisesRegex(Fault, "bound_first_page_required"):
            reconcile_disclosure_query((second,))
