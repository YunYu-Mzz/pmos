"""Synthetic fixtures for the two separately reviewed Heilongjiang response shapes."""
from contextlib import closing
from datetime import date, timedelta
import hashlib
from importlib.util import find_spec
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos import production, production_quarantine, production_reopen, sampling_decoders
from pmos.adapters.heilongjiang_gate import CandidateDecoder
from pmos.archive import Archive
from pmos.contracts import ParsedArtifact
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.sampling_decoders import load_decoder
from pmos.spec import DatasetSpec
from test_production import ACCOUNT
from test_production_reopen import DAY, MONTH, OLDER_MONTH, PID, PREVIOUS, ProductionCollectionFixture

MARKER = "◇"  # Synthetic only; not taken from a site reply.
PLACEHOLDER = dict.fromkeys(("NAME", "dataTime", "khyy"), MARKER)
PLAN_NOTICE = "fixture: maintenance plan absent"
PLAN_PLACEHOLDER = {"SBMC": PLAN_NOTICE}
CALENDAR = "heilongjiang_small_table_calendar_changed"
INTERVAL = "heilongjiang_small_table_plan_interval_changed"
PLAN_FIELDS_CHANGED = "heilongjiang_small_table_fields_changed"
NONEMPTY = "heilongjiang_nonempty_schema_not_yet_observed"
HL015_MONTH = "2026-04"
HL015_ROWS = [{"NAME": f"fixture-{i}", "dataTime": f"2026-04-{i:02d}_12:34", "khyy": "fixture text"} for i in (1, 30)]
MONTH_CHANGED = "heilongjiang_flat_month_changed"
MONTH_CALENDAR = "heilongjiang_flat_month_calendar_changed"
MIXED_PLACEHOLDER = "heilongjiang_flat_placeholder_mixed"


def payload(rows, **envelope):
    return json.dumps({"status": 0, "message": "", "data": rows, **envelope}).encode()


def plan_rows(day):
    start = f"{day}_08:00"
    next_day = date.fromisoformat(day) + timedelta(days=1)
    return [{"SBMC": f"synthetic-{i}", "JHKGSJ": start, "JHWGSJ": end}
            for i, end in enumerate((f"{day}_09:00", f"{next_day}_00:30", start, MARKER))]


def mixed_plan_rows(day):
    minute = f"{day}_08:00"
    intervals = [(minute + ":01", minute + ":02"), (minute + ":00", minute),
                 (minute, minute + ":01"), (minute + ":03", MARKER)]
    return plan_rows(day) + [{"SBMC": f"mixed-{i}", "JHKGSJ": start, "JHWGSJ": end}
                             for i, (start, end) in enumerate(intervals)]


def contract(dataset, enabled):
    if dataset == "HL033":
        return {"profile": "small_tables", "reviewed_profile": {"schema_version": 1,
                "scope": "bound_small_nonempty_table_source_fields_only", "menus": {dataset: "planned_interval"},
                "profiles": {"planned_interval": {"row_shape": "nonempty", "day_check": "selected_start_day",
                             "source_fields": {"SBMC": "text", "JHKGSJ": "local_minute", "JHWGSJ": "local_minute"}}}},
                **({"planned_interval_end_marker": MARKER} if enabled else {})}
    return {"profile": "flat", "field_sets": [], **({"placeholder_empty": {"marker": MARKER}} if enabled else {})}


def hl015_contract(**changes):
    return {**contract("HL015", True), "field_sets": [["NAME", "dataTime", "khyy"]],
            "string_fields": ["NAME", "dataTime", "khyy"], "month_field": "dataTime", **changes}


def hl033_contract(*, end_marker=True):
    return {**contract("HL033", end_marker), "placeholder_empty": {"fields": ["SBMC"], "marker": PLAN_NOTICE}}


def decoder():
    if find_spec("pmos.adapters.heilongjiang") is not None:
        return load_decoder(PID)

    # The combined tree uses the actual province decoder. The base tree can
    # exercise the bridge with a synthetic downstream field contract.
    def decode_flat(raw, dataset, contract, *, selected_period, **bindings):
        if dataset == "HL033":
            raise Fault(INTERVAL, "site_data")
        rows = json.loads(raw)["data"]
        if rows and not contract["field_sets"]:
            raise Fault(NONEMPTY, "site_data")
        for row in rows:
            if not any(row.keys() == set(fields) for fields in contract["field_sets"]):
                raise Fault("fixture_field_set_changed", "site_data")
            if any(type(row.get(field)) is not str for field in contract.get("string_fields", ())):
                raise Fault("heilongjiang_flat_string_field_changed", "site_data")
            if contract.get("month_echo") and (row["DYEAR"], row["DMONTH"]) != tuple(selected_period.split("-")):
                raise Fault(MONTH_CHANGED, "site_data")
        return ParsedArtifact(rows, not rows)
    return CandidateDecoder(SimpleNamespace(decode_candidate=decode_flat))


