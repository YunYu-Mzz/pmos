"""Synthetic fixtures for bounds on small and positional source tables."""

from decimal import Decimal
import json
from pathlib import Path
import unittest

from pmos.adapters.heilongjiang import decode_candidate, replay_positional_curves, replay_small_table
from pmos.adapters.heilongjiang_gate import CandidateDecoder
from pmos.faults import Fault
from provinces.heilongjiang.small_table_options import build_candidate
from pmos.adapters import heilongjiang


CONTRACTS = Path(__file__).resolve().parents[1] / "provinces/heilongjiang/offline-replay"


def contract(name):
    return json.loads((CONTRACTS / f"{name}.json").read_bytes())


def body(data, status=0):
    return json.dumps({"status": status, "message": "", "data": data}, ensure_ascii=False).encode()


def small(alias, data, *, status=0, http_status=200, **bindings):
    return replay_small_table(body(data, status), alias, contract("small_tables"), http_status=http_status, **bindings)


def positional(data, *, status=0, alias="HL022", http_status=200):
    return replay_positional_curves(body(data, status), alias, contract("positional_curves"), http_status=http_status)


def production_candidate(alias, rows):
    spec = json.loads((CONTRACTS.parent / 'datasets' / f'{alias}.json').read_bytes())
    return decode_candidate(body(rows), alias, spec['source']['decoder_contract'], http_status=200)


