"""Synthetic wall-clock grid fixtures, independent of the portal originals."""

from copy import deepcopy
import json
import unittest

from pmos.adapters.heilongjiang import replay_hourly_day
from pmos.faults import Fault


CONTRACT = {"schema_version": 1, "scope": "hourly_selected_day_through_next_midnight",
            "menus": {"HL900": {"dom_fields": ["NAME", "DATA_TIME", "SYNTHETIC"],
                                "finite_numeric_strings": ["SYNTHETIC"]}}}


def grid():
    stamps = [f"2032-12-31_{hour:02d}:00:00" for hour in range(1, 24)] + ["2033-01-01_00:00:00"]
    stamps[0], stamps[-1] = stamps[-1], stamps[0]
    return [{"NAME": "synthetic-label", "DATA_TIME": stamp, "SYNTHETIC": str(index - 1)}
            for index, stamp in enumerate(stamps)]


def replay(rows, *, day="2032-12-31", status=0):
    raw = json.dumps({"status": status, "message": "", "data": rows}).encode()
    return replay_hourly_day(raw, "HL900", CONTRACT, selected_date=day, http_status=200)


class HeilongjiangHourlyTests(unittest.TestCase):
    def test_next_year_midnight_is_valid_and_original_row_order_is_preserved(self):
        rows = grid()
        result = replay(rows)
        self.assertEqual(result.rows, rows)
        self.assertEqual([result.rows[0]["SYNTHETIC"], result.rows[1]["SYNTHETIC"]], ["-1", "0"])
        self.assertIsNone(result.unit)
        self.assertFalse(result.summary()["full_dataset_coverage_verified"])

    def test_rejects_wrong_date_duplicate_slots_and_timezone_invention(self):
        rows = grid()
        with self.assertRaisesRegex(Fault, "grid_changed"):
            replay(rows, day="2032-12-30")
        duplicate = deepcopy(rows)
        duplicate[0]["DATA_TIME"] = duplicate[1]["DATA_TIME"]
        zone = deepcopy(rows)
        zone[0]["DATA_TIME"] += "+08:00"
        for candidate in (rows[:-1], duplicate, zone):
            with self.assertRaisesRegex(Fault, "grid_changed"):
                replay(candidate)

    def test_rejects_null_numbers_and_a_business_refusal_without_creating_empties(self):
        rows = grid()
        rows[0]["SYNTHETIC"] = None
        with self.assertRaisesRegex(Fault, "row_fields_changed"):
            replay(rows)
        rows[0]["SYNTHETIC"] = "NaN"
        with self.assertRaisesRegex(Fault, "bound_numeric_field_changed"):
            replay(rows)
        with self.assertRaisesRegex(Fault, "permission_denied"):
            replay(None, status=40302)

    def test_single_source_label_cannot_silently_change_within_the_grid(self):
        rows = grid()
        rows[-1]["NAME"] = "other-fixture-label"
        with self.assertRaisesRegex(Fault, "label_changed_within_grid"):
            replay(rows)
