"""Formal empty-listing settlement with a private ledger and loopback browser."""
import asyncio
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from functools import partial
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos import periods, production_directory_empty as empty, production_ownership as ownership
from pmos.browser.sampling import guard_browser
from pmos.contracts import ParsedArtifact, ParsedDirectoryEmpty, canonical
from pmos.faults import Fault
from pmos.production import ProductionComponent, ProductionEngine, ProductionGate, ProductionTransport
from pmos.production_accounting import ProductionLog
from pmos.production_handoff import validate_scope
from pmos.province_registry import GateRegistration, registration
from pmos.validate import Response
from test_directory_evidence import FRAME, HTML, REGISTERED, digest, navigation_plan, FixtureNavigator
from test_production_review import ReviewFixture

CONFIG, TARGET = ownership.DISCLOSURE_CONFIGURATION, "/px-settlement-infpubquery/ipDisclosureApply/getData"
ZERO = {"pageNum": 1, "pageSize": 20, "total": 0, "list": None}


def answer(data):
    return canonical({"status": 0, "message": "", "data": data})


def fixture_case(test, mode, dataset=None, *, registered=False, period=None):
    fixture = ReviewFixture(test, directory=True, dataset=dataset or (
        "HL098" if mode == ownership.NO_COLUMN else "HL178"), target_path=TARGET,
        query_hook=True, period=period or periods.today().isoformat())
    if not registered:
        nav = registration("heilongjiang").navigation_class.split(":")[0]
        module = SimpleNamespace(HeilongjiangNavigation=FixtureNavigator, navigation_plan=navigation_plan,
                                 same_route=lambda url, route, origin: url == origin + route)
        fixture.resources.enter_context(patch.dict("sys.modules", {nav: module}))
    fixture.resources.enter_context(patch.object(GateRegistration, "plan",
        new=lambda rules, spec: rules.navigation()[0].navigation_plan(spec)))
    spec = fixture.spec
    spec.request.update(frame=FRAME, pagination={"page": "args.1", "page_size": 20, "first_page": 1,
                                               "records": "data.list", "total": "data.total"})
    menu_sha = sha256(b"directory").hexdigest()
    spec.request["prepare"][0]["args"] = {"dataset": spec.id, "title": "Report", "component": "operationOrganizationQuery",
        "documentPath": FRAME.split("#")[0], "route": FRAME.split("#")[1], "menuIdentitySha256": menu_sha,
        "queryText": "查 询", "periodKind": "snapshot", "preparePeriod": None, "preparePageSize": 20}
    spec.source.update(menu_path=["综合披露", "Branch", "Report"], menu_identity_sha256=menu_sha,
        decoder_contract={"profile": "directory", "directory_ownership": {
            "mode": ownership.RESPONSE_PINNED, "query_model_sha256": digest({"menuId": "directory"}),
            "configuration_path": CONFIG, "empty_listing": mode,
            **({"configuration_column": {"array_path": "data", "field": "guid"},
                "response": {"row_field": "informationId", "column_sha256": digest("own-column")}}
               if mode == ownership.CONFIGURED_ZERO else {})}})
    spec.save()
    return fixture


