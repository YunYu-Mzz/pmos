"""Synthetic dated Jilin queries through the production router and real decoder."""
import asyncio
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from observation_helpers import Page, Request, Response, Route
from sampling_helpers import profile
from test_production import ACCOUNT, approve, sample, set_production

from pmos import paging, production
from pmos.faults import Fault
from pmos.production_accounting import ProductionLog
from pmos.province import Province
from pmos.sampling_decoders import load_decoder

# JL-5 explicitly forced these dated specs without a proved request-body field.
# Their old sampling empties remain held by the production recheck gate.
JL5_FORCED_WITHOUT_PERIOD_MATCHER = frozenset("""
JL284 JL291 JL294 JL295 JL318 JL480 JL481 JL486 JL491 JL492 JL495 JL496
JL497 JL498 JL499 JL500 JL501 JL502 JL505 JL506 JL507 JL508 JL509 JL510 JL511 JL512 JL513 JL514
JL517 JL518 JL543 JL544 JL545 JL546 JL547 JL548 JL549 JL550 JL551 JL553 JL555 JL558
""".split())
JL5_FORCE_REASON = "剩下的直接全部加进去跑"
DAILY_MATCHERS = {"{period}", "{date}", "{date_compact}", "{start}", "{end}", "{start_compact}", "{end_compact}"}
MONTHLY_MATCHERS = {"{period}", "{month}", "{month_compact}", "{start}", "{end}", "{start_compact}", "{end_compact}"}
PERIOD_FIELD_NAMES = {"date", "day", "month", "period", "startdate", "enddate", "begindate", "querydate",
                      "tradedate", "businessdate", "startmonth", "endmonth", "startperiod", "endperiod"}


def period_matcher_fields(mapping, parent=""):
    for key, value in mapping.items():
        if not isinstance(key, str) or not all(key.split(".")):
            continue
        path = f"{parent}.{key}" if parent else key
        if isinstance(value, dict):
            yield from period_matcher_fields(value, path)
        else:
            yield path, value



class FixtureQuery:
    def __init__(self, page, gate, body, rows):
        self.page, self.gate, self.body, self.rows = page, gate, body, rows
        self.route = None
        self.handler = None

    async def invoke(self, expected):
        self.gate.expect(self.page, expected)
        response = Response(payload={"status": 0, "data": {
            "records": self.rows, "current": 1, "size": 1, "total": len(self.rows),
        }})
        response.headers = {"content-type": "application/json"}
        request = Request("https://example.invalid/sample-data", body=self.body, response=response)
        request.frame = self.page
        request.post_data_json = self.body
        self.route = Route(request)
        self.handler = asyncio.create_task(self.page.context.handler(self.route))
        await asyncio.sleep(0)


class JilinEnabledPeriodMatcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs = Province.load("jilin").datasets()

    def require_period_matcher(self, spec):
        templates = {"day": DAILY_MATCHERS, "month": MONTHLY_MATCHERS}.get(spec.period["kind"])
        if spec.status != "enabled" or not templates:
            return
        matcher = spec.request.get("match_request_body")
        if "match_request_body" not in spec.request and spec.id in JL5_FORCED_WITHOUT_PERIOD_MATCHER:
            last_enable = next((event for event in reversed(spec.history) if event.get("event") == "enabled"), {})
            self.assertEqual(last_enable.get("force_reason"), JL5_FORCE_REASON,
                             f"{spec.id} needs the JL-5 force reason for the documented exception")
            return
        message = f"{spec.id} needs a request.match_request_body period placeholder"
        self.assertIsInstance(matcher, dict, message)
        covered = any(isinstance(value, str) and value in templates
                      and (path.rsplit(".", 1)[-1].replace("_", "").lower() in PERIOD_FIELD_NAMES
                           or (spec.id, spec.period["kind"], path) == ("JL304", "month", "data.nowTime"))
                      for path, value in period_matcher_fields(matcher))
        self.assertTrue(covered, message)

    def test_enabled_daily_and_monthly_specs_have_dynamic_body_dates(self):
        for spec in self.specs.values():
            with self.subTest(dataset=spec.id):
                self.require_period_matcher(spec)

    def test_enablement_check_rejects_missing_static_unrelated_or_wrong_period_matchers(self):
        for name, wrong in (("JL261", "{month}"), ("JL263", "{date}")):
            spec = self.specs[name]
            self.require_period_matcher(replace(spec, status="enabled"))
            request = {key: value for key, value in spec.request.items() if key != "match_request_body"}
            for matcher in (None, {}, {"date": ""}, {"date": "2026-10-01"}, {"date": wrong},
                            {"pageSize": 200}):
                candidate = request if matcher is None else {**request, "match_request_body": matcher}
                with self.subTest(dataset=name, matcher=matcher), self.assertRaisesRegex(AssertionError, name):
                    self.require_period_matcher(replace(spec, request=candidate, status="enabled"))
            self.require_period_matcher(replace(spec, request=request, status="sampled"))
            self.require_period_matcher(replace(spec, request=request, period={"kind": "snapshot"}, status="enabled"))

    def test_nested_period_matcher_fields_require_the_right_period_kind(self):
        spec = replace(self.specs["JL263"], status="enabled")
        for matcher in ({"model.month": "{month_compact}"}, {"model": {"month": "{month_compact}"}}):
            with self.subTest(matcher=matcher):
                self.require_period_matcher(replace(spec, request=spec.request | {"match_request_body": matcher}))
        for matcher in ({"model.month": "{date}"}, {"model": {"pageSize": "{month}"}},
                        {"model..month": "{month}"}):
            with self.subTest(matcher=matcher), self.assertRaisesRegex(AssertionError, spec.id):
                self.require_period_matcher(replace(spec, request=spec.request | {"match_request_body": matcher}))

    def test_jl5_exception_is_fixed_to_a_named_spec_and_its_last_forced_enable(self):
        spec = self.specs["JL284"]
        request = {key: value for key, value in spec.request.items() if key != "match_request_body"}
        approved = {"event": "enabled", "force_reason": JL5_FORCE_REASON}
        approved_spec = replace(spec, status="enabled", request=request, history=[*spec.history, approved])
        self.require_period_matcher(approved_spec)
        cases = (
            replace(approved_spec, id="JL261"),
            replace(approved_spec, history=[*approved_spec.history, {"event": "enabled"}]),
            replace(approved_spec, history=[{**approved, "force_reason": JL5_FORCE_REASON + " "}]),
            replace(approved_spec, request=request | {"match_request_body": {"date": "2026-01-01"}}),
        )
        for invalid in cases:
            with self.subTest(dataset=invalid.id, matcher=invalid.request.get("match_request_body")), \
                    self.assertRaisesRegex(AssertionError, invalid.id):
                self.require_period_matcher(invalid)

    def test_trial_date_comparison_renders_each_period_even_on_a_later_page(self):
        for name, cases in (("JL261", (("2026-01-03", "2026-01-03"), ("2026-10-02", "2026-10-02"))),
                            ("JL263", (("2026-01", "202601"), ("2026-10", "202610")))):
            spec = self.specs[name]
            for period, wire in cases:
                with self.subTest(dataset=name, period=period):
                    request = paging.apply(spec.build(period), spec.request["pagination"], 2)
                    self.assertEqual(request["args"], [period, 2, 200])
                    self.assertEqual(request["match_request_body"], {"date": wire})

    def test_jl236_reviewed_nonempty_page_requires_shape_and_matching_dates(self):
        spec = self.specs["JL236"]
        decoder = load_decoder("jilin")
        day = "2026-01-05"
        row = {"date": day, "id": "fixture", "name": "合成系统", "point": 1,
               "pointData": 0.0, "pointName": "合成时段", "updateTime": "2026-01-06 00:00:00"}

        def decode(rows):
            raw = json.dumps({"code": 200, "success": True, "data": {"records": rows,
                              "current": 1, "size": 200, "total": len(rows), "pages": int(bool(rows))}}).encode()
            return production._decode(decoder, spec, day, 1, raw)

        page = decode([row, {**row, "point": 2}])
        self.assertEqual(len(page.rows), 2)
        self.assertTrue(page.pagination["all_pages_verified"])
        self.assertTrue(decode([]).empty)
        with self.assertRaisesRegex(Fault, "jilin_period_echo_mismatch"):
            decode([row, {**row, "date": "2026-01-06"}])
        incomplete = dict(row)
        del incomplete["pointData"]
        with self.assertRaisesRegex(Fault, "jilin_required_row_field_missing"):
            decode([row, incomplete])


class JilinProductionPeriodTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, kind, period, matcher, body, rows):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        province, tasks = profile(root, pages=(2,))
        spec = province.datasets()["fixture"]
        spec.period = {"kind": kind, "start": "2026-01" if kind == "month" else "2026-01-01", "end": "today"}
        spec.request["args"][0] = "{month}" if kind == "month" else "{date}"
        spec.source["decoder_contract"].update(
            response_period_fields=["month" if kind == "month" else "date"],
            response_period_format="compact_month" if kind == "month" else "iso_day",
        )
        spec.save()
        # Sample a different period with the same kind the handoff will verify.
        if kind == "month":
            plan = json.loads(tasks.read_bytes())
            for task in plan["tasks"]:
                task["period"] = "2026-01"
            tasks.write_text(json.dumps(plan))
        self.assertTrue((await sample(province, tasks, root, total=2))["completed_all"])
        set_production(province)
        spec = province.datasets()["fixture"]
        spec.request["match_request_body"] = matcher
        spec.save()
        trial_day = period + "-19" if kind == "month" else period
        with patch.dict("os.environ", PMOS_DATA=str(root / "production")):
            approve(province, root, 5, trial_date=trial_day)
            engine = production.ProductionEngine(province, ACCOUNT, load_decoder(province.id))
        self.addCleanup(engine.release)
        engine.state.write("unsent_streaks", {"fixture": 3, "outside": 2})
        page = Page()
        page.page = page
        gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, "jilin-period-fixture"),
                                         asyncio.Event(), dataset_paths={"/sample-data"},
                                         background_paths=(), telemetry_paths=())
        native = FixtureQuery(page, gate, body, rows)
        engine.transport = production.ProductionTransport(native, gate)
        fault = None
        async with gate:
            try:
                await asyncio.wait_for(engine.collect(spec, period), timeout=3)
            except Fault as error:
                fault = error
            if native.handler:
                await native.handler
        return engine, native.route, fault

    def assert_route_accounted(self, engine, route, *, forwards, outcome):
        db = engine.ledger.db
        self.assertEqual(route.continue_calls, forwards)
        self.assertEqual(route.abort_calls, 1 - forwards)
        self.assertEqual([tuple(row) for row in db.execute("SELECT charged,outcome FROM production_requests")],
                         [(forwards, "finished" if forwards else "not_sent")])
        self.assertEqual(engine.ledger.attempts_since_handoff(), forwards)
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], outcome)

    async def test_current_day_with_matching_nonempty_response_is_saved(self):
        day = "2026-10-02"
        spec = Province.load("jilin").datasets()["JL261"]
        engine, route, fault = await self.collect("day", day, spec.request["match_request_body"],
                                                  {"date": day}, [{"date": day}])
        self.assertIsNone(fault)
        self.assert_route_accounted(engine, route, forwards=1, outcome="success")
        self.assertEqual(engine.ledger.task("fixture", day, "")["status"], "saved")
        self.assertEqual(len(engine.archive.records("fixture")), 1)

    async def test_wrong_missing_and_wrong_type_date_never_send_even_if_response_would_be_empty(self):
        day = "2026-10-02"
        spec = Province.load("jilin").datasets()["JL261"]
        for body in ({"date": "2026-10-01"}, {}, {"date": 20261002}, {"date": "20261002"}):
            with self.subTest(body=body):
                engine, route, fault = await self.collect("day", day, spec.request["match_request_body"], body, [])
                self.assertTrue(fault.unsent)
                self.assert_route_accounted(engine, route, forwards=0, outcome="not_sent")
                attempt = engine.ledger.last_attempt("collect")["id"]
                with closing(engine.ledger.db.execute("SELECT identity_key FROM attempt_identities WHERE attempt_id=?",
                                                      (attempt,))) as cursor:
                    identity_key, = cursor.fetchone()
                self.assertFalse(engine.ledger.consumed_identity(identity_key))
                self.assertEqual(engine.ledger.task("fixture", day, "")["status"], "pending")
                self.assertEqual(engine.archive.records("fixture"), [])

    async def test_matching_request_with_wrong_response_period_is_failed_and_quarantined(self):
        day = "2026-10-02"
        engine, route, fault = await self.collect("day", day, {"date": "{date}"},
                                                  {"date": day}, [{"date": "2026-10-01"}])
        self.assertEqual(fault.code, "jilin_period_echo_mismatch")
        self.assert_route_accounted(engine, route, forwards=1, outcome="failed")
        self.assertEqual(engine.archive.records("fixture"), [])
        quarantine, = engine.quarantine.records("fixture")
        self.assertEqual(quarantine["reason"], fault.code)
        self.assertEqual(quarantine["sha256"], hashlib.sha256(route.request.answer.payload).hexdigest())

    async def test_empty_month_is_saved_only_for_exact_configured_nested_value(self):
        month = "2026-10"
        for wire, forwards in (({"model": {"month": "202610"}}, 1), ({"model": {"month": "2026-10"}}, 0)):
            with self.subTest(wire=wire):
                engine, route, fault = await self.collect("month", month, {"model.month": "{month_compact}"}, wire, [])
                self.assert_route_accounted(engine, route, forwards=forwards, outcome="empty" if forwards else "not_sent")
                self.assertEqual(engine.ledger.task("fixture", month, "")["status"], "empty" if forwards else "pending")
                self.assertEqual(engine.state.read("unsent_streaks"),
                                 {"outside": 2} if forwards else {"fixture": 3, "outside": 2})
                self.assertEqual(fault is None, bool(forwards))

    async def test_trial_month_uses_the_exact_compact_date_string(self):
        spec = Province.load("jilin").datasets()["JL263"]
        month = "2026-10"
        for body, forwards in (({"date": "202610"}, 1), ({"date": "2026-10"}, 0),
                               ({"date": "202609"}, 0), ({"date": 202610}, 0), ({"month": "202610"}, 0)):
            with self.subTest(body=body):
                engine, route, fault = await self.collect("month", month, spec.request["match_request_body"], body, [])
                self.assert_route_accounted(engine, route, forwards=forwards, outcome="empty" if forwards else "not_sent")
                self.assertEqual(engine.ledger.task("fixture", month, "")["status"], "empty" if forwards else "pending")
                self.assertEqual(fault is None, bool(forwards))
