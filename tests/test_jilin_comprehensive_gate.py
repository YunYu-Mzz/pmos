"""Offline regression for requests still settling when navigation is refused."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import production
from pmos.browser.jilin_navigation import COMPREHENSIVE, COMPREHENSIVE_HOME
from pmos.faults import Fault
from pmos.production_jilin_attachment import HOME_PREPARE
from pmos.production_accounting import ProductionLog
from observation_helpers import Page, Request, Response, Route
from sampling_helpers import DECODER, profile
from test_production import ACCOUNT, TRIAL, approve, sample, set_production


APPROVED = "/px-settlement-infpubquery/ipHomeMenu/changeInformationTypeIdNew"
GRID_CONFIG = "/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType"
UNPROVEN_RECOMMENDATION = "/px-settlement-infpubquery/intelligentRecommend/getRecommendDatas"
UNPROVEN_MEMBER_CODE = "/px-settlement-infpubquery/pSysparamConfig/getMemberNewInfoCode"
QUEUED = "/px-settlement-infpubquery/ipHomeMenu/queryParent"
TARGET = "/px-settlement-infpubquery/ipDisclosureApply/getData"
UNPROVEN = "/synthetic/unproven"
REFUSAL = "jilin_comprehensive_navigation_unproven"


class JilinComprehensiveGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_attachment_home_passes_only_one_exact_request_for_each_reviewed_path(self):
        origin = "https://fixture.test"
        page = SimpleNamespace()
        frame = SimpleNamespace(page=page, url=origin + COMPREHENSIVE_HOME, is_detached=lambda: False)
        page.main_frame = frame
        gate = SimpleNamespace(page=page, origin=origin, closed=False, passive=False, refusal=None,
                               stage="attachment_home", navigation_request={HOME_PREPARE: True},
                               attachment_home_paths=set(), _abort=AsyncMock())
        latest = "/px-settlement-infpubquery/ipDisclosureApply/getLatest"
        paths = (APPROVED, APPROVED, latest + "?extra=fixture", TARGET, latest)
        routes = [SimpleNamespace(request=SimpleNamespace(url=origin + path, frame=frame, resource_type="xhr",
                                                          method="POST")) for path in paths]
        with patch.object(production.ObserveGate, "_business", new_callable=AsyncMock) as admitted:
            for sequence, route in enumerate(routes, 1):
                await production.ProductionGate._comprehensive_navigation_business(gate, route, {}, sequence)
            self.assertEqual([call.args[1] for call in admitted.await_args_list], [routes[0], routes[4]])
        self.assertEqual([call.args[0] for call in gate._abort.await_args_list], routes[1:4])

    async def run_navigation(self, *, http=200, code=0, reason=None, block=None, incomplete=False,
                             section="合成栏目", stage="section", approved=APPROVED, unproven=UNPROVEN,
                             optional_paths=()):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province, plan = profile(root, pages=(1,))
            self.assertTrue((await sample(province, plan, root))["completed_all"])
            set_production(province)
            spec = province.datasets()["fixture"]
            spec.source["menu_path"] = ["综合查询", section, "合成报表"]
            spec.request.update(path=TARGET, frame=COMPREHENSIVE,
                                prepare=[{"script": "jilin_bind_query", "args": {"dataset": spec.id}}])
            spec.save()
            scripts = province.directory / "scripts"
            scripts.mkdir()
            (scripts / "jilin_bind_query.js").write_text("() => {}")
            with patch.dict(os.environ, PMOS_DATA=str(root / "production")):
                approve(province, root, 10)
                engine = production.ProductionEngine(province, ACCOUNT, DECODER)
            try:
                page = Page()
                page.url = province.origin + COMPREHENSIVE
                page.main_frame = page.page = page
                page.is_detached = lambda: False
                gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, "offline-during-refusal"),
                                                  asyncio.Event(), dataset_paths={TARGET},
                                                  background_paths=(), telemetry_paths=())

                def route(path, response=None):
                    response = response or Response()
                    response.headers = {"content-type": "application/json"}
                    request = Request(province.origin + path, response=response)
                    request.frame = page
                    return Route(request)

                payload = {"data": [], "message": "fixture", "status": code} if approved == APPROVED else {"status": code}
                first = route(approved, Response(status=http, payload=payload,
                                                 error="synthetic incomplete response" if incomplete else None))
                queued, refused, late = route(QUEUED), route(unproven), route(TARGET)
                optional = [route(path) for path in optional_paths]
                release = asyncio.Event()

                async def delayed_headers():
                    await release.wait()
                    return first.request.answer

                first.request.response = delayed_headers
                handlers = []

                async def invoke(request):
                    async with gate.navigation(stage, request):
                        for companion in optional:
                            await gate.handle(companion)
                            self.assertIsNone(gate.refusal)
                            self.assertFalse(gate.closed)
                        handlers.append(asyncio.create_task(gate.handle(first)))
                        await first.continued.wait()
                        handlers.append(asyncio.create_task(gate.handle(queued)))
                        await asyncio.sleep(0)
                        self.assertIn(queued.request, gate._waiting_business)
                        await gate.handle(refused)
                        self.assertEqual(gate.refusal, REFUSAL)
                        self.assertFalse(gate.closed)
                        self.assertFalse(handlers[0].done())
                        release.set()
                    if reason is None:
                        # A default query appears as the navigation unwinds,
                        # after the stage cleared but before the attempt ends.
                        await gate.handle(late)
                        raise Fault(REFUSAL, "local", unsent=True)

                engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), gate)
                async with gate:
                    try:
                        with self.assertRaises(Fault) as error:
                            async with asyncio.timeout(3):
                                await engine.request("collect", spec.request, spec.response, dataset=spec.id, period=TRIAL)
                    finally:
                        release.set()
                        await asyncio.gather(*handlers)
                    self.assertEqual(error.exception.code, reason or REFUSAL, repr(error.exception.__context__))
                    self.assertEqual(gate.closed, reason is not None)
                    state = engine.state.blocked()
                    self.assertEqual(state and state["category"], block)
                    self.assertEqual(production.pending_requests(engine.ledger), 0)
                    self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
                    self.assertEqual(first.continue_calls, 1)
                    for aborted in [*optional, queued, refused, *([late] if reason is None else [])]:
                        self.assertEqual((aborted.continue_calls, aborted.abort_calls), (0, 1))
                    rows = {row[0]: tuple(row[1:]) for row in engine.ledger.db.execute(
                        "SELECT path,charged,outcome,http_status,reason FROM production_requests")}
                    terminal = "unknown" if incomplete else "stopped" if reason else "finished"
                    self.assertEqual(rows[approved], (1, terminal, http, reason))
                    self.assertEqual(rows[QUEUED][:3], (0, "not_sent", None))
                    self.assertEqual(rows[unproven], (0, "not_sent", None, REFUSAL))
                    for path in optional_paths:
                        self.assertEqual(rows[path], (0, "not_sent", None, production.JILIN_OPTIONAL_COMPANION_NOT_SENT))
                    if reason is None:
                        self.assertEqual(rows[TARGET], (0, "not_sent", None, REFUSAL))
                        attempt = engine.ledger.last_attempt("collect")
                        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", REFUSAL))
            finally:
                engine.release()

    async def test_queued_approval_and_late_default_are_unsent_after_the_local_refusal(self):
        await self.run_navigation()

    async def test_grid_section_allows_config_and_cancels_member_code_without_refusal(self):
        await self.run_navigation(section="电网概况", approved=GRID_CONFIG, optional_paths=(UNPROVEN_MEMBER_CODE,),
                                  unproven=UNPROVEN_MEMBER_CODE + "Extra")

    async def test_publish_type_config_is_not_allowed_during_home_entry(self):
        for section in ("电网概况", "市场运营"):
            with self.subTest(section=section):
                await self.run_navigation(section=section, stage="entry", unproven=GRID_CONFIG)

    async def test_policy_section_allows_its_switch_and_observed_config(self):
        await self.run_navigation(section="政策规则", approved=GRID_CONFIG, optional_paths=(UNPROVEN_RECOMMENDATION,),
                                  unproven=UNPROVEN_RECOMMENDATION + "Extra")

    async def test_market_section_allows_config_and_aborts_optional_companions_without_refusal(self):
        await self.run_navigation(section="市场运营", approved=GRID_CONFIG,
                                  unproven=UNPROVEN_RECOMMENDATION + "Extra", optional_paths=(
                                      UNPROVEN_RECOMMENDATION, UNPROVEN_MEMBER_CODE,
                                      "/px-settlement-infpubquery/intelligentRecommend/getTzggFwznDatas",
                                  ))

    async def test_member_section_aborts_optional_companions_without_refusal(self):
        await self.run_navigation(section="成员信息", unproven=UNPROVEN_RECOMMENDATION + "Extra", optional_paths=(
            UNPROVEN_RECOMMENDATION, UNPROVEN_MEMBER_CODE,
            "/px-settlement-infpubquery/intelligentRecommend/getTzggFwznDatas",
        ))

    async def test_entry_cancels_observed_companions_without_refusal(self):
        for section in ("政策规则", "市场运营", "成员信息"):
            with self.subTest(section=section):
                await self.run_navigation(section=section, stage="entry", unproven=UNPROVEN_RECOMMENDATION + "Extra",
                                          optional_paths=(UNPROVEN_RECOMMENDATION, UNPROVEN_MEMBER_CODE,
                                                          "/px-settlement-infpubquery/intelligentRecommend/getTzggFwznDatas"))

    async def test_already_sent_protection_takes_priority_over_the_local_refusal(self):
        for http, category in ((401, "auth"), (403, "permission"), (412, "unknown"), (429, "rate_limit")):
            with self.subTest(http=http):
                await self.run_navigation(http=http, reason=f"observation_http_{http}", block=category)
        for code, reason, category in ((40302, "observation_business_denied", "permission"),
                                       (429, "observation_rate_limited", "rate_limit"),
                                       (40301, "observation_unexpected_business_status", None)):
            with self.subTest(code=code):
                await self.run_navigation(code=code, reason=reason, block=category)
        with self.subTest(incomplete=True):
            await self.run_navigation(reason="observation_unknown_request", block="unknown", incomplete=True)

    def test_change_information_type_response_uses_menu_tree_schema(self):
        path = "/px-settlement-infpubquery/ipHomeMenu/changeInformationTypeIdNew"
        response = SimpleNamespace(request=SimpleNamespace(url="https://fixture.test" + path),
                                   headers={"content-type": "application/json"})
        gate = object.__new__(production.ProductionGate)
        gate.engine = SimpleNamespace(province=SimpleNamespace(id="jilin"))
        gate.record = lambda *args, **kwargs: None
        valid = {"data": [{"guid": "fixture", "children": []}], "message": "ok", "status": 0}
        self.assertIsNone(production.ProductionGate._payload_protection(gate, response,
                                                                         json.dumps(valid).encode(), ""))
        invalid = {"data": [{"guid": "fixture", "title": "row", "children": []}], "message": "ok", "status": 0}
        recorded = []
        gate.record = lambda *args, **kwargs: recorded.append((args, kwargs))
        self.assertIsNone(production.ProductionGate._payload_protection(gate, response,
                                                                         json.dumps(invalid).encode(), ""))
        self.assertEqual(recorded[0][0], ("jilin_menu_tree_response_invalid",))
        self.assertEqual(recorded[0][1]["skeleton"]["node_keys"], ["children", "guid", "title"])
