"""A whole-day experiment must stay a candidate with a single typed identity."""

import json
from types import SimpleNamespace
import unittest

from pmos.browser.sampling import _matches
from pmos.faults import Fault
from pmos.production import _decode
from pmos.province_registry import registration
from pmos.sampling_decoders import load_decoder
from pmos.spec import SpecError
from provinces.heilongjiang.whole_day_candidates import CHANNELS, DAY, NODES, build_candidate


class HeilongjiangWholeDayTests(unittest.TestCase):
    def test_candidate_matches_only_its_typed_filter_and_exact_day(self):
        for dataset in sorted(NODES | CHANNELS):
            channel = dataset in CHANNELS
            for empty_string, blank in ((False, None), (True, "")):
                with self.subTest(dataset=dataset, empty_string=empty_string):
                    choice = "synthetic type" if channel else None
                    spec = build_candidate(dataset, empty_string=empty_string, reviewed_data_type=choice)
                    self.assertEqual(spec.status, "candidate")
                    self.assertEqual(spec.periods_to_collect(), [DAY])
                    self.assertEqual(registration("heilongjiang").plan(spec)["dataset"], spec.id)
                    request = spec.build(DAY)
                    field = "corridor" if channel else "name"
                    date = {"date": DAY, "mdate": DAY, "dataType": choice} if channel else {"date": DAY}
                    frame = object()
                    wire = SimpleNamespace(url="https://fixture.invalid" + request["path"], method="POST")
                    for body, expected in (({**date, field: blank}, True), (date, False),
                                           ({**date, field: "" if blank is None else None}, False),
                                           ({**date, field: blank, "date": "2026-10-30"}, False)):
                        wire.post_data_json = body
                        self.assertEqual(_matches(wire, frame, frame, request), expected)
                    if channel:
                        wire.post_data_json = {**date, field: blank, "dataType": "wrong type"}
                        self.assertFalse(_matches(wire, frame, frame, request))
        with self.assertRaisesRegex(SpecError, "channel_type_evidence_required"):
            build_candidate("HL022")

    def test_candidate_keeps_multiple_source_rows_but_requires_successful_list(self):
        spec = build_candidate("HL024")
        decoder = load_decoder("heilongjiang")

        def raw(data, status=0):
            return json.dumps({"status": status, "message": "", "data": data}).encode()

        rows = [{"fixture": "one", "p0015": 0}, {"fixture": "two", "p0030": -1, "other": None}]
        result = _decode(decoder, spec, DAY, None, raw(rows), period_bound=True)
        self.assertEqual(result.rows, rows)
        self.assertEqual(result.semantic_state, "whole_day_source_rows_coverage_unverified")
        self.assertTrue(_decode(decoder, spec, DAY, None, raw([]), period_bound=True).empty)
        for response in (raw(None), raw([1]), raw(rows, 500)):
            with self.assertRaises(Fault):
                _decode(decoder, spec, DAY, None, response, period_bound=True)
