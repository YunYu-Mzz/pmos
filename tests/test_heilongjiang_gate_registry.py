"""Exercise the shared gates with the interface used by the Heilongjiang branch."""
import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import replace
import fcntl
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
import uuid

from pmos import adapt, production, production_recheck as rechecks, sampling, sampling_decoders
from pmos.browser.observation import observation_owner
from pmos.browser.sampling import ComponentSampler, SampleGate, _COMPONENT_JS, guard_browser
from pmos.browser.transport import _CHECK_JS
from pmos.contracts import ParsedArtifact
from pmos.faults import Fault
from pmos.health import health
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog
from pmos.production_handoff import OBSERVATION_SOURCE, SOURCE
from pmos.province import Province
from pmos.province_registry import NAVIGATION_KEY, PROVINCE_GATES, REQUEST_OUTSIDE_SCOPE
from pmos.spec import DatasetSpec, SpecError
from pmos.state import StateStore
from observation_helpers import CDPSession, Clock, Page, Request, Response, Route
from sampling_helpers import fake_guard, plan
from test_production import ACCOUNT, TRIAL, approve, sample_instance

PROVINCE = "heilongjiang"
ENTRY = PROVINCE_GATES[PROVINCE]
NAV_MODULE = ENTRY.navigation_class.split(":")[0]
FORCE_REASON = "  不需要抽样了，直接跑。  "
SELF_DISCIPLINE_PATH = "/px-service-omemberregister-sncyh/powerUser/showSelfDisciplineDialog"
RECOMMEND_PATH = "/px-settlement-infpubquery/intelligentRecommend/getRecommendDatas"
MENU_TREE_PATH = "/menu-tree"


def decode_candidate(raw, alias, contract, *, http_status, selected_period, selected_choice, page, page_size):
    if alias != "fixture" or http_status != 200 or selected_period not in (TRIAL, TRIAL[:7]):
        raise Fault("fixture_wrong_decoder_context", "site_data")
    data = json.loads(raw)["data"]
    if page is not None:
        if (data["pageNum"], data["pageSize"]) != (page, page_size):
            raise Fault("fixture_wrong_decoder_page", "site_data")
        rows = data["list"]
        return ParsedArtifact(rows, not rows, {"reported_total": data["total"]})
    return ParsedArtifact(data, not data)


def route_matches(url, expected, origin):
    actual = urlsplit(url)
    return f"{actual.scheme}://{actual.netloc}" == origin and actual.fragment == urlsplit(expected).fragment


class HeilongjiangNavigation:
    def __init__(self, page, province, gate):
        self.page, self.gate = page, gate

    async def ensure_frame(self, request):
        plan = request["_heilongjiang_navigation"]
        if plan is not request[NAVIGATION_KEY]:
            raise AssertionError("navigator did not receive the registered plan")
        self.page.navigation.append(plan["dataset"])
        if entry_routes := self.page.navigation_routes["entry"]:
            async with self.gate.navigation("entry", request):
                await asyncio.gather(*(self.page.context.handler(route) for route in entry_routes))
        async with self.gate.navigation("leaf", request):
            await asyncio.gather(*(self.page.context.handler(route) for route in self.page.navigation_routes["leaf"]))
            # An automatic default is not an explicitly bound query.
            await self.page.answer(request["args"], role="default")
        if plan["paginated"]:
            request["match_request_body"] = {**request.get("match_request_body", {}),
                                             "pageInfo.pageNum": request["args"][1], "pageInfo.pageSize": request["args"][2]}
        return self.page


class ComponentPage(Page):
    def __init__(self, *, mode="rows", field="mdate", total=3):
        super().__init__()
        self.page = self.main_frame = self
        self.navigation, self.routes, self.sent = [], [], []
        self.navigation_routes = {"entry": [], "leaf": []}
        self.mode, self.field, self.total = mode, field, total
        self.wrong_date = False

    def is_closed(self):
        return False

    def navigation_route(self, path, *, stage="entry", status=200, payload=None):
        response = Response(status=status, payload=payload)
        response.headers = {"content-type": "application/json"}
        request = Request(self.url.split("/#", 1)[0] + path, response=response)
        request.frame = self
        route = Route(request)
        self.navigation_routes[stage].append(route)
        return route

    async def evaluate(self, script, argument=None):
        if script == _CHECK_JS:
            return True
        if script == _COMPONENT_JS:
            return await self.answer(argument["args"])
        return await super().evaluate(script, argument)

    async def answer(self, args, role="query"):
        period, page, size = args
        if role == "default" or self.wrong_date:
            period = "2026-02" if len(period) == 7 else "2026-01-20"
        rows = [] if self.mode == "empty" else [{"row": page}]
        data = None if self.mode == "null" else rows if size is None else {
            "list": rows, "total": 0 if self.mode == "empty" else self.total, "pageNum": page, "pageSize": size}
        response = Response(payload={"status": 0, "message": "", "data": data})
        response.headers = {"content-type": "application/json"}
        request = Request(self.url.split("/#", 1)[0] + "/sample-data", body={self.field: period,
                          "pageInfo": {"pageNum": page, "pageSize": size}}, response=response)
        request.post_data_json = json.loads(request.post_data)
        request.frame = self
        route = Route(request, before=lambda: self.sent.append((role, period, page)))
        self.routes.append((role, route))
        await self.context.handler(route)