def replay(module, dataset, raw, *, enabled=True, declaration=None, period=None):
    period = period or (DAY if dataset == "HL033" else MONTH)
    spec = DatasetSpec(dataset, dataset, "enabled", {}, {}, {"kind": "json"},
                       source={"decoder_contract": contract(dataset, enabled) if declaration is None else declaration})
    return production_quarantine._complete_result(module, spec, period, None, {}, raw)


class ReviewedSentinelTests(unittest.TestCase):
    def setUp(self):
        self.decoder = decoder()

    def test_hl033_keeps_all_reviewed_intervals_verbatim(self):
        rows = plan_rows(DAY)
        raw = payload(rows)
        result, count, _ = replay(self.decoder, "HL033", raw)
        self.assertEqual((result.outcome.result, count, result.parsed.rows, result.response.body),
                         ("saved", 4, rows, raw))

    def test_hl033_saves_minutes_and_seconds_together_without_normalizing(self):
        rows = [{**row, "SBMC": f"fixture-{index}"} for index, row in enumerate((mixed_plan_rows(DAY) * 3)[:22])]
        raw = payload(rows)
        result, count, _ = replay(self.decoder, "HL033", raw, declaration=hl033_contract())
        self.assertEqual((result.outcome.result, count, result.parsed.rows, result.response.body),
                         ("saved", 22, rows, raw))

    def test_hl033_exact_plan_notice_and_ordinary_empty_list(self):
        raw = payload([PLAN_PLACEHOLDER])
        for end_marker in (True, False):
            with self.subTest(end_marker=end_marker):
                result, count, _ = replay(self.decoder, "HL033", raw, declaration=hl033_contract(end_marker=end_marker))
                self.assertEqual((result.outcome.result, count, result.parsed.rows, result.response.body), ("empty", 0, [], raw))
        with self.assertRaisesRegex(Fault, PLAN_FIELDS_CHANGED):
            replay(self.decoder, "HL033", raw)
        raw = payload([])
        result, count, _ = replay(self.decoder, "HL033", raw, declaration=hl033_contract())
        self.assertEqual((result.outcome.result, count, result.parsed.semantic_state, result.response.body),
                         ("empty", 0, "candidate_bound_empty_source_list", raw))

    def test_hl033_rejects_mixed_repeated_or_inexact_plan_notices(self):
        plan, *_ = plan_rows(DAY)
        for rows in ([PLAN_PLACEHOLDER, plan], [plan, PLAN_PLACEHOLDER], [PLAN_PLACEHOLDER] * 2,
                     [{**PLAN_PLACEHOLDER, "JHKGSJ": plan["JHKGSJ"]}], [{**plan, **PLAN_PLACEHOLDER}],
                     [{"SBMC": PLAN_NOTICE[:-1] + "x"}], [{"SBMC": PLAN_NOTICE + " "}], [{"SBMC": None}]):
            with self.subTest(rows=rows), self.assertRaisesRegex(Fault, PLAN_FIELDS_CHANGED):
                replay(self.decoder, "HL033", payload(rows), declaration=hl033_contract())

    def test_hl033_plan_notice_requires_exact_unpaged_success_envelope(self):
        raw = payload([PLAN_PLACEHOLDER])
        for body in (payload([PLAN_PLACEHOLDER], status=500), payload([PLAN_PLACEHOLDER], status="0"),
                     payload([PLAN_PLACEHOLDER], code=0), raw.replace(b'"SBMC":', b'"SBMC":"duplicate", "SBMC":')):
            with self.subTest(body=body), self.assertRaises(Fault):
                replay(self.decoder, "HL033", body, declaration=hl033_contract())
        review = {**hl033_contract(), "_pmos_dataset": "HL033", "expected_period": DAY}
        for binding in ({"request_page": 1}, {"_pmos_scope": {"fixture": "scoped"}}):
            with self.subTest(binding=binding), self.assertRaisesRegex(Fault, "heilongjiang_reviewed_unpaged_contract_required"):
                self.decoder.decode(raw, {**review, **binding})

    def test_hl033_still_rejects_wrong_day_reversed_time_and_unreviewed_formats(self):
        good = {"SBMC": "synthetic-seconds", "JHKGSJ": f"{DAY}_08:00:01", "JHWGSJ": f"{DAY}_08:00:02"}
        cases = [(INTERVAL, {"JHWGSJ": f"{DAY}_08:00:00"}),
                 (INTERVAL, {"JHWGSJ": f"{DAY}_08:00"}),
                 (INTERVAL, {"JHKGSJ": f"{PREVIOUS}_08:00:01"}),
                 (CALENDAR, {"JHWGSJ": f"{DAY}_08:00:02.500"}),
                 (CALENDAR, {"JHWGSJ": f"{DAY}T08:00:02"}),
                 (CALENDAR, {"JHKGSJ": f"{DAY}_08:00:01+08:00"}),
                 (CALENDAR, {"JHWGSJ": f"{DAY}_08:00:60"})]
        for reason, change in cases:
            with self.subTest(change=change), self.assertRaises(Fault) as caught:
                replay(self.decoder, "HL033", payload([good, {**good, **change}]))
            self.assertEqual((caught.exception.code, caught.exception.category), (reason, "site_data"))

    def test_hl033_refuses_invalid_dates_and_unreviewed_fields(self):
        normal, _, _, marker = plan_rows(DAY)
        for bad in ({**normal, "JHWGSJ": f"{DAY}_07:59"}, {**marker, "JHKGSJ": f"{PREVIOUS}_08:00"},
                    {**normal, "JHWGSJ": "unknown"}, {**normal, "JHWGSJ": " " + MARKER},
                    {**normal, "JHKGSJ": f"{DAY}_8:00"}, {**normal, "JHWGSJ": f"{DAY}_09:61"},
                    {**normal, "JHWGSJ": None}, {**normal, "other": "fixture"},
                    {key: value for key, value in normal.items() if key != "JHWGSJ"}):
            with self.subTest(row=bad), self.assertRaises(Fault) as caught:
                replay(self.decoder, "HL033", payload([normal, bad]))
            self.assertEqual(caught.exception.category, "site_data")

    def test_hl015_only_the_exact_placeholder_settles_empty(self):
        raw = payload([PLACEHOLDER])
        result, count, _ = replay(self.decoder, "HL015", raw)
        self.assertEqual((result.outcome.result, count, result.parsed.rows, result.response.body), ("empty", 0, [], raw))
        for body in (payload([PLACEHOLDER, {**PLACEHOLDER, "NAME": "fixture"}]), payload([PLACEHOLDER] * 2),
                     payload([{**PLACEHOLDER, "khyy": MARKER + " "}]), payload([{**PLACEHOLDER, "khyy": None}]),
                     payload([{"NAME": MARKER, "dataTime": MARKER}]), payload([{**PLACEHOLDER, "extra": MARKER}]),
                     raw.replace(b'"NAME":', b'"NAME":"different", "NAME":'),
                     payload([PLACEHOLDER], status="0"), payload([PLACEHOLDER], code=0),
                     payload([PLACEHOLDER], status=40302)):
            with self.subTest(body=body), self.assertRaises(Fault):
                replay(self.decoder, "HL015", body)

    def test_hl015_replays_the_ten_hl_5i_shapes(self):
        normal, second = HL015_ROWS
        cases = [
            ("two rows", HL015_ROWS, "saved"),
            ("single placeholder", [PLACEHOLDER], "empty"),
            ("extra field", [normal, {**second, "extra": "fixture"}], None),
            ("missing field", [normal, {key: val for key, val in second.items() if key != "khyy"}], None),
            ("non-string field", [normal, {**second, "khyy": 1}], "heilongjiang_flat_string_field_changed"),
            ("leading placeholder", [PLACEHOLDER, normal], MIXED_PLACEHOLDER),
            ("trailing placeholder", [normal, PLACEHOLDER], MIXED_PLACEHOLDER),
            ("two placeholders", [PLACEHOLDER, PLACEHOLDER], MIXED_PLACEHOLDER),
            ("wrong month", [normal, {**second, "dataTime": "2026-05-01_12:34"}], MONTH_CHANGED),
            ("invalid date", [normal, {**second, "dataTime": "2026-04-31_12:34"}], MONTH_CALENDAR),
        ]
        for name, rows, expected in cases:
            with self.subTest(name=name):
                raw = payload(rows)
                args = {"declaration": hl015_contract(), "period": HL015_MONTH}
                if expected in ("saved", "empty"):
                    result, count, _ = replay(self.decoder, "HL015", raw, **args)
                    kept = rows if expected == "saved" else []
                    self.assertEqual((result.outcome.result, count, result.parsed.rows, result.response.body),
                                     (expected, len(kept), kept, raw))
                else:
                    with self.assertRaises(Fault) as caught:
                        replay(self.decoder, "HL015", raw, **args)
                    self.assertEqual(caught.exception.category, "site_data")
                    if expected:
                        self.assertEqual(caught.exception.code, expected)

    def test_hl015_month_echo_is_minute_only_and_opt_in(self):
        for value in ("2026-04-01_12:34:56", "2026-04-01T12:34", "2026-04-01_24:00",
                      "2026-04-01_2:34", "2026-04-01_12:34 ", None):
            with self.subTest(value=value), self.assertRaisesRegex(Fault, MONTH_CALENDAR):
                replay(self.decoder, "HL015", payload([{**HL015_ROWS[0], "dataTime": value}]),
                       declaration=hl015_contract(), period=HL015_MONTH)
        spec = hl015_contract()
        del spec["month_field"]
        raw = payload(HL015_ROWS)
        result, count, _ = replay(self.decoder, "HL015", raw, declaration=spec, period="2026-03")
        self.assertEqual((result.outcome.result, count), ("saved", 2))
        with self.assertRaisesRegex(Fault, "heilongjiang_flat_month_binding_required"):
            replay(self.decoder, "HL015", payload([PLACEHOLDER]), declaration=hl015_contract(month_echo=True))

    def test_hl017_and_hl018_still_use_two_field_month_echo(self):
        spec = {"profile": "flat", "month_echo": True, "field_sets": [["DYEAR", "DMONTH", "fixture"]],
                "string_fields": ["DYEAR", "DMONTH", "fixture"]}
        row = {"DYEAR": "2026", "DMONTH": "04", "fixture": "reviewed"}
        for dataset in ("HL017", "HL018"):
            with self.subTest(dataset=dataset):
                result, count, _ = replay(self.decoder, dataset, payload([row]), declaration=spec, period=HL015_MONTH)
                self.assertEqual((result.outcome.result, count), ("saved", 1))
                with self.assertRaisesRegex(Fault, MONTH_CHANGED):
                    replay(self.decoder, dataset, payload([{**row, "DMONTH": "03"}]), declaration=spec, period=HL015_MONTH)

    def test_special_cases_are_opt_in_and_not_inherited_by_other_tables(self):
        with self.assertRaisesRegex(Fault, INTERVAL):
            replay(self.decoder, "HL033", payload([plan_rows(DAY)[2]]), enabled=False)
        with self.assertRaisesRegex(Fault, NONEMPTY):
            replay(self.decoder, "HL015", payload([PLACEHOLDER]), enabled=False)
        with self.assertRaisesRegex(Fault, NONEMPTY):
            replay(self.decoder, "HL017", payload([PLACEHOLDER]))