class HeilongjiangSmallAndPositionalTests(unittest.TestCase):
    def test_hl060_retains_same_name_values_in_source_order(self):
        row = {'NAME': 'fixture unit class', 'VALUE': '0'}
        repeated = production_candidate('HL060', [row, row])
        self.assertEqual(repeated.rows, [row, row])
        self.assertEqual(repeated.semantic_state, 'small_table_source_fields_only')
        rows = [{**row, 'VALUE': '1'}, row, row]
        result = production_candidate('HL060', rows)
        self.assertEqual(result.rows, rows)
        self.assertEqual(result.semantic_state, 'small_table_same_name_multiple_values')
        with self.assertRaisesRegex(Fault, 'small_table_choice_changed'):
            production_candidate('HL060', [row, {**row, 'NAME': 'other fixture'}])
        with self.assertRaisesRegex(Fault, 'small_table_number_changed'):
            production_candidate('HL060', [row, {**row, 'VALUE': 'NaN'}])
        day = '2026-11-19'
        candidate = build_candidate('HL060', day, [row['NAME']])
        decoder = CandidateDecoder(heilongjiang)
        context = {**candidate.source['decoder_contract'], '_pmos_dataset': candidate.id, 'expected_period': day,
                   '_pmos_scope': candidate.scopes[0]}
        self.assertEqual(decoder.decode(body(rows), context).rows, rows)
        with self.assertRaisesRegex(Fault, 'small_table_choice_changed'):
            decoder.decode(body([{**row, 'NAME': 'other fixture'}]), context)

    def test_hl056_retains_exact_display_repeat_and_refuses_ordinal_conflict(self):
        row = {'ID': '1', 'DEV': 'fixture device A', 'F_LIMIT': '0', 'R_LIMIT': '-1.5'}
        next_row = {**row, 'ID': '2', 'DEV': 'fixture device B'}
        self.assertEqual(production_candidate('HL056', [row, row, next_row]).rows, [row, row, next_row])
        with self.assertRaisesRegex(Fault, 'display_ordinal_changed'):
            production_candidate('HL056', [row, {**row, 'R_LIMIT': '1'}, next_row])

    def test_positional_curves_keep_duplicates_source_order_numbers_and_no_clocks(self):
        columns = {f"h{i:02d}": i for i in range(96, 0, -1)}
        columns["h14"], columns["h25"] = 0, -1.125
        result = positional([columns, columns])
        self.assertEqual(len(result.rows), 2)
        self.assertEqual(list(result.rows[0]), list(columns))
        self.assertEqual(result.rows[0], result.rows[1])
        self.assertEqual(result.rows[0]["h25"], Decimal("-1.125"))
        self.assertEqual(result.rows[0]["h14"], 0)
        self.assertIsNone(result.unit)
        self.assertEqual(result.semantic_state, "positional_source_fields_clock_binding_unverified")
        self.assertFalse(result.summary()["full_dataset_coverage_verified"])

    def test_positional_curves_refuse_changed_source_without_treating_it_as_empty(self):
        columns = {f"h{i:02d}": 0 for i in range(1, 97)}
        wrong = dict(columns)
        wrong["h00"] = wrong.pop("h96")
        for candidate in ([wrong], [], None):
            with self.assertRaisesRegex(Fault, "positional_fields_changed"):
                positional(candidate)
        for value in (False, "0.0", None):
            with self.assertRaisesRegex(Fault, "positional_number_changed"):
                positional([{**columns, "h07": value}])
        with self.assertRaisesRegex(Fault, "reviewed_alias_required"):
            positional([columns], alias="HL002")
        with self.assertRaisesRegex(Fault, "permission_denied"):
            positional(None, status=40302)

    def test_scalar_preserves_zero_negative_and_signed_text_and_binds_choice(self):
        row = {"NAME": "synthetic-zone", "RESERVE1": "-10.250", "VALUE": "-0.000"}
        replay = small("HL061", [row], selected_choice="synthetic-zone")
        self.assertEqual(replay.rows, [row])
        self.assertIsNone(replay.unit)
        self.assertFalse(replay.empty)
        with self.assertRaisesRegex(Fault, "choice_changed"):
            small("HL061", [row], selected_choice="other-zone")
        with self.assertRaisesRegex(Fault, "bindings_required"):
            small("HL061", [row])
        with self.assertRaisesRegex(Fault, "number_changed"):
            small("HL061", [{**row, "VALUE": "NaN"}], selected_choice="synthetic-zone")
        with self.assertRaisesRegex(Fault, "string_required"):
            small("HL061", [{**row, "VALUE": None}], selected_choice="synthetic-zone")

    def test_small_table_failure_and_unbound_query_empty_remain_distinct(self):
        for alias in ("HL053", "HL060"):
            with self.assertRaisesRegex(Fault, "small_table_fields_changed"):
                small(alias, [], selected_choice="synthetic-zone")
            with self.assertRaisesRegex(Fault, "permission_denied"):
                small(alias, None, status=40302, selected_choice="synthetic-zone")
            with self.assertRaisesRegex(Fault, "rate_limited"):
                small(alias, None, http_status=429, selected_choice="synthetic-zone")

    def test_text_intervals_preserve_offset_strings_and_do_not_add_an_ordinal(self):
        row = {"device_name": "synthetic-device", "v_level": "sample voltage category",
               "begin_time": "2032-01-10T02:03:04.500+05:30", "end_time": "2032-01-12T02:03:04.600+05:30",
               "ptype": "sample category", "update_time": "2032-01-11T02:03:04.700+05:30"}
        self.assertEqual(small("HL019", [row, row]).rows, [row, row])
        with self.assertRaisesRegex(Fault, "calendar_changed"):
            small("HL019", [{**row, "begin_time": "2032-01-10T02:03:04.500+05:90"}])
        with self.assertRaisesRegex(Fault, "fields_changed"):
            small("HL019", [{**row, "ORDER": "1"}])
        with self.assertRaisesRegex(Fault, "bindings_required"):
            small("HL019", [row], selected_day="2032-01-10")

    def test_plan_window_preserves_duplicate_and_next_day_without_rewriting_times(self):
        row = {"SBMC": "synthetic-asset", "JHKGSJ": "2032-12-31_12:00", "JHWGSJ": "2033-01-01_00:00"}
        self.assertEqual(small("HL033", [row, row], selected_day="2032-12-31").rows, [row, row])
        with self.assertRaisesRegex(Fault, "plan_interval_changed"):
            small("HL033", [row], selected_day="2032-12-30")
        with self.assertRaisesRegex(Fault, "plan_interval_changed"):
            small("HL033", [{**row, "JHWGSJ": "2032-12-31_11:59"}], selected_day="2032-12-31")
        with self.assertRaisesRegex(Fault, "calendar_changed"):
            small("HL033", [{**row, "JHWGSJ": "2033-01-01_00:00+00:00"}], selected_day="2032-12-31")

    def test_rule_text_is_retained_without_deriving_capacity_or_threshold_values(self):
        desc = {"DESCTEXT": "示例规则：当达到 15 MW 时，核对另一项 5 MW 上限。"}
        self.assertEqual(small("HL029", [desc]).rows, [desc])
        texts = {"plantName": "synthetic-plant", "fgrq": "示例条件 > 80 MW",
                 "grzq": "示例两处上限 5 万千瓦、12 MW", "grcmq": "示例条件尚无设定"}
        result = small("HL032", [texts, texts])
        self.assertEqual(result.rows, [texts, texts])
        self.assertIsNone(result.unit)

    def test_compact_business_date_is_checked_but_metadata_remains_opaque(self):
        row = {"GUID": "fixture-a", "BUSINESS_TIME": "20320229", "APPLY_ID": "fixture-b",
               "ID": "fixture-c", "NAME": "fixture-choice", "REASON": "fixture-note"}
        bindings = {"selected_day": "2032-02-29", "selected_choice": "fixture-choice"}
        self.assertEqual(small("HL034", [row], **bindings).rows, [row])
        with self.assertRaisesRegex(Fault, "business_date_changed"):
            small("HL034", [{**row, "BUSINESS_TIME": "20320228"}], **bindings)
        with self.assertRaisesRegex(Fault, "calendar_changed"):
            small("HL034", [{**row, "BUSINESS_TIME": "20310229"}], **bindings)
