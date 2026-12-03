"""Synthetic fixtures for the bound curve and wide-table replay contracts."""

from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import unittest

from pmos.adapters.heilongjiang import replay_large_table, replay_monthly_report, replay_quarter_hour_curve
from pmos.faults import Fault


CONTRACTS = Path(__file__).resolve().parents[1] / "provinces/heilongjiang/offline-replay"


def contract(name):
    return json.loads((CONTRACTS / f"{name}.json").read_bytes())


def body(rows, status=0):
    return json.dumps({"status": status, "message": "", "data": rows}).encode()


def curve(prefix, value):
    # Deliberately reverse wire field order. The field's name, not its position,
    # gives the time. A textual zero and a negative remain exact source values.
    return {f"{prefix}{i // 4:02d}{i % 4 * 15:02d}": value for i in range(96, 0, -1)}


class HeilongjiangNativeTableTests(unittest.TestCase):
    def test_numeric_curve_preserves_decimal_and_number_types_without_units(self):
        row = curve("v", 0)
        row["v2400"] = -1.25
        raw = body([row]).replace(b"-1.25", b"-1.2500")
        parsed = replay_quarter_hour_curve(raw, "HL020", contract("quarter_hour"), http_status=200)
        self.assertEqual(list(parsed.rows[0]), list(row))
        self.assertEqual(parsed.rows[0]["v2400"].as_tuple(), Decimal("-1.2500").as_tuple())
        self.assertIs(type(parsed.rows[0]["v0015"]), int)
        self.assertIsNone(parsed.unit)
        self.assertFalse(parsed.empty)
        self.assertFalse(parsed.summary()["full_dataset_coverage_verified"])

    def test_zero_text_is_data_and_the_same_shape_cannot_establish_a_unit(self):
        row = curve("v", "0.000")
        parsed = replay_quarter_hour_curve(body([row]), "HL024", contract("quarter_hour"), http_status=200)
        self.assertEqual(parsed.rows, [row])
        self.assertFalse(parsed.empty)
        self.assertIsNone(parsed.unit)
        with self.assertRaisesRegex(Fault, "curve_value_changed"):
            replay_quarter_hour_curve(body([row]), "HL020", contract("quarter_hour"), http_status=200)

    def test_curve_drift_and_business_refusal_are_separate_from_empty(self):
        profile = contract("quarter_hour")
        row = curve("p", "11.22")
        wrong_clock = dict(row)
        wrong_clock["p0000"] = wrong_clock.pop("p2400")
        for candidate in ([], None, [wrong_clock], [row, row], [{**row, "DAY": "2032-12-31"}]):
            with self.subTest(case=str(type(candidate))), self.assertRaisesRegex(Fault, "curve_grid_changed"):
                replay_quarter_hour_curve(body(candidate), "HL002", profile, http_status=200)
        for value in (None, "", "NaN", True, 0):
            with self.subTest(value=value), self.assertRaisesRegex(Fault, "curve_value_changed"):
                replay_quarter_hour_curve(body([{**row, "p0015": value}]), "HL002", profile, http_status=200)
        with self.assertRaisesRegex(Fault, "permission_denied"):
            replay_quarter_hour_curve(body(None, 40302), "HL002", profile, http_status=200)
        with self.assertRaisesRegex(Fault, "curve_reviewed_alias_required"):
            replay_quarter_hour_curve(body([row]), "HL022", profile, http_status=200)

    def test_hl063_retains_a_partial_grid_and_reports_missing_points(self):
        spec = json.loads((CONTRACTS.parent / "datasets/HL063.json").read_bytes())
        profile = spec["source"]["decoder_contract"]["reviewed_profile"]
        full = curve("v", "0.000")
        row = {field: value for field, value in full.items() if field >= "v1015"}
        row["v1015"] = "-1.2500"
        parsed = replay_quarter_hour_curve(body([row]), "HL063", profile, http_status=200)
        self.assertEqual(parsed.rows, [row])
        self.assertEqual(len(parsed.rows[0]), 56)
        self.assertEqual(parsed.summary()["missing_points"], sorted(set(full) - set(row)))
        self.assertEqual(len(parsed.summary()["missing_points"]), 40)
        self.assertEqual(replay_quarter_hour_curve(body([full]), "HL063", profile, http_status=200).rows, [full])
        for fields in ({}, {**row, "v1016": "0"}, {**row, "v1015": None}):
            with self.subTest(fields=sorted(fields)), self.assertRaisesRegex(Fault, "curve_(grid|value)_changed"):
                replay_quarter_hour_curve(body([fields]), "HL063", profile, http_status=200)
        with self.assertRaisesRegex(Fault, "curve_grid_changed"):
            replay_quarter_hour_curve(body([row]), "HL024", contract("quarter_hour"), http_status=200)

    def test_limits_preserve_zero_negative_direction_and_rendered_order(self):
        profile = contract("large_tables")
        rows = [{"ID": "1", "DEV": "fixture-alias-b", "F_LIMIT": "2.50", "R_LIMIT": "-3.75"},
                {"ID": "2", "DEV": "fixture-alias-a", "F_LIMIT": "0.00", "R_LIMIT": "0"}]
        original = body(rows)
        for alias in ("HL055", "HL056"):
            parsed = replay_large_table(original, alias, profile, http_status=200)
            self.assertEqual(parsed.rows, rows)
            self.assertIsNone(parsed.unit)
            self.assertTrue(all(len(row) == 4 for row in parsed.rows))
        with self.assertRaisesRegex(Fault, "display_ordinal_changed"):
            replay_large_table(body(rows[::-1]), "HL055", profile, http_status=200)
        with self.assertRaisesRegex(Fault, "fields_changed"):
            replay_large_table(body([{**rows[0], "DISPLAY_ONLY": None}]), "HL055", profile, http_status=200)

    def test_two_hour_grid_cannot_be_filled_with_unobserved_clocks(self):
        profile = contract("large_tables")
        row = {"ID": "1", "DEVICE": "fixture-device", **{f"V{i:02d}00": "0" for i in range(2, 25, 2)}}
        row["V0200"] = "-10.25"
        self.assertEqual(replay_large_table(body([row]), "HL054", profile, http_status=200).rows, [row])
        with self.assertRaisesRegex(Fault, "fields_changed"):
            replay_large_table(body([{**row, "V0100": "0"}]), "HL054", profile, http_status=200)
        with self.assertRaisesRegex(Fault, "value_changed"):
            replay_large_table(body([{**row, "V0200": "not a number"}]), "HL054", profile, http_status=200)

    def test_month_binding_never_claims_a_complete_calendar_month(self):
        profile = contract("large_tables")
        row = {"PLANTNAME": "fixture-plant", "GENERATORNAME": "fixture-unit", "DYEAR": "2032", "DMONTH": "12",
               "CAPACITY": "15", **{f"D{i:02d}": "0" for i in range(1, 31)}}
        opts = {"http_status": 200, "selected_month": "2032-12"}
        parsed = replay_large_table(body([row]), "HL065", profile, **opts)
        self.assertNotIn("D31", parsed.rows[0])
        self.assertEqual(parsed.rows, [row])
        self.assertFalse(parsed.summary()["full_dataset_coverage_verified"])
        with self.assertRaisesRegex(Fault, "month_changed"):
            replay_large_table(body([row]), "HL065", profile, http_status=200, selected_month="2032-10")
        with self.assertRaisesRegex(Fault, "month_required"):
            replay_large_table(body([{**row, "DMONTH": "02"}]), "HL065", profile,
                               http_status=200, selected_month="2032-02")
        with self.assertRaisesRegex(Fault, "month_required"):
            replay_large_table(body([row]), "HL065", profile, http_status=200)
        with self.assertRaisesRegex(Fault, "fields_changed"):
            replay_large_table(body([{**row, "D31": "0"}]), "HL065", profile, **opts)
        with self.assertRaisesRegex(Fault, "fields_changed"):
            replay_large_table(body([]), "HL065", profile, **opts)
        mixed = [row, deepcopy(row)]
        mixed[1]["DMONTH"] = "11"
        with self.assertRaisesRegex(Fault, "month_changed"):
            replay_large_table(body(mixed), "HL065", profile, **opts)

    def test_monthly_reports_preserve_source_layout_and_duplicate_rows(self):
        july = {"PLANTNAME": "fixture-plant", "GENERATORNAME": "fixture-unit", "DYEAR": "2032", "DMONTH": "07",
                "CAPACITY": "15", **{f"D{day:02d}": "0" for day in range(1, 31)}, "D30": "-2"}
        opts = {"http_status": 200, "selected_month": "2032-07"}
        parsed = replay_monthly_report(body([july, july]), "HL065", **opts)
        self.assertEqual(parsed.rows, [july, july])
        self.assertFalse(parsed.summary()["full_dataset_coverage_verified"])

        second_report = {**july, "NUM": "0", "AVERAGE": "-0.50", "D31": "0"}
        self.assertEqual(replay_monthly_report(body([second_report]), "HL066", **opts).rows, [second_report])
        june = {**second_report, "DMONTH": "06"}
        del june["D31"]
        self.assertEqual(replay_monthly_report(body([june]), "HL066", http_status=200, selected_month="2032-06").rows, [june])
        for alias, row in (("HL065", second_report), ("HL066", june), ("HL066", {**second_report, "DMONTH": "08"}),
                           ("HL066", {**second_report, "D10": None})):
            with self.subTest(alias=alias, fields=len(row)), self.assertRaises(Fault):
                replay_monthly_report(body([row]), alias, **opts)

    def test_monthly_report_empty_array_is_distinct_from_error_or_missing_data(self):
        opts = {"http_status": 200, "selected_month": "2032-02"}
        self.assertTrue(replay_monthly_report(body([]), "HL066", **opts).empty)
        with self.assertRaisesRegex(Fault, "permission_denied"):
            replay_monthly_report(body([], status=40302), "HL066", **opts)
        with self.assertRaisesRegex(Fault, "fields_changed"):
            replay_monthly_report(body(None), "HL066", **opts)
        with self.assertRaisesRegex(Fault, "alias_unreviewed"):
            replay_monthly_report(body([]), "HL064", **opts)