class ReviewedSentinelProductionTests(ProductionCollectionFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.decoder = decoder()
        for module in (production_quarantine, sampling_decoders):
            patcher = patch.object(module, "load_decoder", return_value=self.decoder)
            patcher.start()
            self.addCleanup(patcher.stop)

    def engine(self):
        return production.ProductionEngine(self.province, ACCOUNT, self.decoder, clock=lambda: self.clock)

    def set_contract(self, dataset, enabled, *, declaration=None):
        spec = self.province.datasets()[dataset]
        spec.source["decoder_contract"] = contract(dataset, enabled) if declaration is None else declaration
        spec.save()

    async def test_hl033_accepts_an_existing_seconds_quarantine_without_resending(self):
        self.write_spec("HL033")
        self.set_contract("HL033", True)
        self.handoff({"HL033": [DAY]})
        rows = mixed_plan_rows(DAY)
        with patch.object(self.decoder, "decode", side_effect=Fault(CALENDAR, "site_data")):
            await self.tick("HL033", rows=rows)
        attempt, = self.entries("attempts")
        requests = self.entries("production_requests")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", CALENDAR))

        status, stdout, error = self.accept(attempt["id"])
        self.assertEqual((status, error), (0, ""))
        raw = payload(rows)
        sha = hashlib.sha256(raw).hexdigest()
        receipt = json.loads(stdout)
        self.assertEqual((receipt["outcome"], receipt["source_sha256"], receipt["artifact_sha256"],
                          receipt["hold_released"]), ("saved", sha, sha, True))
        self.assertEqual(self.task("HL033", DAY)["status"], "saved")
        self.assertEqual(self.entries("attempts"), [attempt])
        self.assertEqual(self.entries("production_requests"), requests)
        self.assertEqual(self.entries("released_attempts"), [])
        originals = Archive(self.instance / "original", PID)
        kept, = originals.records("HL033")
        self.assertEqual((originals.root / kept["path"]).read_bytes(), raw)

    async def test_hl033_accepts_plan_notice_as_empty_and_keeps_both_sources(self):
        self.write_spec("HL033")
        self.set_contract("HL033", True)
        self.handoff({"HL033": [DAY, PREVIOUS]})
        await self.tick("HL033", rows=[PLAN_PLACEHOLDER])
        attempt, = self.entries("attempts")
        requests = self.entries("production_requests")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", PLAN_FIELDS_CHANGED))
        raw = payload([PLAN_PLACEHOLDER])
        digest = hashlib.sha256(raw).hexdigest()
        quarantine = Archive(self.instance / "quarantine", PID)
        source, = quarantine.records("HL033")

        self.set_contract("HL033", True, declaration=hl033_contract())
        status, stdout, error = self.accept(attempt["id"])
        self.assertEqual((status, error), (0, ""))
        receipt = json.loads(stdout)
        self.assertEqual((receipt["outcome"], receipt["source_sha256"], receipt["hold_released"]), ("empty", digest, True))
        self.assertEqual(self.task("HL033", DAY)["status"], "empty")
        self.assertEqual((quarantine.root / source["path"]).read_bytes(), raw)
        self.assertEqual(self.entries("attempts"), [attempt])
        self.assertEqual(self.entries("production_requests"), requests)
        self.assertEqual(self.entries("released_attempts"), [])

        await self.tick("HL033", rows=[PLAN_PLACEHOLDER])
        self.assertEqual(self.task("HL033", PREVIOUS)["status"], "empty")
        self.assertEqual(self.wire, [("HL033", DAY, 1), ("HL033", PREVIOUS, 1)])
        responses = Archive(self.instance / "responses", PID)
        saved, = responses.records("HL033")
        self.assertEqual((saved["outcome"], saved["sha256"], (responses.root / saved["path"]).read_bytes()),
                         ("empty", digest, raw))

    async def test_hl033_plan_notice_requires_http_200_in_production(self):
        self.write_spec("HL033")
        self.set_contract("HL033", True, declaration=hl033_contract())
        self.handoff({"HL033": [DAY]})
        await self.tick("HL033", rows=[PLAN_PLACEHOLDER], http=201)
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", "placeholder_empty_response_unverified"))
        self.assertEqual(self.task("HL033", DAY)["status"], "pending")
        quarantine = Archive(self.instance / "quarantine", PID)
        refused, = quarantine.records("HL033")
        self.assertEqual((quarantine.root / refused["path"]).read_bytes(), payload([PLAN_PLACEHOLDER]))

    async def test_hl015_accepts_an_existing_nonempty_quarantine_without_resending(self):
        self.write_spec("HL015", kind="month")
        self.set_contract("HL015", True)
        self.handoff({"HL015": [HL015_MONTH]})
        await self.tick("HL015", rows=HL015_ROWS)
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", NONEMPTY))
        requests = self.entries("production_requests")

        self.set_contract("HL015", True, declaration=hl015_contract())
        status, stdout, error = self.accept(attempt["id"])
        self.assertEqual((status, error), (0, ""))
        raw = payload(HL015_ROWS)
        sha = hashlib.sha256(raw).hexdigest()
        receipt = json.loads(stdout)
        self.assertEqual((receipt["outcome"], receipt["source_sha256"], receipt["artifact_sha256"], receipt["hold_released"]),
                         ("saved", sha, sha, True))
        self.assertEqual(self.task("HL015", HL015_MONTH)["status"], "saved")
        self.assertEqual(self.entries("attempts"), [attempt])
        self.assertEqual(self.entries("production_requests"), requests)
        self.assertEqual(self.entries("released_attempts"), [])
        self.assertEqual(self.wire, [("HL015", HL015_MONTH, 1)])
        archive = Archive(self.instance / "original", PID)
        original, = archive.records("HL015")
        self.assertEqual((archive.root / original["path"]).read_bytes(), raw)

    async def test_acceptance_matches_live_settlement_and_keeps_consumed_identities(self):
        self.write_spec("HL033")
        self.write_spec("HL015", kind="month")
        self.set_contract("HL033", False)
        self.set_contract("HL015", False)
        self.handoff({"HL033": [DAY, PREVIOUS], "HL015": [MONTH, OLDER_MONTH]})
        await self.tick("HL033", rows=plan_rows(DAY))
        await self.tick("HL015", rows=[PLACEHOLDER])
        old_attempts = self.entries("attempts")
        wire_requests = self.entries("production_requests")
        self.assertEqual({(row["dataset"], row["outcome"], row["reason"]) for row in old_attempts},
                         {("HL033", "failed", INTERVAL), ("HL015", "failed", NONEMPTY)})
        self.assertEqual(self.wire, [("HL033", DAY, 1), ("HL015", MONTH, 1)])
        old_holds = self.state.read("dataset_holds")
        other_hold = {"status": "paused", "reason": "synthetic_unrelated_pause"}
        self.state.write("dataset_holds", {**old_holds, "Other": other_hold})

        quarantined = Archive(self.instance / "quarantine", PID)
        originals = Archive(self.instance / "original", PID)
        responses = Archive(self.instance / "responses", PID)
        for attempt in old_attempts:
            dataset, period = attempt["dataset"], attempt["period"]
            self.set_contract(dataset, True)
            source, = quarantined.records(dataset)
            raw = payload(plan_rows(DAY) if dataset == "HL033" else [PLACEHOLDER])
            sha = hashlib.sha256(raw).hexdigest()
            expected = "saved" if dataset == "HL033" else "empty"
            self.assertEqual(old_holds[dataset]["attempt"], attempt["id"])
            status, out, err = self.accept(attempt["id"])
            self.assertEqual((status, err), (0, ""))
            receipt = json.loads(out)
            self.assertEqual((receipt["outcome"], receipt["source_sha256"], receipt["hold_released"]), (expected, sha, True))
            self.assertEqual(self.task(dataset, period)["status"], expected)
            self.assertEqual((quarantined.root / source["path"]).read_bytes(), raw)
            if expected == "saved":
                kept, = originals.records(dataset)
                self.assertEqual((originals.root / kept["path"]).read_bytes(), raw)
            else:
                self.assertEqual(originals.records(dataset), [])
        self.assertEqual(self.state.read("dataset_holds"), {"Other": other_hold})
        self.assertEqual(self.entries("attempts"), old_attempts)
        self.assertEqual(self.entries("production_requests"), wire_requests)
        self.assertEqual(self.entries("released_attempts"), [])
        with closing(Ledger(self.database, read_only=True)) as ledger:
            identities = list(ledger.db.execute("SELECT identity_key FROM attempt_identities"))
            self.assertTrue(all(ledger.consumed_identity(row[0]) for row in identities))

        await self.tick("HL033", rows=plan_rows(PREVIOUS))
        await self.tick("HL015", rows=[PLACEHOLDER])
        self.assertEqual(self.wire, [("HL033", DAY, 1), ("HL015", MONTH, 1),
                                     ("HL033", PREVIOUS, 1), ("HL015", OLDER_MONTH, 1)])
        self.assertEqual(self.task("HL033", PREVIOUS)["status"], "saved")
        self.assertEqual(self.task("HL015", OLDER_MONTH)["status"], "empty")
        self.assertEqual(self.state.read("dataset_holds"), {"Other": other_hold})
        sent = self.entries("attempts")[-1]
        self.assertEqual(sent["outcome"], "empty")
        saved, = responses.records("HL015")
        self.assertEqual((saved["outcome"], (responses.root / saved["path"]).read_bytes()),
                         ("empty", payload([PLACEHOLDER])))
        spec = self.province.datasets()["HL015"]
        self.assertEqual(production_reopen._verify_empty(self.province, self.instance, spec, OLDER_MONTH, "", sent["id"]),
                         saved["sha256"])