class DirectoryEmptyContracts(unittest.TestCase):
    def test_real_province_empty_modes_match_their_registration(self):
        if not REGISTERED:
            self.skipTest("requires merged Heilongjiang specifications")
        from pathlib import Path
        from pmos.province import Province

        province = Province.load("heilongjiang", Path(__file__).resolve().parents[1] / "provinces")
        rules = registration(province.id)
        specs = province.datasets()
        pins = ownership.validate_pins(rules, specs)
        allowed = {ownership.CONFIGURED_ZERO: rules.production_directory_configured_zeros,
                   ownership.NO_COLUMN: rules.production_directory_empty_configurations}
        for dataset, spec in specs.items():
            declaration = (spec.source.get("decoder_contract") or {}).get("directory_ownership") or {}
            if "empty_listing" not in declaration:
                with self.subTest(dataset=dataset):
                    pin = ownership.rule(rules, specs, spec)
                    self.assertIsNone(getattr(pin, "empty_listing", None))
                continue
            with self.subTest(dataset=dataset):
                mode = declaration["empty_listing"]
                self.assertIn(mode, allowed)
                self.assertIn(dataset, allowed[mode])
                pin = pins[dataset]
                self.assertEqual(pin.empty_listing, mode)
                self.assertTrue(ownership.navigation_plan(rules, spec, pin)["query_hook"])
                if mode == ownership.CONFIGURED_ZERO:
                    field = "memberType" if pin.member_record_key else "guid"
                    self.assertEqual(declaration["configuration_column"], {"array_path": "data", "field": field})
                    summary = declaration["response"]["column_sha256"]
                    self.assertTrue(ownership.is_digest(summary))
                    self.assertEqual(pin.response_sha256, summary)
                else:
                    self.assertIsNone(pin.configuration_column)
                    self.assertIsNone(pin.response_sha256)

    def test_reviewed_modes_and_all_other_dataset_ids(self):
        rules = registration("heilongjiang")
        for dataset in (rules.production_directory_configured_zeros | rules.production_directory_empty_configurations) - ownership.MEMBER_ANCHORS.keys():
            kind = ownership.NO_COLUMN if dataset in rules.production_directory_empty_configurations else ownership.CONFIGURED_ZERO
            with self.subTest(dataset=dataset), closing(fixture_case(self, kind, dataset)) as fixture:
                spec = validate_scope(fixture.province, [dataset])[dataset]
                pin = ownership.validate_pins(rules, {dataset: spec})[dataset]
                self.assertEqual(pin.empty_listing, kind)
                self.assertEqual(pin.response_sha256, None if kind == ownership.NO_COLUMN else digest("own-column"))
        for kind in ownership.EMPTY_MODES:
            with self.subTest(kind=kind), closing(fixture_case(self, kind, "HL229")) as fixture:
                with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
                    validate_scope(fixture.province, [fixture.dataset])

    def test_modes_cannot_mix_columns_or_reuse_a_menu(self):
        fixture = fixture_case(self, ownership.NO_COLUMN)
        spec = fixture.spec
        rules = registration("heilongjiang")
        with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
            ownership.validate_pins(registration("jilin"), {spec.id: spec})
        column = spec.source["decoder_contract"]["directory_ownership"]
        column["response"] = {"row_field": "informationId", "column_sha256": digest("made-up-column")}
        with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
            ownership.validate_pins(rules, {spec.id: spec})
        del column["response"]
        other = replace(spec, id="HL174")
        with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
            ownership.validate_pins(rules, {spec.id: spec, other.id: other})

    def test_no_column_keeps_source_total_unknown_and_zero_checks_actual_types(self):
        facts = empty.shape(answer(None), ownership.NO_COLUMN, 20)
        self.assertIsNone(facts["source_total"])
        self.assertEqual(facts["reason"], "no_column_configured")
        self.assertEqual(empty.shape(answer(ZERO), ownership.CONFIGURED_ZERO, 20)["source_total"], 0)
        for changed in ({"total": False}, {"total": "0"}, {"pageNum": 2}, {"pageSize": 10}, {"total": 1},
                        {"list": [{}]}, {"pages": 1}):
            with self.subTest(changed=changed):
                self.assertIsNone(empty.shape(answer({**ZERO, **changed}), ownership.CONFIGURED_ZERO, 20))
        self.assertIsNone(empty.shape(answer(ZERO), ownership.NO_COLUMN, 20))
        self.assertIsNone(empty.shape(b'{"status":0,"message":"","data":[],"data":null}', ownership.NO_COLUMN, 20))


