"""Only synthetic routes; exercise the real gate, transport, and SQLite ledger."""
import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from pmos import periods, production
from pmos.browser.jilin_navigation import (
    COMPREHENSIVE,
    COMPREHENSIVE_MEMBER_DATA,
    LEAF_QUERY_MISSING,
    MENU_JS,
    SNAPSHOT_PAGE_CLICK_JS,
    JilinNavigation,
)
from pmos.browser.sampling import ComponentSampler
from pmos.browser.transport import _CHECK_JS, _COMPONENT_JS
from pmos.faults import Fault
from pmos.production_accounting import ProductionLog
from pmos.production_jilin_filter_trial import TRIALS, pending_task, schedule_inventory
from observation_helpers import Clock, Page, Request, Response, Route
from sampling_helpers import DECODER, profile
from test_production import ACCOUNT, TRIAL, approve, sample, set_production


TARGET = "/px-settlement-infpubquery/ipDisclosureApply/getData"
COMPANION = "/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType"
UNEXPLAINED_COMPANION = "/synthetic-untested-business-companion"
OUTSIDE = "sampling_request_outside_scope"
UNBOUND = "sampling_data_before_call"
AMBIGUOUS = "jilin_comprehensive_target_origin_ambiguous"
RENDER_MISMATCH = "jilin_comprehensive_leaf_render_mismatch"
BINDER = "async args => true"


class JilinComprehensiveOverlapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self._reset_fixture()

    async def _reset_fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.province, plan = profile(root, pages=(1,))
        historical = self.province.datasets()["fixture"]
        historical.id = "historical"
        historical.save(self.province.datasets_dir / "historical.json")
        selections = json.loads(plan.read_bytes())
        selections["tasks"][0]["dataset"] = historical.id
        plan.write_text(json.dumps(selections))
        self.assertTrue((await sample(self.province, plan, root))["completed_all"])
        self.province.policy = replace(self.province.policy, response_interval_seconds=0.2)
        set_production(self.province)
        self.spec = self.province.datasets()["fixture"]
        self.spec.period = {"kind": "snapshot"}
        self.spec.source["menu_path"] = ["综合查询", "合成栏目", "合成报表"]
        self.spec.request.update(path=TARGET, frame=COMPREHENSIVE, match={"__pmosJilinDataset": self.spec.id},
                                 call="__pmosJilinQuery", prepare=[{"script": "jilin_bind_query", "args": {
                                     "dataset": self.spec.id, "component": "SyntheticSnapshot", "periodKind": "snapshot",
                                     "maxPageSize": 1}}])
        self.spec.save()
        self.following = replace(self.spec, id="following", source={**self.spec.source, "menu_path": [
            "综合查询", "合成栏目", "另一个合成报表"]}, request={**self.spec.request,
            "match": {"__pmosJilinDataset": "following"}, "prepare": [{"script": "jilin_bind_query", "args": {
                **self.spec.request["prepare"][0]["args"], "dataset": "following"}}]})
        self.following.save(self.province.datasets_dir / "following.json")
        scripts = self.province.directory / "scripts"
        scripts.mkdir()
        (scripts / "jilin_bind_query.js").write_text(BINDER)

        env = patch.dict(os.environ, PMOS_DATA=str(root / "production"))
        env.start()
        self.addCleanup(env.stop)
        approve(self.province, root, 10, datasets="fixture,following")
        self.clock = Clock()
        self.engine = production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=self.clock)
        self.addCleanup(self.engine.release)
        self.engine.ledger.seed(self.spec.id, [TRIAL])
        self.page = Page()
        self.page.url = self.province.origin + COMPREHENSIVE
        self.page.main_frame = self.page.page = self.page
        self.page.is_detached = lambda: False
        self.page.is_closed = lambda: False
        self.old = SimpleNamespace(page=self.page, url=self.province.origin + "/synthetic-old-report/#/list",
                                   is_detached=lambda: False)
        self.gate = production.ProductionGate(self.page, self.engine, ProductionLog(self.engine.ledger, "overlap-fixture"),
                                              asyncio.Event(), dataset_paths={TARGET},
                                              background_paths=(), telemetry_paths=())
        self.gate.clock = self.clock
        self.native = ComponentSampler(self.page, self.province, self.gate)
        self.engine.transport = production.ProductionTransport(self.native, self.gate)
        self.route_tasks = []
        self.spacing = asyncio.Event()
        self.release_spacing = asyncio.Event()

    async def test_attachment_detail_probe_aborts_all_routes_and_records_only_bound_shapes(self):
        same_origin = self.route(COMPANION, self.page)
        external = self.route(COMPANION, self.page)
        external.request.url = "https://outside.example/detail"
        document = self.route(TARGET, self.page)
        document.request.resource_type = "document"

        async with self.gate.attachment_detail_probe(123) as requests:
            for route in (same_origin, external, document):
                await self.gate.handle(route)

        self.assertTrue(all(route.aborted.is_set() and not route.continued.is_set()
                            for route in (same_origin, external, document)))
        self.assertEqual([request.get("path") for request in requests], [COMPANION, None, None])
        self.assertEqual(requests[0]["body"]["fields"]["data"]["fields"]["menuId"], {"type": "string"})
        self.assertIsNone(self.gate.attachment_detail_capture)
        self.assertEqual(self.engine.ledger.db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0], 0)

    def route(self, path, frame, *, hold=False, page=1, size=1, total=1):
        first = (page - 1) * size
        records = [{"value": 7 + i} for i in range(first, min(first + size, total))]
        reply = Response(payload={"status": 0, "data": {"records": records, "current": page, "size": size,
                                                       "total": total}}, hold=hold)
        reply.headers = {"content-type": "application/json"}
        body = {"data": {"menuId": "synthetic-selected-menu"}, "pageInfo": {"pageNum": page, "pageSize": size}}
        request = Request(self.province.origin + path, body=body, response=reply)
        request.post_data_json = body
        request.frame = frame
        return Route(request)

    async def collect(self, mode):
        # These cases cover the distinct, explicitly invoked native path.
        self.spec.request["prepare"][0]["args"]["periodKind"] = "day"
        self.spec.save()
        self.companion = self.route(COMPANION, self.page)
        self.first = self.route(TARGET, self.old if mode in ("unbound-old-frame", "bound-old-frame") else self.page,
                                hold=mode == "sent-overlap")
        self.second = self.route(TARGET, self.page)
        evaluate = self.page.evaluate
        handler = None

        async def select_frame(request):
            async with self.gate.navigation("leaf", request):
                await handler(self.companion)
                if mode == "leaf-default":
                    await handler(self.first)
            return self.page

        async def wait_at_spacing(delay):
            self.assertAlmostEqual(delay, 0.2)
            self.spacing.set()
            await self.release_spacing.wait()
            await self.clock.sleep(delay)

        async def evaluate_fixture(script, argument=None):
            if script == BINDER:
                return True
            if script == _CHECK_JS:
                return True
            if script == _COMPONENT_JS:
                self.route_tasks.append(asyncio.create_task(handler(self.first)))
                if mode == "native-returned":
                    self.release_spacing.set()
                    return True  # The scheduled route runs after evaluate returns.
                if mode in ("overlap", "sent-overlap", "unique"):
                    await self.spacing.wait()
                    self.assertIs(self.gate.target, self.first.request)
                    self.assertFalse(self.gate.target_sent)
                    self.assertEqual(self.first.continue_calls, 0)
                    self.assertEqual(self.target_rows(), [])
                    if mode == "overlap":
                        await handler(self.second)
                    self.release_spacing.set()
                    if mode == "sent-overlap":
                        await self.first.continued.wait()
                        try:
                            self.assertTrue(self.gate.target_sent)
                            self.assertEqual(production.pending_requests(self.engine.ledger), 1)
                            await handler(self.second)
                        finally:
                            self.first.request.answer.ended.set()
                await asyncio.shield(self.route_tasks[0])
                return True
            return await evaluate(script, argument)

        async def settled():
            if mode == "unbound-old-frame":
                self.route_tasks.append(asyncio.create_task(handler(self.first)))
                await asyncio.shield(self.route_tasks[0])

        async def wait_for_function(script, *, timeout):
            return SimpleNamespace(dispose=settled)

        self.native.select_frame = select_frame
        self.page.evaluate = evaluate_fixture
        self.page.wait_for_function = wait_for_function
        self.gate.sleep = wait_at_spacing
        async with self.gate:
            handler = self.page.context.handler
            try:
                async with asyncio.timeout(3):
                    if mode in ("native-returned", "unique"):
                        result = await self.engine.collect(self.spec, TRIAL)
                        self.assertEqual(result.outcome.result, "saved")
                    elif mode == "sent-overlap":
                        with self.assertRaises(Fault) as caught:
                            await self.engine.collect(self.spec, TRIAL)
                        self.assertEqual(caught.exception.code, AMBIGUOUS)
                        self.assertFalse(caught.exception.unsent)
                    else:
                        with self.assertRaises(Fault) as caught:
                            await self.engine.collect(self.spec, TRIAL)
                        fault = caught.exception
                        expected = UNBOUND if mode in ("leaf-default", "unbound-old-frame") else OUTSIDE
                        self.assertEqual((fault.code, fault.category, fault.unsent), (expected, "local", True),
                                         repr(fault.__context__))
                        self.assertFalse(self.gate.blocked)
                        self.assertFalse(self.gate.target_sent)
                        self.assertEqual(self.engine.ledger.last_attempt("collect")["outcome"], "not_sent")
                        self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], "pending")
                        identity = self.engine.task_identity(self.spec, TRIAL, page=1)
                        self.assertFalse(self.engine.ledger.consumed_identity(identity.key))
            finally:
                self.release_spacing.set()
                self.first.request.answer.ended.set()
                await asyncio.gather(*self.route_tasks)
            self.assertEqual(production.pending_requests(self.engine.ledger), 0)
            self.assertFalse(self.gate.inflight)
            self.assertIsNone(self.engine.state.blocked())

    def target_rows(self):
        return [tuple(row) for row in self.engine.ledger.db.execute(
            "SELECT sequence,charged,outcome,http_status,reason FROM production_requests WHERE path=? ORDER BY sequence",
            (TARGET,))]

    def candidates(self):
        return [event for line in self.gate.log.path.read_text().splitlines()
                if (event := json.loads(line))["event"] == "jilin_comprehensive_query_candidate"]

    def leaf_preflights(self):
        return self.events("jilin_comprehensive_leaf_preflight")

    def events(self, kind):
        return [event for line in self.gate.log.path.read_text().splitlines()
                if (event := json.loads(line))["event"] == kind]

    async def collect_leaf(self, mode, *, status=403, path=TARGET):
        if path != TARGET:
            self.spec.request["path"] = path
            self.spec.save()
            self.gate.dataset_paths = {path}
        self.first = self.route(path, self.page, hold=mode in ("queued_duplicate", "late_duplicate"),
                                total=0 if mode == "empty" else 1)
        self.second = self.route(path, self.page)
        self.before_click = self.route(path, self.page)
        self.before_confirmation = self.route(path, self.page)
        self.companion = self.route(COMPANION, self.page)
        self.following_route = self.route(TARGET, self.page)
        self.unexplained = [self.route(UNEXPLAINED_COMPANION, self.page) for _ in range(3)]
        self.late_companion = self.route(COMPANION, self.page)
        self.old.url = self.page.url
        self.first.request.post_data = "synthetic opaque body"  # The post body is deliberately not a native model.
        del self.first.request.post_data_json
        if mode == "denied":
            self.first.request.answer.status = status
        elif mode == "unknown_business":
            raw = json.loads(self.first.request.answer.payload)
            raw["status"] = 999999
            self.first.request.answer.payload = json.dumps(raw).encode()
        elif mode == "incomplete":
            self.first.request.answer.error = "synthetic incomplete response"
        elif mode == "wrong_frame":
            self.second.request.frame = self.old
        elif mode == "wrong_path":
            self.second.request.url = self.province.origin + COMPREHENSIVE_MEMBER_DATA
        elif mode == "wrong_method":
            self.second.request.method = "GET"
        elif mode == "wrong_resource_type":
            self.second.request.resource_type = "document"

        def check_charged_before_send(route):
            db = self.engine.ledger.db
            row = db.execute("SELECT charged,outcome,attempt_id FROM production_requests "
                             "WHERE path=? AND outcome='pending'", (urlsplit(route.request.url).path,)).fetchone()
            self.assertEqual(tuple(row), (1, "pending", self.gate.attempt))
            self.assertIs(route.request, self.gate.target)
            self.assertIsNotNone(db.execute("SELECT identity_key FROM attempt_identities WHERE attempt_id=?",
                                            (self.gate.attempt,)).fetchone())

        for route in (self.first, self.following_route):
            route.before = lambda r=route: check_charged_before_send(r)

        async def wait_at_spacing(delay):
            self.assertAlmostEqual(delay, 0.2)
            self.spacing.set()
            await self.release_spacing.wait()
            await self.clock.sleep(delay)

        if mode == "queued_duplicate":
            self.gate.sleep = wait_at_spacing
        elif mode == "unexplained_companions":
            self.gate.sleep = self.clock.sleep

        async def verify(*args, **kwargs):
            target = self.gate.target
            self.assertTrue(target.answer.ended.is_set())
            self.assertEqual(production.pending_requests(self.engine.ledger), 0)
            dataset = self.spec.id if target is self.first.request else self.following.id
            self.assertEqual(self.engine.archive.records(dataset), [])
            if mode == "unexplained_companions":
                self.assertIsNone(self.gate.stage)
                await self.page.context.handler(self.unexplained[2])
                await self.page.context.handler(self.late_companion)
            if mode == "render_mismatch" and target is self.first.request:
                return {"ok": False, "reason": "total_mismatch"}
            if mode == "empty":
                return {"ok": True, "page_number": 1, "page_size": 1, "reported_total": 0, "records": 0}
            return {"ok": True, "page_number": 1, "page_size": 1, "reported_total": 1, "records": 1}

        navigation = JilinNavigation(self.page, self.province, self.gate)

        async def ensure_frame(request):
            handler = self.page.context.handler
            route = self.following_route if request["_jilin_navigation"]["dataset"] == "following" else self.first
            if route is self.following_route:
                async with self.gate.navigation("leaf", request):
                    self.gate.expect_comprehensive_leaf(self.page, request, "another-synthetic-menu")
                    self.gate.note_comprehensive_leaf_click_result(True)
                    await handler(route)
                return self.page
            async with self.gate.navigation("leaf", request):
                if mode == "unexplained_companions":
                    await handler(self.unexplained[0])
                if mode == "before_click":
                    # A default query due to preparation must not occupy the click's first slot.
                    await handler(self.before_click)
                    self.assertEqual((self.before_click.continue_calls, self.before_click.abort_calls), (0, 1))
                if mode == "queued_duplicate":
                    await handler(self.companion)
                self.gate.expect_comprehensive_leaf(self.page, request, "synthetic-selected-menu")
                if mode in ("before_click", "failed_click"):
                    await handler(self.before_confirmation if mode == "before_click" else route)
                    if mode == "failed_click":
                        self.gate.note_comprehensive_leaf_click_result(False)
                        raise Fault(LEAF_QUERY_MISSING, "local", unsent=True)
                    self.assertEqual((self.before_confirmation.continue_calls, self.before_confirmation.abort_calls), (0, 1))
                self.gate.note_comprehensive_leaf_click_result(True)
                if mode == "unexplained_companions":
                    await handler(self.unexplained[1])
                if mode in ("wrong_frame", "wrong_path", "wrong_method", "wrong_resource_type"):
                    await handler(self.second)
                    self.assertEqual((self.second.continue_calls, self.second.abort_calls), (0, 1))
                task = asyncio.create_task(handler(route))
                try:
                    if mode == "queued_duplicate":
                        await self.spacing.wait()
                        self.assertEqual(route.continue_calls, 0)
                        self.assertEqual(production.pending_requests(self.engine.ledger), 0)
                        await handler(self.second)
                        self.assertEqual((self.second.continue_calls, self.second.abort_calls), (0, 1))
                    if mode == "late_duplicate":
                        await route.continued.wait()
                        self.assertEqual(production.pending_requests(self.engine.ledger), 1)
                        await handler(self.second)
                        self.assertEqual((self.second.continue_calls, self.second.abort_calls), (0, 1))
                finally:
                    self.release_spacing.set()
                    route.request.answer.ended.set()
                    await task
            if self.gate.refusal or self.gate.closed:
                raise Fault(self.gate.refusal or self.gate.reason, "local", unsent=not self.gate.target_sent)
            return self.page

        navigation.ensure_frame = ensure_frame
        self.native.invoke = AsyncMock(side_effect=AssertionError("second formal invocation"))
        self.engine.transport = production.ProductionTransport(self.native, self.gate, navigation)
        with patch.object(production, "verify_leaf_reply", side_effect=verify, create=True) as proof, \
                patch.object(production, "arm_leaf_render", new=AsyncMock(), create=True):
            async with self.gate, asyncio.timeout(3):
                if mode == "render_mismatch":
                    await self.engine.tick()
                    self.assertEqual(self.engine.dataset_holds()[self.spec.id]["status"], "quarantined")
                    self.assertEqual(set(self.engine.dataset_holds()), {self.spec.id})
                    failed = self.engine.ledger.last_attempt("collect")
                    self.assertEqual((failed["outcome"], failed["http_status"], failed["reason"]),
                                     ("failed", 200, RENDER_MISMATCH))
                    identity = self.engine.task_identity(self.spec, TRIAL, page=1)
                    self.assertTrue(self.engine.ledger.consumed_identity(identity.key))
                    isolated, = self.engine.quarantine.records(self.spec.id)
                    payload = self.first.request.answer.payload
                    self.assertEqual(isolated["scope"], f"attempt_{failed['id']}")
                    self.assertEqual((isolated["identity_key"], isolated["request_sequence"], isolated["reason"]),
                                     (identity.key, 1, RENDER_MISMATCH))
                    self.assertEqual(isolated["sha256"], hashlib.sha256(payload).hexdigest())
                    self.assertEqual((self.engine.quarantine.root / isolated["path"]).read_bytes(), payload)
                    self.assertFalse(self.gate.closed)
                    self.assertIsNone(self.engine.state.blocked())
                    task = self.engine.ledger.task(self.spec.id, TRIAL)
                    self.assertEqual((task["status"], task["reason"]), ("failed", f"isolated:{RENDER_MISMATCH}"))
                    await self.clock.sleep(1)
                    await self.engine.tick()
                    self.assertEqual(self.engine.ledger.task(self.following.id, TRIAL)["status"], "saved")
                    self.assertEqual(self.following_route.continue_calls, 1)
                    self.assertEqual(proof.await_count, 2)
                elif mode in ("denied", "incomplete", "failed_click", "unknown_business"):
                    with self.assertRaises(Fault) as caught:
                        await self.engine.collect(self.spec, TRIAL)
                    expected = {"denied": f"observation_http_{status}", "incomplete": "observation_unknown_request",
                                "unknown_business": "observation_unexpected_business_status",
                                "failed_click": LEAF_QUERY_MISSING}[mode]
                    self.assertEqual(caught.exception.code, expected)
                    self.assertEqual(caught.exception.unsent, mode == "failed_click")
                    proof.assert_not_awaited()
                else:
                    result = await self.engine.collect(self.spec, TRIAL)
                    wanted = "empty" if mode == "empty" else "saved"
                    self.assertEqual(result.outcome.result, wanted)
                    self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], wanted)
                    proof.assert_awaited_once()
            self.native.invoke.assert_not_called()
            self.assertEqual(production.pending_requests(self.engine.ledger), 0)
        self.assertEqual(self.second.continue_calls, 0)
        self.assertEqual(self.first.continue_calls, int(mode != "failed_click"))
        self.assertEqual(bool(self.engine.state.blocked()), mode in ("denied", "incomplete", "unknown_business"))
        self.assertEqual(len(self.engine.archive.records(self.spec.id)),
                         int(mode not in ("denied", "incomplete", "failed_click", "render_mismatch", "empty",
                                          "unknown_business")))

    async def test_post_click_path_is_saved_after_render_without_reading_opaque_request_body(self):
        await self.collect_leaf("success")
        self.assertEqual(self.target_rows(), [(1, 1, "finished", 200, None)])
        preflight, = self.leaf_preflights()
        self.assertEqual(
            (preflight["stage_leaf"], preflight["navigation_request"], preflight["main_frame"],
             preflight["comprehensive_route"], preflight["snapshot_page"], preflight["menu_id_present"]),
            (True, True, True, True, True, True),
        )
        self.assertEqual(preflight["page_number"], 1)
        proof, = self.events("jilin_comprehensive_leaf_render_check")
        self.assertTrue(proof["ok"])
        self.assertEqual(proof["response_sha256"], hashlib.sha256(self.first.request.answer.payload).hexdigest())

    async def test_exactly_configured_getdatajy_path_is_also_eligible(self):
        await self.collect_leaf("success", path=COMPREHENSIVE_MEMBER_DATA)
        admitted, = self.events("jilin_comprehensive_leaf_target_admitted")
        starts = self.events("business_request")
        self.assertEqual([(start["sequence"], start["path"]) for start in starts],
                         [(admitted["sequence"], COMPREHENSIVE_MEMBER_DATA)])

    async def test_verified_empty_snapshot_is_settled_without_an_original_row_file(self):
        await self.collect_leaf("empty")
        receipt, = self.engine.responses.records(self.spec.id)
        proof = receipt["jilin_snapshot_page"]
        self.assertEqual((receipt["outcome"], proof["reported_total"], proof["records"]), ("empty", 0, 0))
        self.assertEqual(self.engine.quarantine.records(self.spec.id), [])

    async def test_inventory_opens_snapshot_leaf_and_refuses_its_automatic_query(self):
        await self.inventory_snapshot()

    async def test_member_inventory_refuses_the_query_before_selecting_a_page_size(self):
        self.spec.request["path"] = production.JILIN_MEMBER_LIST_PATH
        self.spec.request["prepare"][0]["args"]["component"] = "marketShowQueryZHC"
        self.spec.save()
        self.gate.dataset_paths = {self.spec.request["path"]}
        members = {self.spec.id}
        with patch.object(production, "MEMBER_LISTS", members), \
                patch("pmos.browser.jilin_navigation.MEMBER_LISTS", members):
            await self.inventory_snapshot()

    async def inventory_snapshot(self):
        self.engine.ledger.settle_task(self.spec.id, TRIAL, "saved")
        anchor = periods.today().isoformat()
        schedule_inventory(self.province, self.spec.id, anchor, production.filter_coverage.APPROVAL, record=lambda: None)
        navigation = JilinNavigation(self.page, self.province, self.gate)
        self.engine.transport.navigation = navigation
        navigation._filter_controls = "fixture inventory"
        navigation._enter = AsyncMock()
        navigation._section = AsyncMock()
        navigation._frame = AsyncMock(return_value=self.page)
        navigation._ready_frame = AsyncMock(return_value=(self.page, {"pageSize": 1}))
        navigation._prepare_member_size = unittest.mock.Mock(side_effect=navigation._prepare_member_size)
        navigation._selected = AsyncMock(side_effect=[False, True, True, True])
        self.native.invoke = AsyncMock()
        route = self.route(self.spec.request["path"], self.page)

        async def leaf(*_args):
            await self.page.context.handler(route)

        async def evaluate(script, argument=None):
            if script == navigation._filter_controls and argument["action"] == "inventory":
                return [{"position": 1, "pagination": True}]
            if "PMOS_OBSERVE_SIGNALS" in script:
                return {}
            return True

        navigation._leaf = leaf
        self.page.evaluate = evaluate
        async with self.gate:
            for _ in range(2):
                task = pending_task(self.engine, [self.spec])
                self.assertIsNotNone(task, self.engine.state.read(TRIALS)[self.spec.id])
                await self.engine.collect(self.spec, task["period"], task["scope"])
        proof = self.engine.state.read(TRIALS)[self.spec.id]
        self.assertEqual((proof["status"], proof["result"]), ("completed", "no_filters"))
        self.assertEqual(route.continue_calls, 0)
        self.assertEqual(route.abort_calls, 1)
        self.native.invoke.assert_not_awaited()
        arguments = navigation._prepare_member_size.call_args.args[1]
        self.assertNotIn("_jilin_member_first", arguments)
        self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], "saved")

    async def test_unknown_target_business_code_keeps_province_protection(self):
        await self.collect_leaf("unknown_business")
        self.assertEqual(self.engine.state.blocked()["reason"], "observation_unexpected_business_status")

    async def test_default_before_click_is_cancelled_and_cannot_claim_following_target(self):
        await self.collect_leaf("before_click")
        self.assertEqual([row[1:] for row in self.target_rows()],
                         [(0, "not_sent", None, production.JILIN_BEFORE_LEAF_CLICK),
                          (0, "not_sent", None, production.JILIN_BEFORE_LEAF_CLICK), (1, "finished", 200, None)])

    async def test_failed_click_cannot_forward_any_candidate(self):
        await self.collect_leaf("failed_click")
        self.assertEqual(self.first.abort_calls, 1)
        self.assertFalse(self.engine.ledger.consumed_identity(self.engine.task_identity(self.spec, TRIAL, page=1).key))

    async def test_sibling_cannot_claim_the_clicks_first_slot(self):
        await self.collect_leaf("wrong_frame")

    async def test_other_report_path_cannot_claim_the_clicks_first_slot(self):
        await self.collect_leaf("wrong_path")

    async def test_other_method_cannot_claim_the_clicks_first_slot(self):
        await self.collect_leaf("wrong_method")

    async def test_form_document_post_cannot_claim_the_clicks_first_slot(self):
        await self.collect_leaf("wrong_resource_type")

    async def test_unexplained_companions_are_never_sent_during_leaf_or_postproof(self):
        await self.collect_leaf("unexplained_companions")
        self.assertEqual([(route.continue_calls, route.abort_calls) for route in self.unexplained], [(0, 1)] * 3)
        rows = self.engine.ledger.db.execute(
            "SELECT charged,outcome,http_status FROM production_requests WHERE path=? ORDER BY sequence",
            (UNEXPLAINED_COMPANION,))
        self.assertEqual([tuple(row) for row in rows], [(0, "not_sent", None)] * 3)
        self.assertEqual((self.late_companion.continue_calls, self.late_companion.abort_calls), (0, 1))

    async def test_duplicate_while_first_waits_for_spacing_leaves_only_first_charge(self):
        await self.collect_leaf("queued_duplicate")
        self.assertEqual([row[1:] for row in self.target_rows()],
                         [(1, "finished", 200, None), (0, "not_sent", None, production.JILIN_LEAF_DUPLICATE)])

    async def test_duplicate_while_first_in_flight_leaves_first_saveable(self):
        await self.collect_leaf("late_duplicate")
        self.assertEqual([row[1:] for row in self.target_rows()],
                         [(1, "finished", 200, None), (0, "not_sent", None, production.JILIN_LEAF_DUPLICATE)])

    async def test_render_mismatch_quarantines_original_holds_only_dataset_and_allows_next_tick(self):
        await self.collect_leaf("render_mismatch")

    async def test_leaf_http_permission_failure_still_blocks_the_province(self):
        await self.collect_leaf("denied")

    async def test_leaf_http_login_failure_still_blocks_the_province(self):
        await self.collect_leaf("denied", status=401)
        self.assertEqual(self.engine.state.blocked()["category"], "auth")

    async def test_leaf_http_precondition_failure_still_blocks_the_province(self):
        await self.collect_leaf("denied", status=412)

    async def test_leaf_http_request_limit_still_blocks_the_province(self):
        await self.collect_leaf("denied", status=429)
        self.assertEqual(self.engine.state.blocked()["category"], "rate_limit")

    async def test_leaf_incomplete_response_still_blocks_the_province(self):
        await self.collect_leaf("incomplete")

    async def collect_leaf_pages(self, *, recover_cursor, changed_pagination=None):
        first = self.route(TARGET, self.page, page=1, size=2, total=3)
        second = self.route(TARGET, self.page, page=2,
                            size=1 if changed_pagination == "size" else 2,
                            total=4 if changed_pagination == "total" else 3)
        actions = []
        evaluate = self.page.evaluate

        async def fixture_evaluate(script, argument=None):
            if script == MENU_JS:
                action = argument["action"]
                if action == "read":
                    return {"count": 1, "id": "synthetic-selected-menu", "selected": True}
                if action == "prepare-click":
                    return {"count": 1, "id": "synthetic-selected-menu", "prepared": True}
                if action == "click-only":
                    self.assertEqual(argument["expectedId"], "synthetic-selected-menu")
                    actions.append(("leaf", 1))
                    self.route_tasks.append(asyncio.create_task(self.page.context.handler(first)))
                    return {"count": 1, "id": "synthetic-selected-menu", "clicked": True}
            if script == SNAPSHOT_PAGE_CLICK_JS:
                self.assertEqual((argument["menuId"], argument["page"], argument["size"]),
                                 ("synthetic-selected-menu", 2, 2))
                actions.append(("pager", 2))
                self.route_tasks.append(asyncio.create_task(self.page.context.handler(second)))
                return {"clicked": True}
            return await evaluate(script, argument)

        async def verify(frame, request, menu_id, body, **kwargs):
            loaded = json.loads(body)["data"]
            self.assertIs(frame, self.page)
            self.assertEqual(menu_id, "synthetic-selected-menu")
            self.assertEqual(request["args"][1], loaded["current"])
            if loaded["current"] == 2:
                self.assertEqual(request["args"][2], 2)
            return {"ok": True, "reason": None, "page_number": loaded["current"], "page_size": loaded["size"],
                    "reported_total": loaded["total"], "records": len(loaded["records"])}

        def install_transport(gate):
            native = ComponentSampler(self.page, self.province, gate)
            native.invoke = AsyncMock(side_effect=AssertionError("unexpected native component invocation"))
            navigation = JilinNavigation(self.page, self.province, gate)
            self.engine.transport = production.ProductionTransport(native, gate, navigation)
            return native

        self.page.evaluate = fixture_evaluate
        self.gate.sleep = self.clock.sleep
        self.assertEqual(self.spec.request["pagination"]["page_size"], 1)
        with patch.object(production, "verify_leaf_reply", side_effect=verify) as checked, \
                patch.object(production, "arm_leaf_render", new=AsyncMock(return_value=True)):
            native = install_transport(self.gate)
            async with self.gate, asyncio.timeout(3):
                result = await self.engine.collect(self.spec, TRIAL)
                self.assertEqual(result.outcome.result, "saved")
                await asyncio.gather(*self.route_tasks)
            native.invoke.assert_not_called()
            cursor = self.engine.state.read("page_cursor")
            self.assertEqual((cursor["page"], cursor["page_size"], cursor["records"], cursor["reported_total"]),
                             (2, 2, 2, 3))
            self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], "pending")
            identity = self.engine.task_identity(self.spec, TRIAL, page=1)
            self.assertTrue(self.engine.ledger.consumed_identity(identity.key))
            receipt, = self.engine.responses.records(self.spec.id)
            proof = receipt["jilin_snapshot_page"]
            self.assertEqual((proof["page_number"], proof["page_size"], proof["records"], proof["reported_total"]),
                             (1, 2, 2, 3))
            self.assertEqual((proof["identity_key"], proof["request_sequence"], proof["sha256"]),
                             (identity.key, 1, hashlib.sha256(first.request.answer.payload).hexdigest()))
            if recover_cursor:
                # Simulate interruption after durable page settlement but before writing its cursor.
                self.engine.state.remove("page_cursor")
            self.engine.release()

            # New worker and gate, same persisted task and same already selected browser report.
            await self.clock.sleep(1)
            self.engine = production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=self.clock)
            self.addCleanup(self.engine.release)
            resumed = production.ProductionGate(
                self.page, self.engine, ProductionLog(self.engine.ledger, "overlap-resumed-fixture"), asyncio.Event(),
                dataset_paths={TARGET}, background_paths=(), telemetry_paths=())
            resumed.clock, resumed.sleep = self.clock, self.clock.sleep
            native = install_transport(resumed)
            async with resumed, asyncio.timeout(3):
                if recover_cursor:
                    await self.engine.collect(self.spec, TRIAL)
                    self.assertEqual(actions, [("leaf", 1)])
                    self.assertEqual(self.engine.state.read("page_cursor")["page_size"], 2)
                    self.assertEqual(checked.await_count, 1)
                result = await self.engine.collect(self.spec, TRIAL)
                await asyncio.gather(*self.route_tasks)
                self.assertFalse(resumed.closed)
            native.invoke.assert_not_called()
            self.assertEqual(checked.await_count, 2)
        self.assertEqual(actions, [("leaf", 1), ("pager", 2)])
        self.assertEqual((first.continue_calls, second.continue_calls), (1, 1))
        self.assertIsNone(self.engine.state.read("page_cursor"))
        self.assertIsNone(self.engine.state.blocked())
        self.assertEqual(production.pending_requests(self.engine.ledger), 0)
        task = self.engine.ledger.task(self.spec.id, TRIAL)
        if changed_pagination:
            self.assertIsNone(result)
            self.assertEqual((task["status"], task["reason"]), ("failed", f"isolated:{RENDER_MISMATCH}"))
            self.assertEqual(self.engine.dataset_holds()[self.spec.id]["status"], "quarantined")
            original, = self.engine.archive.records(self.spec.id)
            self.assertEqual((original["page"], original["records"], original["sha256"]),
                             (1, 2, hashlib.sha256(first.request.answer.payload).hexdigest()))
            isolated, = self.engine.quarantine.records(self.spec.id)
            reason = "continuation_page_size_changed" if changed_pagination == "size" else "continuation_total_changed"
            payload = second.request.answer.payload
            self.assertEqual((isolated["page_number"], isolated["render_reason"], isolated["sha256"]),
                             (2, reason, hashlib.sha256(payload).hexdigest()))
            self.assertEqual((self.engine.quarantine.root / isolated["path"]).read_bytes(), payload)
            return
        self.assertEqual(task["status"], "saved")
        self.assertEqual(len(self.engine.archive.records(self.spec.id)), 2)
        self.assertEqual([tuple(row) for row in self.engine.ledger.db.execute(
            "SELECT json_extract(i.identity_json,'$.page'), json_extract(i.identity_json,'$.dimensions._page_size') "
            "FROM attempt_identities i JOIN attempts a ON a.id=i.attempt_id "
            "WHERE a.kind='collect' AND a.dataset=? AND a.outcome='success' ORDER BY a.id", (self.spec.id,))],
            [(1, 1), (2, 2)])

    async def test_leaf_page_two_uses_the_observed_size_with_a_fresh_worker(self):
        await self.collect_leaf_pages(recover_cursor=False)

    async def test_lost_cursor_uses_durable_observed_size_without_resending_first_page(self):
        await self.collect_leaf_pages(recover_cursor=True)

    async def test_pager_total_or_size_drift_quarantines_only_the_second_page(self):
        for index, change in enumerate(("total", "size")):
            with self.subTest(change=change):
                if index:
                    await self._reset_fixture()
                await self.collect_leaf_pages(recover_cursor=False, changed_pagination=change)

    async def test_old_sibling_before_native_call_is_not_the_formal_target(self):
        await self.collect("unbound-old-frame")
        self.assertEqual(self.target_rows(), [(2, 0, "not_sent", None, UNBOUND)])
        candidate, = self.candidates()
        self.assertEqual((candidate["frame_role"], candidate["action_phase"], candidate["match_state"],
                          candidate["first_match_sequence"], candidate["target_sent"]),
                         ("same_origin_sibling", "before_native_call", "before_binding", None, False))

    async def test_leaf_request_is_not_forwarded_as_a_companion_before_the_native_call(self):
        await self.collect("leaf-default")
        self.assertEqual(self.target_rows(), [(2, 0, "not_sent", None, UNBOUND)])
        self.assertEqual(self.first.continue_calls, 0)
        candidate, = self.candidates()
        self.assertEqual((candidate["frame_role"], candidate["action_phase"], candidate["match_state"],
                          candidate["first_match_sequence"], candidate["target_sent"]),
                         ("main", "leaf", "before_binding", None, False))

    async def test_old_sibling_after_expect_still_cannot_claim_the_target(self):
        # A sibling may still show the same SPA URL. The bound frame object is decisive.
        self.old.url = self.page.url
        await self.collect("bound-old-frame")
        self.assertEqual(self.target_rows(), [(2, 0, "not_sent", None, OUTSIDE)])
        candidate, = self.candidates()
        self.assertEqual((candidate["frame_role"], candidate["action_phase"], candidate["match_state"],
                          candidate["first_match_sequence"], candidate["target_sent"]),
                         ("same_origin_sibling", "native_call", "frame_mismatch", None, False))

    async def test_two_matching_posts_during_the_response_interval_are_both_refused(self):
        await self.collect("overlap")
        self.assertEqual(self.target_rows(), [(2, 0, "not_sent", None, OUTSIDE), (3, 0, "not_sent", None, OUTSIDE)])
        self.assertEqual((self.first.continue_calls, self.second.continue_calls), (0, 0))
        candidates = self.candidates()
        self.assertEqual([(event["match_state"], event["first_match_sequence"], event["target_sent"])
                          for event in candidates], [("first_match", 2, False), ("overlapping_match", 2, False)])
        self.assertTrue(all(event["frame_role"] == "bound_main" and event["action_phase"] == "native_call"
                            for event in candidates))
        self.assertEqual(self.engine.ledger.attempts_since_handoff(), 1)
        self.assertEqual(list(self.engine.archive.records(self.spec.id)), [])

    async def test_a_single_bound_post_waits_for_spacing_and_saves_exactly_once(self):
        await self.collect("unique")
        self.assertEqual(self.target_rows(), [(2, 1, "finished", 200, None)])
        delay, = self.clock.waits
        self.assertAlmostEqual(delay, 0.2)
        self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], "saved")
        self.assertEqual(len(list(self.engine.archive.records(self.spec.id))), 1)
        candidate, = self.candidates()
        self.assertEqual((candidate["frame_role"], candidate["action_phase"], candidate["match_state"],
                          candidate["first_match_sequence"], candidate["target_sent"]),
                         ("bound_main", "native_call", "first_match", 2, False))

    async def test_native_call_return_is_a_timing_fact_not_a_new_binding(self):
        await self.collect("native-returned")
        self.assertEqual(self.target_rows(), [(2, 1, "finished", 200, None)])
        candidate, = self.candidates()
        self.assertEqual((candidate["frame_role"], candidate["action_phase"], candidate["match_state"],
                          candidate["first_match_sequence"], candidate["target_sent"]),
                         ("bound_main", "native_returned", "first_match", 2, False))

    async def test_duplicate_after_the_first_post_is_sent_quarantines_the_ambiguous_reply(self):
        await self.collect("sent-overlap")
        self.assertTrue(self.gate.closed)
        self.assertEqual(self.target_rows(), [(2, 1, "finished", 200, None), (3, 0, "not_sent", None, OUTSIDE)])
        self.assertEqual((self.first.continue_calls, self.second.continue_calls), (1, 0))
        self.assertEqual(self.engine.ledger.attempts_since_handoff(), 2)
        self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], "pending")
        self.assertEqual(list(self.engine.archive.records(self.spec.id)), [])
        attempt = self.engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", AMBIGUOUS))
        identity = self.engine.task_identity(self.spec, TRIAL, page=1)
        self.assertTrue(self.engine.ledger.consumed_identity(identity.key))
        quarantined, = self.engine.quarantine.records(self.spec.id)
        payload = self.first.request.answer.payload
        self.assertEqual((self.engine.quarantine.root / quarantined["path"]).read_bytes(), payload)
        self.assertEqual(quarantined["sha256"], hashlib.sha256(payload).hexdigest())
        first, second = self.candidates()
        self.assertFalse(first["target_sent"])
        self.assertEqual((second["frame_role"], second["action_phase"], second["match_state"],
                          second["first_match_sequence"], second["target_sent"]),
                         ("bound_main", "native_call", "duplicate_after_send", 2, True))


class LeafClickDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    class Page:
        def __init__(self, result):
            self.url = "https://example.invalid" + COMPREHENSIVE
            self.main_frame = self
            self.page = self
            self.frames = [self]
            self.result = result
            self.actions = []

        async def evaluate(self, script, argument=None):
            if script == MENU_JS:
                action = argument["action"]
                self.actions.append(action)
                if action == "read":
                    return {"count": 1, "id": "leaf-1", "selected": True}
                if action == "prepare-click":
                    return {**self.result, "count": 1, "id": "leaf-1",
                            "prepared": self.result.get("prepared", True)}
                if action == "click-only":
                    return {"id": "leaf-1", **self.result}
            return {}

        def is_closed(self):
            return False

        def is_detached(self):
            return False

    class Gate:
        def __init__(self):
            self.user_stop = asyncio.Event()
            self.engine = SimpleNamespace(state=SimpleNamespace(control=lambda: {}))
            self.closed = False
            self.refusal = None
            self.target_sent = False
            self.events = []
            self.expected = None
            self.click_result = None

        async def wait_idle(self):
            return None

        def expect_comprehensive_leaf(self, frame, request, menu_id, *, click_id=None):
            self.expected = (frame, request, menu_id)
            return click_id or "synthetic-click"

        def note_comprehensive_leaf_click_result(self, clicked, *, clicked_at=None):
            self.click_result = (clicked, clicked_at)

        def record(self, event, **fields):
            self.events.append({"event": event, **fields})

    def navigation(self, result):
        page = self.Page(result)
        gate = self.Gate()
        province = SimpleNamespace(origin="https://example.invalid",
                                   browser={}, policy=SimpleNamespace(request_timeout_seconds=1))
        navigation = JilinNavigation(page, province, gate)
        return navigation, page, gate

    async def test_failed_leaf_click_records_reason_and_urls(self):
        navigation, page, gate = self.navigation(
            {"count": 1, "clicked": False, "click_reason": "target_not_visible"})
        with self.assertRaises(Fault) as caught:
            await navigation._leaf({"dataset": "JL-FIXTURE", "path": ["目录", "报表"]}, {"path": "/data"})
        self.assertEqual((caught.exception.code, caught.exception.unsent), (LEAF_QUERY_MISSING, True))
        event, = [item for item in gate.events if item["event"] == "jilin_comprehensive_leaf_click"]
        self.assertEqual((event["path"], event["menu_id"], event["selected"], event["clicked"],
                          event["click_reason"]),
                         (["目录", "报表"], "leaf-1", True, False, "target_not_visible"))
        self.assertEqual((event["before_frame_url"], event["after_frame_url"]), (page.url, page.url))
        self.assertGreaterEqual(event["elapsed_seconds"], 0)

    async def test_successful_leaf_click_records_success_without_reason(self):
        navigation, page, gate = self.navigation({"count": 1, "clicked": True})
        await navigation._leaf({"dataset": "JL-FIXTURE", "path": ["目录", "报表"]}, {"path": "/data"})
        event, = [item for item in gate.events if item["event"] == "jilin_comprehensive_leaf_click"]
        self.assertEqual((event["clicked"], event["click_reason"], event["before_frame_url"],
                          event["after_frame_url"]), (True, None, page.url, page.url))
        self.assertEqual(gate.click_result, (True, None))
        self.assertEqual(page.actions[-2:], ["prepare-click", "click-only"])