class Registry(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.directory = self.root / "provinces" / PROVINCE
        (self.directory / "datasets").mkdir(parents=True)
        self.target = self.root / "production" / PROVINCE
        env = patch.dict(os.environ, PMOS_DATA=str(self.target.parent))
        env.start()
        self.addCleanup(env.stop)
        self.configure()
        self.modules = {ENTRY.decoder_module: SimpleNamespace(decode_candidate=decode_candidate),
                        NAV_MODULE: SimpleNamespace(HeilongjiangNavigation=HeilongjiangNavigation, same_route=route_matches,
                            navigation_plan=lambda spec: {"dataset": spec.id, "paginated": "pagination" in spec.request})}
        fixture_imports = patch.dict(sys.modules, self.modules)
        fixture_imports.start()
        self.addCleanup(fixture_imports.stop)

    def configure(self, *, mode="sampling", kind="day", page_size=1, matcher=True):
        (self.directory / "province.json").write_text(json.dumps({"id": PROVINCE, "name": "合成注册省",
            "origin": "https://example.invalid", "release": {"mode": mode},
            "policy": {"response_interval_seconds": 0.2, "request_timeout_seconds": 10},
            "decoder_module": "should_never_import", "navigation_class": "should_never_import"}))
        field = "date" if kind == "month" else "mdate"
        placeholder = "{month}" if kind == "month" else "{date}"
        request = {"transport": "component", "method": "POST", "path": "/sample-data", "frame": "/#/home",
                   "component": "Fixture", "call": "query", "args": [placeholder, 1, page_size]}
        if matcher:
            request["match_request_body"] = {field: placeholder}
        if page_size is not None:
            request["pagination"] = {"page": "args.1", "page_size": page_size, "records": "data.list", "total": "data.total"}
        DatasetSpec("fixture", "合成指标", "candidate", {"kind": kind, "start": "2026-01" if kind == "month" else "2026-01-01"},
                    request, {"kind": "json"}, source={"decoder_contract": {"profile": "fixture"}}).save(
                        self.directory / "datasets/fixture.json")
        self.province = Province.load(PROVINCE, self.directory.parent)

    def production_profile(self):
        path = self.directory / "province.json"
        doc = json.loads(path.read_bytes())
        doc["release"]["mode"] = "production"
        path.write_text(json.dumps(doc))
        spec = self.province.datasets()["fixture"]
        with self.assertRaises(SpecError):
            adapt.enable(spec)
        adapt.enable(spec, force_reason=FORCE_REASON)
        self.assertEqual(self.province.datasets()["fixture"].history[-1]["force_reason"], FORCE_REASON)

    def observe(self):
        source = sample_instance(self.province, self.root)
        with observation_owner(source):
            evidence = source / "evidence"
            evidence.mkdir()
            (evidence / "menu_tree.json").write_text(json.dumps({"schema": "pmos-menu-tree/1", "province": PROVINCE}))
            (evidence / "observe.jsonl").write_text(
                '{"event":"business_request","sequence":1}\n'
                '{"event":"business_response","sequence":1,"outcome":"finished"}\n')
        return source

    async def sample(self, browser_page, *, pages=(1,), period=TRIAL, budget=None):
        path = self.root / "tasks.json"
        path.write_text(json.dumps({"version": 1, "tasks": [{"dataset": "fixture", "period": period,
                        "dimensions": {}, "page": page} for page in pages]}))
        driver = SimpleNamespace(stop=AsyncMock())
        source = sample_instance(self.province, self.root)
        budget = len(pages) if budget is None else budget
        with patch.dict(os.environ, PMOS_DATA=str(source.parent)):
            result = await sampling.run_session(self.province, plan(self.province, path), budget, "批准抽样", ACCOUNT,
                attach=AsyncMock(return_value=(driver, browser_page)), record_intent=lambda: None,
                browser_guard=fake_guard, install_signals=False)
        driver.stop.assert_awaited_once()
        return result

    async def accept(self, page, browser_guard=fake_guard):
        with closing(Ledger(self.target / "ledger.sqlite3", read_only=True)) as ledger:
            handoff = ledger.handoff()
        driver = SimpleNamespace(stop=AsyncMock())
        rules = replace(ENTRY, production_empty_response_retry_datasets=frozenset({"fixture"}))
        with patch("pmos.province_registry.PROVINCE_GATES", {**PROVINCE_GATES, PROVINCE: rules}):
            report = await asyncio.wait_for(production.accept(self.province, handoff,
                attach=AsyncMock(return_value=(driver, page)), stopped=asyncio.Event(), browser_guard=browser_guard), 6)
        driver.stop.assert_awaited_once()
        return report

    @asynccontextmanager
    async def engine(self, page):
        engine = production.ProductionEngine(self.province, ACCOUNT, sampling_decoders.load_decoder(PROVINCE))
        try:
            engine.acquire()
            log = ProductionLog(engine.ledger, uuid.uuid4().hex)
            gate = production.ProductionGate(page, engine, log, asyncio.Event(), dataset_paths={"/sample-data"},
                                             background_paths=(), telemetry_paths=())
            native = ComponentSampler(page, self.province, gate)
            native.select_frame = ENTRY.select_frame(page, self.province, gate)
            engine.transport = production.ProductionTransport(native, gate)
            async with gate:
                yield engine
        finally:
            engine.release()

    def test_missing_modules_have_fixed_errors_without_importing_profile_names(self):
        with patch.dict(sys.modules, {ENTRY.decoder_module: None, NAV_MODULE: None}):
            with self.assertRaisesRegex(ValueError, "^sampling_decoder_unavailable:heilongjiang$"):
                sampling_decoders.load_decoder(PROVINCE)
            with self.assertRaisesRegex(ValueError, "^province_navigation_unavailable:heilongjiang$"):
                ENTRY.navigation()
        jilin = PROVINCE_GATES["jilin"]
        self.assertIs(jilin.navigation()[0], import_module("pmos.browser.jilin_navigation"))
        self.assertFalse(jilin.sampling_navigation)
        self.assertEqual((jilin.preparation_stages({}), jilin.preparation_stages({NAVIGATION_KEY: {"dataset": "x"}})), (3, 6))

    def test_observation_only_first_handoff_preserves_source_and_snapshot_sha(self):
        source = self.observe()
        self.production_profile()
        report = approve(self.province, self.root, 3)
        self.assertEqual((report["source_id"], report["sampling_sessions"], report["tombstones"]), (OBSERVATION_SOURCE, 0, 0))
        snapshot = self.target / "evidence/observation-ledger.sqlite3"
        digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        self.assertEqual(report["observation_ledger_sha256"], digest)
        with closing(Ledger(self.target / "ledger.sqlite3", read_only=True)) as target:
            self.assertEqual(target.handoff()["snapshots"], [{"source_id": OBSERVATION_SOURCE, "snapshot_sha256": digest}])
            self.assertEqual(target.db.execute("SELECT COUNT(*) FROM legacy_records").fetchone()[0], 0)
        with closing(sqlite3.connect(snapshot)) as db:
            journal_sha = hashlib.sha256((source / "evidence/observe.jsonl").read_bytes()).hexdigest()
            self.assertEqual(db.execute("SELECT * FROM observation_source").fetchone(), (PROVINCE, ACCOUNT, journal_sha, 1, 0, 0))
        self.assertFalse((source / "ledger.sqlite3").exists())
        self.assertTrue((source / "state/.worker.lock").is_file())

    def test_observation_only_rejects_either_lock_unsettled_or_block(self):
        source = self.observe()
        self.production_profile()
        with observation_owner(source), self.assertRaisesRegex(ValueError, "sampling_owner_still_active"):
            approve(self.province, self.root, 3)
        (source / "state").mkdir()
        with (source / "state/.worker.lock").open("wb") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "sampling_owner_still_active"):
                approve(self.province, self.root, 3)
        marker = source / "state/block.json"
        marker.write_text('{"reason":"observation_unknown_request"}')
        with self.assertRaisesRegex(ValueError, "observation_block_requires_human_review"):
            approve(self.province, self.root, 3)
        marker.unlink()
        with (source / "evidence/observe.jsonl").open("a") as journal:
            journal.write('{"event":"business_request","sequence":2}\n')
        with self.assertRaisesRegex(ValueError, "sampling_handoff_unsettled"):
            approve(self.province, self.root, 3)
        self.assertFalse(self.target.exists())

    def test_health_finds_registered_instances_and_refuses_cross_province_targets(self):
        for pid, other in ((PROVINCE, "jilin"), ("jilin", PROVINCE)):
            local, foreign = self.root / "instances" / pid, self.root / "instances" / other
            local.mkdir(parents=True, exist_ok=True)
            foreign.mkdir(parents=True, exist_ok=True)
            self.assertTrue(health(local, pid, production=True)["instance_exists"])
            self.assertFalse(health(foreign, pid, production=True)["instance_exists"])
            link = self.root / pid
            link.symlink_to(foreign, target_is_directory=True)
            self.assertFalse(health(link, pid, production=True)["instance_exists"])
        self.assertFalse(health(self.root, "tianjin", production=True)["instance_exists"])

    async def test_sample_handoff_and_registered_accept_collect_every_remaining_page(self):
        sample_page = ComponentPage()
        result = await self.sample(sample_page, pages=(1, 2))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["completed"][-1]["page_set"]["pagination"]["expected_pages"], 3)
        self.assertEqual(sample_page.sent, [("query", TRIAL, 1), ("query", TRIAL, 2)])
        self.production_profile()
        self.assertEqual(approve(self.province, self.root, 2)["tombstones"], 2)
        live = ComponentPage()
        accepted = await self.accept(live)
        self.assertEqual(accepted["attempts"], 1)
        self.assertEqual(live.sent, [("query", TRIAL, 3)])
        self.assertEqual(live.navigation, ["fixture"])
        with closing(Ledger(self.target / "ledger.sqlite3", read_only=True)) as ledger:
            self.assertEqual(ledger.task("fixture", TRIAL)["reason"], "pages=3,records=3")
            self.assertEqual(ledger.handoff()["snapshots"][0]["source_id"], SOURCE)

    def assert_navigation_evidence(self, instance, page, log_name, *, stage="entry", path=SELF_DISCIPLINE_PATH,
                                   code="303", event_name="navigation_business_status_allowed"):
        first, menus = page.navigation_routes[stage]
        self.assertEqual([first.continue_calls, menus.continue_calls], [1, 1])
        self.assertEqual(page.sent, [("query", TRIAL, 1)])
        payload = first.request.answer.payload
        digest = hashlib.sha256(payload).hexdigest()
        evidence = instance / "evidence"
        body = evidence / digest
        self.assertEqual(body.read_bytes(), payload)
        self.assertEqual(stat.S_IMODE(body.stat().st_mode), 0o600)
        events = [json.loads(line) for line in (evidence / log_name).read_text().splitlines()]
        allowed, = [event for event in events if event["event"] == event_name]
        keys = ("navigation_stage", "sequence", "path", "http_status", "business_status", "sha256")
        self.assertEqual(tuple(allowed[key] for key in keys), (stage, 1, path, 200, code, digest))
        terminals = [event for event in events if event["event"] == "business_response"]
        self.assertEqual([(event["sequence"], event["outcome"]) for event in terminals],
                         [(1, "finished"), (2, "finished"), (4, "finished")])

    async def test_entry_303_preserves_evidence_and_charges_sampling(self):
        page = ComponentPage()
        page.navigation_route(SELF_DISCIPLINE_PATH, payload={"status": 303, "data": {"dialog": False}})
        page.navigation_route(MENU_TREE_PATH)
        report = await self.sample(page, budget=3)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["requests"]["max_inflight"], 1)
        source = sample_instance(self.province, self.root)
        self.assert_navigation_evidence(source, page, "sample_requests.jsonl")
        with closing(sqlite3.connect(source / "ledger.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT charged FROM sampling_sessions").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT charged,outcome FROM sampling_requests ORDER BY sequence").fetchall(),
                             [(1, "finished"), (1, "finished"), (0, "not_sent"), (1, "finished")])

    async def test_entry_303_preserves_evidence_and_paces_production(self):
        self.configure(page_size=None)
        self.observe()
        self.production_profile()
        approve(self.province, self.root, 3)
        page = ComponentPage()
        page.navigation_route(SELF_DISCIPLINE_PATH, payload={"code": "303", "data": None})
        page.navigation_route(MENU_TREE_PATH)
        report = await self.accept(page)
        self.assertEqual(report["attempts"], 3)
        self.assertIsNone(report["block"])
        self.assert_navigation_evidence(self.target, page, "production_requests.jsonl")
        with closing(sqlite3.connect(self.target / "ledger.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT used FROM production_budget").fetchone(), (3,))
            first, menus, query = db.execute("SELECT path,outcome,started_at,ended_at FROM production_requests "
                                             "WHERE charged=1 ORDER BY sequence").fetchall()
            self.assertEqual([row[:2] for row in (first, menus, query)],
                             [(path, "finished") for path in (SELF_DISCIPLINE_PATH, MENU_TREE_PATH, "/sample-data")])
            self.assertGreaterEqual(menus[2] - first[3], self.province.policy.response_interval_seconds)

    async def test_leaf_recommendation_5000_records_body_and_production_continues(self):
        self.configure(page_size=None)
        self.observe()
        self.production_profile()
        approve(self.province, self.root, 3)
        page = ComponentPage()
        page.navigation_route(RECOMMEND_PATH, stage="leaf", payload={"status": 5000, "data": None})
        page.navigation_route(MENU_TREE_PATH, stage="leaf")
        report = await self.accept(page)
        self.assertEqual(report["attempts"], 3)
        self.assertIsNone(report["block"])
        self.assert_navigation_evidence(self.target, page, "production_requests.jsonl", stage="leaf",
                                        path=RECOMMEND_PATH, code="5000", event_name="navigation_business_status_tolerated")

    async def test_navigation_tolerance_limit_spans_stages_and_resets_per_attempt(self):
        page = ComponentPage()
        clock = Clock()
        gate = SampleGate(page, self.province.origin, self.root / "limit", max_business_requests=30,
                          dataset_paths={"/sample-data"}, clock=clock, sleep=clock.sleep)
        gate.configure_navigation(SimpleNamespace(province=self.province), asyncio.Event())
        wanted = {NAVIGATION_KEY: {"dataset": "fixture"}}
        gate.begin_operation({"_pmos_attempt": 1})
        async with gate.navigation("entry", wanted):
            await gate.handle(page.navigation_route(RECOMMEND_PATH, payload={"status": 5000}))
        self.assertFalse(gate.closed)

        gate.begin_operation({"_pmos_attempt": 2})
        async with gate.navigation("entry", wanted):
            await gate.handle(page.navigation_route(SELF_DISCIPLINE_PATH, payload={"status": 303}))
        async with gate.navigation("leaf", wanted):
            for _ in range(19):
                await gate.handle(page.navigation_route(RECOMMEND_PATH, payload={"status": 5000}))
            menus = page.navigation_route(MENU_TREE_PATH)
            await gate.handle(menus)
            self.assertFalse(gate.closed)
            over_limit = page.navigation_route(RECOMMEND_PATH, payload={"status": 5000, "data": "over limit"})
            await gate.handle(over_limit)
            following = page.navigation_route(MENU_TREE_PATH)
            await gate.handle(following)
        self.assertEqual((menus.continue_calls, over_limit.continue_calls, following.abort_calls), (1, 1, 1))
        self.assertEqual(gate.reason, "navigation_tolerated_status_limit")
        self.assertFalse(gate.blocked)
        events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
        self.assertEqual(sum(event["event"] == "navigation_business_status_tolerated" for event in events), 20)
        self.assertEqual(sum(event["event"] == "navigation_business_status_allowed" for event in events), 1)
        last = [event for event in events if event["event"] == "business_response"][-1]
        self.assertEqual((last["outcome"], last["reason"]), ("stopped", "navigation_tolerated_status_limit"))
        digest = hashlib.sha256(over_limit.request.answer.payload).hexdigest()
        self.assertFalse((gate.instance / "evidence" / digest).exists())

    async def test_navigation_tolerance_preserves_data_and_protection_stops(self):
        unexpected = "observation_unexpected_business_status"
        cases = [
            (PROVINCE, "leaf", "/sample-data", 200, 5000, "", unexpected),
            (PROVINCE, None, "/sample-data", 200, 5000, "", unexpected),
            (PROVINCE, None, RECOMMEND_PATH, 200, 5000, "", unexpected),
            (PROVINCE, "leaf", RECOMMEND_PATH, 201, 5000, "", unexpected),
            (PROVINCE, "leaf", RECOMMEND_PATH, 200, 401, "", "observation_business_unauthenticated"),
            (PROVINCE, "leaf", RECOMMEND_PATH, 200, 5000, "未登录", "observation_business_denied"),
            (PROVINCE, "leaf", RECOMMEND_PATH, 200, 5000, "无权限", "observation_business_denied"),
            (PROVINCE, "leaf", RECOMMEND_PATH, 200, 5000, "访问频繁", "observation_rate_limited"),
            (PROVINCE, "entry", SELF_DISCIPLINE_PATH, 200, 303, "请重新登录", "observation_business_unauthenticated"),
            ("jilin", "leaf", RECOMMEND_PATH, 200, 5000, "", unexpected),
        ]
        cases.extend((PROVINCE, "leaf", RECOMMEND_PATH, status, 5000, "", f"observation_http_{status}")
                     for status in (401, 403, 412, 429))
        for i, (province, stage, path, status, code, message, reason) in enumerate(cases):
            with self.subTest(province=province, stage=stage, path=path, status=status, code=code, message=message):
                page = ComponentPage()
                route = page.navigation_route(path, status=status, payload={"status": code, "message": message})
                menus = page.navigation_route(MENU_TREE_PATH)
                instance = self.root / f"case-{i}"
                gate = SampleGate(page, self.province.origin, instance, max_business_requests=3,
                                  dataset_paths={"/sample-data"})
                gate.configure_navigation(SimpleNamespace(province=SimpleNamespace(id=province)), asyncio.Event())
                if stage is None:
                    target = path == "/sample-data"
                    if target:
                        gate.expect(page, {"path": path, "method": "POST"})
                    await gate.handle(route)
                    self.assertEqual(gate.target_sent, target)
                    await gate.handle(menus)
                else:
                    if path == "/sample-data":
                        # Exercise the response path when a province admits a default data request.
                        gate.navigation_registration = replace(gate.navigation_registration, navigation_default=True)
                    wanted = {"path": "/sample-data", "frame": page.url, NAVIGATION_KEY: {"dataset": "fixture"}}
                    async with gate.navigation(stage, wanted):
                        await gate.handle(route)
                        await gate.handle(menus)
                self.assertEqual(gate.reason, reason)
                self.assertEqual((route.continue_calls, menus.abort_calls), (1, 1))
                self.assertEqual([p.name for p in (instance / "evidence").iterdir()], ["observe.jsonl"])
                self.assertNotIn("navigation_business_status_", gate.log.path.read_text())

    async def test_wrong_date_is_aborted_not_sent_and_uncharged_then_matching_date_sends(self):
        self.configure(kind="month", page_size=None)
        self.observe()
        self.production_profile()
        approve(self.province, self.root, 3)
        spec = self.province.datasets()["fixture"]
        self.assertTrue(rechecks.has_period_matcher(spec))
        page = ComponentPage(mode="null", field="date")
        page.wrong_date = True
        async with self.engine(page) as engine:
            with self.assertRaisesRegex(Fault, "sampling_request_outside_scope") as wrong:
                await engine.collect(spec, TRIAL[:7])
            self.assertTrue(wrong.exception.unsent)
            self.assertEqual(page.sent, [])
            self.assertEqual([route.abort_calls for _, route in page.routes], [1, 1])
            self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
            self.assertEqual([tuple(row) for row in engine.ledger.db.execute(
                "SELECT outcome,charged FROM production_requests ORDER BY sequence")], [("not_sent", 0), ("not_sent", 0)])
            self.assertEqual(engine.ledger.db.execute("SELECT outcome FROM attempts").fetchone()[0], "not_sent")
        page = ComponentPage(mode="null", field="date")
        async with self.engine(page) as engine:
            result = await engine.collect(spec, TRIAL[:7])
            self.assertEqual((result.outcome.result, engine.ledger.attempts_since_handoff()), ("empty", 1))
            self.assertEqual(engine.ledger.task("fixture", TRIAL[:7])["status"], "empty")
        self.assertEqual(page.sent, [("query", TRIAL[:7], 1)])

    async def test_scope_rejection_cleanup_does_not_end_production_run(self):
        self.configure(kind="month", page_size=None)
        self.observe()
        self.production_profile()
        spec = self.province.datasets()["fixture"]
        replace(spec, id="next").save(self.directory / "datasets/next.json")
        approve(self.province, self.root, 3, datasets="fixture,next")
        state = StateStore(self.target / "state")
        state.write("priority_datasets", [{"dataset": spec.id}])
        page = ComponentPage(mode="null", field="date")
        page.navigation_route(SELF_DISCIPLINE_PATH)
        page.navigation_route(MENU_TREE_PATH)
        session = CDPSession(page, "Fetch.continueRequest")
        original_answer = page.answer

        async def answer(args, role="query"):
            page.wrong_date = page.navigation[-1] == spec.id
            await original_answer(args, role)
            if role == "query" and page.wrong_date:
                self.assertTrue(page.routes[-1][1].aborted.is_set())
                session.emit("Fetch.requestPaused", {"requestId": "scope-rejected"})
                page.navigation_routes["entry"].clear()

        page.answer = answer
        report = await self.accept(page, browser_guard=guard_browser)
        self.assertIsNone(report["block"])
        self.assertEqual((report["attempts"], page.navigation, page.sent),
                         (3, [spec.id, "next"], [("query", TRIAL[:7], 1)]))
        self.assertEqual(state.read("unsent_streaks"), {spec.id: 1})
        hold = state.read("dataset_holds")[spec.id]
        self.assertEqual((hold["status"], hold["reason"], hold["streak"]), ("paused", "unsent:" + REQUEST_OUTSIDE_SCOPE, 1))
        with closing(Ledger(self.target / "ledger.sqlite3", read_only=True)) as ledger:
            first, second = ledger.db.execute("SELECT * FROM attempts WHERE kind='collect' ORDER BY id")
            self.assertEqual((first["outcome"], first["reason"], second["outcome"]), ("not_sent", REQUEST_OUTSIDE_SCOPE, "empty"))
            self.assertFalse(ledger.consumed(spec.id, TRIAL[:7]))
            self.assertEqual(ledger.task(spec.id, TRIAL[:7])["status"], "pending")
            rejected, = ledger.db.execute("SELECT * FROM production_requests WHERE reason=?", (REQUEST_OUTSIDE_SCOPE,))
            self.assertEqual((rejected["attempt_id"], rejected["outcome"], rejected["charged"], rejected["http_status"]),
                             (first["id"], "not_sent", 0, None))
        events = [json.loads(line) for line in (self.target / "evidence/production_requests.jsonl").read_text().splitlines()]
        cleanup, = [event for event in events if event["event"] == "sampling_browser_guard_cleanup_error"]
        self.assertEqual((cleanup["cdp_method"], cleanup["request_id"], cleanup["stop_sequence"], cleanup["official_attempt_id"]),
                         ("Fetch.continueRequest", "scope-rejected", rejected["sequence"], first["id"]))

    async def accept_with_target_start_timeout(self, end=None):
        self.configure(page_size=None)
        self.observe()
        self.production_profile()
        first = self.province.datasets()["fixture"]
        replace(first, id="next").save(self.directory / "datasets/next.json")
        approve(self.province, self.root, 1, datasets="fixture,next")
        page = ComponentPage(mode="null")
        answer = page.answer
        late = None

        @asynccontextmanager
        async def timeout_fixture(_, gate):
            gate.navigation_registration = replace(ENTRY, production_target_start_timeout_seconds=0.01)

            async def after_close(args):
                await gate.stopped.wait()
                await answer(args, "late")
                if end == "stop_all":
                    gate.engine.state.set_control(stop_all=True)
                elif end == "user_stop":
                    gate.user_stop.set()
                elif end == "block":
                    gate.stop("observation_http_429")

            async def delayed_answer(args, role="query"):
                nonlocal late
                if role == "query" and page.navigation[-1] == first.id:
                    late = asyncio.create_task(after_close(args))
                else:
                    await answer(args, role)

            page.answer = delayed_answer
            try:
                yield
            finally:
                if late is not None:
                    await late

        report = await self.accept(page, browser_guard=timeout_fixture)
        rejected, = [route for role, route in page.routes if role == "late"]
        self.assertEqual((rejected.continue_calls, rejected.abort_calls), (0, 1))
        return report, page

    async def test_accept_continues_after_target_start_timeout(self):
        report, page = await self.accept_with_target_start_timeout()
        self.assertIsNone(report["block"])
        self.assertEqual((report["attempts"], page.navigation, page.sent),
                         (1, ["fixture", "next"], [("query", TRIAL, 1)]))
        with closing(Ledger(self.target / "ledger.sqlite3", read_only=True)) as ledger:
            attempts = [tuple(row) for row in ledger.db.execute(
                "SELECT dataset,outcome,reason FROM attempts WHERE kind='collect' ORDER BY id")]
            self.assertEqual(attempts, [("fixture", "not_sent", "production_target_not_sent"),
                                        ("next", "empty", None)])
            self.assertFalse(ledger.consumed("fixture", TRIAL))
            self.assertEqual(ledger.task("fixture", TRIAL)["status"], "pending")
            self.assertEqual(ledger.task("next", TRIAL)["status"], "empty")

    async def test_accept_honors_stop_all_during_target_timeout(self):
        report, page = await self.accept_with_target_start_timeout("stop_all")
        self.assertIsNone(report["block"])
        self.assertEqual((page.navigation, page.sent), (["fixture"], []))

    async def test_accept_honors_user_stop_during_target_timeout(self):
        report, page = await self.accept_with_target_start_timeout("user_stop")
        self.assertIsNone(report["block"])
        self.assertEqual((page.navigation, page.sent), (["fixture"], []))

    async def test_accept_honors_block_during_target_timeout(self):
        report, page = await self.accept_with_target_start_timeout("block")
        self.assertEqual(report["block"]["reason"], "observation_http_429")
        self.assertEqual((page.navigation, page.sent), (["fixture"], []))

    async def test_period_bound_null_sample_is_reused_without_second_charge(self):
        result = await self.sample(ComponentPage(mode="null"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["completed"][0]["pagination"]["total_basis"], "period_bound_null")
        self.production_profile()
        self.assertTrue(rechecks.has_period_matcher(self.province.datasets()["fixture"]))
        approve(self.province, self.root, 2)
        live = ComponentPage()
        report = await self.accept(live)
        self.assertEqual((report["attempts"], live.sent), (0, []))
        with closing(Ledger(self.target / "ledger.sqlite3", read_only=True)) as ledger:
            self.assertEqual(ledger.task("fixture", TRIAL)["status"], "empty")
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM production_sample_period_proofs").fetchone()[0], 1)

    async def test_unbound_sample_empty_waits_for_matcher_then_rechecks_once(self):
        self.configure(matcher=False)
        result = await self.sample(ComponentPage(mode="empty"))
        self.assertTrue(result["ok"], result)
        self.production_profile()
        approve(self.province, self.root, 2)
        live = ComponentPage(mode="null")
        async with self.engine(live) as engine:
            spec = self.province.datasets()["fixture"]
            with self.assertRaisesRegex(Fault, rechecks.MATCHER_REQUIRED):
                await engine.collect(spec, TRIAL)
            self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], rechecks.MATCHER_REQUIRED)
            self.assertEqual((engine.ledger.attempts_since_handoff(), live.sent), (0, []))
            spec.request["match_request_body"] = {"mdate": "{date}"}
            spec.save()
            await engine.collect(spec, TRIAL)
            self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], rechecks.EMPTY)
            self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
        self.assertEqual(live.sent, [("query", TRIAL, 1)])

    async def test_production_rejects_totals_that_change_between_pages(self):
        self.observe()
        self.production_profile()
        approve(self.province, self.root, 4)
        browser_page = ComponentPage()
        async with self.engine(browser_page) as engine:
            spec = self.province.datasets()["fixture"]
            await engine.collect(spec, TRIAL)
            await asyncio.sleep(self.province.policy.response_interval_seconds + 0.01)
            browser_page.total = 2
            with self.assertRaisesRegex(Fault, "production_pagination_total_inconsistent"):
                await engine.collect(spec, TRIAL)
            self.assertEqual(engine.ledger.task("fixture", TRIAL)["status"], "pending")
        self.assertEqual([page for _, _, page in browser_page.sent], [1, 2])

    def test_decode_pages_uses_total_and_requires_bound_null(self):
        def page(number, total):
            raw = json.dumps({"status": 0, "message": "", "data": {"list": [{"row": number}],
                             "pageNum": number, "pageSize": 1, "total": total}}).encode()
            return {"raw": raw, "sha256": hashlib.sha256(raw).hexdigest()}

        decoder = sampling_decoders.load_decoder(PROVINCE)
        contract = sampling_decoders.decoder_contract(self.province.datasets()["fixture"], TRIAL, 1)
        self.assertTrue(decoder.decode_pages([page(1, 2), page(2, 2)], contract).pagination["all_pages_verified"])
        with self.assertRaisesRegex(Fault, "production_pagination_total_inconsistent"):
            decoder.decode_pages([page(1, 3), page(2, 2)], contract)
        with self.assertRaisesRegex(Fault, rechecks.MATCHER_REQUIRED):
            decoder.decode(b'{"status":0,"message":"","data":null}', contract)