class DirectoryEmptyWithoutOptIn(unittest.IsolatedAsyncioTestCase):
    async def test_zero_rows_without_empty_declaration_are_quarantined(self):
        for data in (ZERO, None):
            with self.subTest(data=data), closing(fixture_case(self, ownership.CONFIGURED_ZERO, registered=REGISTERED)) as fixture:
                declaration = fixture.spec.source["decoder_contract"]["directory_ownership"]
                del declaration["empty_listing"]
                fixture.spec.save()
                spec = validate_scope(fixture.province, [fixture.dataset])[fixture.dataset]
                engine = ProductionEngine(fixture.province, fixture.identity.account_alias,
                                          SimpleNamespace(decode=lambda *_: ParsedArtifact([], True)))
                try:
                    self.assertIsNone(engine._ownership_for(spec).empty_listing)
                    engine.state.set_control(collect=True)
                    gate = SimpleNamespace(period_bound=False, file_cdp=None)
                    engine.transport = ProductionTransport(None, gate)
                    raw = answer(data)
                    log = ProductionLog(engine.ledger, "empty-without-opt-in")

                    async def send(request):
                        attempt = log.attempt = request["_pmos_attempt"]
                        log.append({"event": "business_request", "sequence": 1, "path": TARGET, "method": "POST"})
                        log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
                        gate.ownership_reply = (attempt, ownership.sha(raw), {
                            "mode": ownership.RESPONSE_PINNED, "response_column_sha256": digest("own-column")})
                        return Response(200, "application/json", raw)

                    with patch.object(engine.transport, "send", new=send):
                        await engine.tick()
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", ownership.PENDING))
                    self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                    self.assertEqual(engine.archive.records(), [])
                    kept, = engine.quarantine.records()
                    self.assertEqual((kept["ownership_reason"], kept["sha256"]),
                                     ("response_column_unproven", ownership.sha(raw)))
                finally:
                    engine.release()


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
class DirectoryEmptyBrowser(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def browser(self, fixture, mode, config, target, *, status=200):
        from test_navigation_inspection_fixture import NavigationInspectionFixture

        received = []
        html = HTML.replace("__MODE__", mode).encode()

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                self.reply(html, "text/html; charset=utf-8", 200)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with closing(sqlite3.connect(fixture.database.as_uri() + "?mode=ro", uri=True)) as db:
                    row = db.execute("SELECT charged,outcome FROM production_requests WHERE path=? "
                                     "AND charged=1 ORDER BY started_at DESC LIMIT 1", (self.path,)).fetchone()
                received.append((self.path, body.get("fixture"), tuple(row) if row else None))
                if mode == "formal_duplicate" and self.path == TARGET:
                    time.sleep(.35)  # Leave the other request observable while the intended one is in flight.
                self.reply(config if self.path == CONFIG else target, "application/json", 200 if self.path == CONFIG else status)

            def reply(self, body, media, status):
                self.send_response(status)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        async with NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            fixture.province.origin = origin
            await page.goto(origin + FRAME)
            yield page, received

    def engine(self, fixture, page, run, *, target_path=TARGET, decoder=None):
        def decode(raw, contract):
            data = json.loads(raw)["data"]
            if not data or not data["list"] or data["pageNum"] != contract["request_page"]:
                raise Fault("fixture_nonempty_only", "site_data")
            return ParsedArtifact(data["list"], False)

        engine = ProductionEngine(fixture.province, fixture.identity.account_alias, decoder or SimpleNamespace(decode=decode))
        fixture.resources.callback(engine.release)
        engine.state.set_control(collect=True)
        engine.policy = replace(engine.policy, request_timeout_seconds=3)
        gate = ProductionGate(page, engine, ProductionLog(engine.ledger, run), asyncio.Event(),
                              dataset_paths={target_path}, background_paths=(), telemetry_paths=())
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        gate.navigation_registration = replace(gate.navigation_registration, production_entry_drain_seconds=None,
                                               production_entry_remount_max_seconds=None, production_target_start_timeout_seconds=.8)
        native = ProductionComponent(page, fixture.province, gate)
        native.select_frame = gate.navigation_registration.select_frame(page, fixture.province, gate)
        engine.transport = ProductionTransport(native, gate)
        return engine, gate

    async def collect(self, fixture, engine, gate, *, crash=False):
        engine.acquire()
        collect = partial(engine.collect, fixture.province.datasets()[fixture.dataset], fixture.period)
        async with guard_browser(gate.page, gate), gate:
            if not crash:
                await engine.tick()
                return
            with patch.object(engine, "_settle_collected", side_effect=RuntimeError("before_task_settlement")):
                with self.assertRaisesRegex(RuntimeError, "before_task_settlement"):
                    await collect()
            self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
            self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "empty")
            with patch.object(engine.transport, "send", side_effect=AssertionError("must_not_resend")):
                return await collect()

    async def test_configured_and_unconfigured_home_settle_once_and_resume_without_sending(self):
        queued_day = (periods.today() - timedelta(days=1)).isoformat()
        for kind, expected, config, target in (
            (ownership.CONFIGURED_ZERO, empty.CONFIGURED_EMPTY, answer([{"guid": "own-column"}]), answer(ZERO)),
            (ownership.NO_COLUMN, empty.NO_COLUMN, answer([]), answer(None)),
        ):
            with self.subTest(kind=kind), closing(fixture_case(self, kind, registered=REGISTERED, period=queued_day)) as fixture:
                async with self.browser(fixture, "formal_duplicate", config, target) as (page, received):
                    engine, gate = self.engine(fixture, page, "formal-empty")
                    result = await self.collect(fixture, engine, gate, crash=True)
                    self.assertIsInstance(result.parsed, ParsedDirectoryEmpty)
                    self.assertIsNone(engine.state.blocked())
                    self.assertEqual(received, [(CONFIG, None, (1, "pending")), (TARGET, "explicit", (1, "pending"))])
                    task = engine.ledger.task(fixture.dataset, fixture.period)
                    self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]), ("empty", expected, None))
                    attempt = engine.ledger.last_attempt("collect")["id"]
                    proof = ownership.wire_proof(engine.ledger, attempt, ownership.sha(target))
                    self.assertEqual(proof[empty.PROOF]["source_total"], None if kind == ownership.NO_COLUMN else 0)
                    self.assertEqual(proof[empty.PROOF]["mount"], proof["configuration_mount"])
                    self.assertEqual(engine.responses.records(fixture.dataset)[0]["sha256"], ownership.sha(target))
                    rejected = engine.ledger.db.execute("SELECT reason FROM production_requests WHERE path=? AND charged=0",
                                                       (TARGET,)).fetchall()
                    self.assertGreaterEqual(len(rejected), 2)  # Menu default and extra HTTP request did not spend a slot.
                    self.assertTrue(all(row[0] for row in rejected))
                    with self.assertRaisesRegex(Fault, ownership.PENDING):
                        invalid = deepcopy(proof)
                        invalid[empty.PROOF]["mount"] = "f" * 32
                        pin = engine._ownership_for(fixture.spec)
                        empty.parse(engine.ledger, fixture.instance, fixture.spec, pin, fixture.period, 1, target, attempt, invalid)

    async def test_wrong_configuration_or_model_never_sends_target_and_leaves_a_hold(self):
        own = answer([{"guid": "own-column"}])
        for mode, config in (
            ("formal_wrong_config", answer([{"guid": "neighbor-column"}])),
            ("formal_duplicate_config_rows", answer([{"guid": "own-column"}, {"guid": "neighbor-column"}])),
            ("formal_wrong_model", own),
            ("formal_wire_model_changed", own),
            ("formal_replaced_on_config", own),
        ):
            with self.subTest(mode=mode), closing(fixture_case(self, ownership.CONFIGURED_ZERO, registered=REGISTERED)) as fixture:
                async with self.browser(fixture, mode, config, answer(ZERO)) as (page, received):
                    engine, gate = self.engine(fixture, page, mode)
                    await self.collect(fixture, engine, gate)
                    self.assertEqual([path for path, _, _ in received], [CONFIG])
                    self.assertIsNone(engine.state.blocked())
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", ownership.PENDING))
                    self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
                    hold = engine.dataset_holds()[fixture.dataset]
                    self.assertEqual((hold["status"], hold["reason"]), ("paused", "unsent:" + ownership.PENDING))
                    self.assertNotIn("until", hold)

    async def test_wrong_shape_or_missing_empty_ui_retains_original_without_settlement(self):
        own = answer([{"guid": "own-column"}])
        for mode, kind, config, data in (
            ("formal_wrong_page", ownership.CONFIGURED_ZERO, own, {**ZERO, "pageNum": 2}),
            ("formal_no_ui", ownership.CONFIGURED_ZERO, own, ZERO),
            ("formal_no_ui", ownership.NO_COLUMN, answer([]), None),
            ("formal_wrong_column", ownership.CONFIGURED_ZERO, own,
             {**ZERO, "total": 1, "list": [{"guid": "fixture-row", "informationId": "neighbor-column"}]}),
        ):
            with self.subTest(mode=mode, kind=kind), closing(fixture_case(self, kind, registered=REGISTERED)) as fixture:
                target = answer(data)
                async with self.browser(fixture, mode, config, target) as (page, received):
                    engine, gate = self.engine(fixture, page, mode)
                    await self.collect(fixture, engine, gate)
                    self.assertEqual([path for path, _, _ in received], [CONFIG, TARGET])
                    self.assertIsNone(engine.state.blocked())
                    self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                    self.assertEqual(engine.dataset_holds()[fixture.dataset]["reason"], ownership.PENDING)
                    record, = engine.quarantine.records(fixture.dataset)
                    self.assertEqual((engine.quarantine.root / record["path"]).read_bytes(), target)
                    self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))

    async def test_new_column_pauses_before_target_and_can_be_reviewed_and_collected(self):
        fixture = fixture_case(self, ownership.NO_COLUMN, registered=REGISTERED)
        column = answer([{"guid": "own-column"}])
        target = answer({**ZERO, "total": 1, "list": [{"informationId": "own-column", "guid": "fixture-row"}]})
        old_day = "2026-11-23"
        async with self.browser(fixture, "formal_new_column", column, target) as (page, received):
            engine, gate = self.engine(fixture, page, "new-column")
            engine.ledger.seed(fixture.dataset, [old_day])
            engine.ledger.settle_task(fixture.dataset, old_day, "empty", reason="verified_empty_listing")
            await self.collect(fixture, engine, gate)
            self.assertEqual([path for path, _, _ in received], [CONFIG])
            hold = engine.dataset_holds()[fixture.dataset]
            self.assertEqual(hold["preparation_code"], "new_directory_column_requires_review")
            self.assertNotIn("until", hold)
            self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
            self.assertEqual((fixture.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / ownership.sha(column)).read_bytes(), column)
            engine.release()
        # The province can review the new, unique column and switch this same
        # unsent identity to the normal per-row contract with the homepage opt-in.
        fixture.spec.source["decoder_contract"]["directory_ownership"].update(empty_listing=ownership.CONFIGURED_ZERO,
            configuration_column={"array_path": "data", "field": "guid"},
            response={"row_field": "informationId", "column_sha256": digest("own-column")})
        fixture.spec.save()
        code, _, error = fixture.invoke("release-hold", fixture.dataset, "--reason", "unsent:" + ownership.PENDING,
                                       "--approval", "合成夹具：已核对登记栏目")
        self.assertEqual((code, error), (0, ""))
        async with self.browser(fixture, "formal_new_column", column, target) as (page, received):
            engine, gate = self.engine(fixture, page, "reviewed-column")
            await self.collect(fixture, engine, gate)
            self.assertEqual([path for path, _, _ in received], [CONFIG, TARGET])
            self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "saved")
            self.assertEqual(engine.ledger.task(fixture.dataset, old_day)["reason"], "verified_empty_listing")
            row, = engine.archive.records(fixture.dataset)
            self.assertEqual(row["records"], 1)

    async def test_target_rate_limit_remains_a_province_block(self):
        fixture = fixture_case(self, ownership.NO_COLUMN, registered=REGISTERED)
        async with self.browser(fixture, "formal_rate_limit", answer([]), answer(None), status=429) as (page, received):
            engine, gate = self.engine(fixture, page, "formal-rate-limit")
            await self.collect(fixture, engine, gate)
            self.assertEqual([path for path, _, _ in received], [CONFIG, TARGET])
            self.assertEqual(engine.state.blocked()["reason"], "observation_http_429")
            self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
