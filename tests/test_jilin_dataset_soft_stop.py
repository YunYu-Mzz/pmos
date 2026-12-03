"""Exercise the production accept loop with two synthetic reports and no live browser."""
import asyncio
from contextlib import asynccontextmanager, closing, nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import production
from pmos.archive import Archive
from pmos.browser.inspection import SIGNALS_JS
from pmos.browser.jilin_navigation import COMPREHENSIVE, JilinNavigation
from pmos.browser.transport import _CHECK_JS, _COMPONENT_JS
from pmos.ledger import Ledger
from pmos.state import StateStore
from observation_helpers import Clock, Page, Request, Response, Route
from sampling_helpers import DECODER, profile
from test_production import TRIAL, approve, sample, set_production


FIRST, NEXT = "fixture", "outside"
TARGET = "/px-settlement-infpubquery/ipDisclosureApply/getData"
COMPANION = "/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType"
TOKEN = "/px-common-authcenter/sso/token"
OUTSIDE_SCOPE = "sampling_request_outside_scope"
BINDER = "async args => true"


class JilinDatasetSoftStopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.province, plan = profile(self.root, pages=(1,))
        # A separate historical sample seeds the handoff without consuming either formal task.
        historical = self.province.datasets()[FIRST]
        historical.id = "historical"
        historical.save(self.province.datasets_dir / "historical.json")
        tasks = json.loads(plan.read_bytes())
        tasks["tasks"][0]["dataset"] = historical.id
        plan.write_text(json.dumps(tasks))
        self.assertTrue((await sample(self.province, plan, self.root))["completed_all"])
        self.province.policy = replace(self.province.policy, response_interval_seconds=0.2)
        set_production(self.province)
        scripts = self.province.directory / "scripts"
        scripts.mkdir()
        (scripts / "jilin_bind_query.js").write_text(BINDER)
        specs = self.province.datasets()
        for dataset in (FIRST, NEXT):
            spec = specs[dataset]
            spec.status = "enabled"
            spec.period = {"kind": "snapshot"}
            spec.source["menu_path"] = ["综合查询", "合成栏目", dataset]
            spec.request.update(path=TARGET, frame=COMPREHENSIVE, call="__pmosJilinQuery",
                                match={"__pmosJilinDataset": dataset},
                                match_request_body={"data.menuId": dataset, "pageInfo.pageNum": 1},
                                prepare=[{"script": "jilin_bind_query", "args": {
                                    "dataset": dataset, "component": "SyntheticSnapshot", "periodKind": "snapshot"}}])
            spec.save()

        env = patch.dict(os.environ, PMOS_DATA=str(self.root / "production"))
        env.start()
        self.addCleanup(env.stop)
        self.instance = self.province.instance()
        self.page = Page()
        self.page.url = self.province.origin + COMPREHENSIVE
        self.page.main_frame = self.page.page = self.page
        self.page.is_detached = self.page.is_closed = lambda: False
        self.page.wait_for_function = AsyncMock(return_value=SimpleNamespace(dispose=AsyncMock()))
        self.driver = SimpleNamespace(stop=AsyncMock())
        self.attach = AsyncMock(return_value=(self.driver, self.page))
        self.calls, self.route_tasks = [], []

    def route(self, dataset, *, path=TARGET, status=200, business_status=0):
        answer = Response(status=status, payload={"status": business_status, "data": {
            "records": [{"value": 7}], "current": 1, "size": 1, "total": 1}})
        answer.headers = {"content-type": "application/json"}
        body = {"data": {"menuId": dataset}, "pageInfo": {"pageNum": 1, "pageSize": 1}}
        request = Request(self.province.origin + path, body=body, response=answer)
        request.post_data_json = body
        request.frame = self.page
        return Route(request)

    async def run_accept(self, *, overlap=False, status=200, business_status=0, unfinished=False, late_notice=None):
        self.budget = 2 if overlap else 10
        approve(self.province, self.root, self.budget, datasets=f"{FIRST},{NEXT}")
        self.state = StateStore(self.instance / "state")
        self.archive = Archive(self.instance / "original", self.province.id)
        with closing(Ledger(self.instance / "ledger.sqlite3")) as ledger:
            handoff = ledger.handoff()
        self.first = self.route(FIRST, status=status, business_status=business_status)
        if unfinished:
            answer = self.first.request.answer
            # The real read path reaches finish() after successfully receiving HTTP 200 headers.
            answer.finished = AsyncMock(side_effect=TimeoutError)
            answer.body = AsyncMock(wraps=answer.body)
        self.duplicate = self.route(FIRST)
        self.next = self.route(NEXT)
        self.companion = self.route(FIRST, path=COMPANION)
        at_spacing = asyncio.Event()
        clock = Clock()
        evaluate = self.page.evaluate
        cancel = production._cancel
        alarm_checked = False
        trailing_cancellations = 0

        def token_response(status):
            request = Request(self.province.origin + TOKEN, response=Response(status=status))
            request.frame = self.page
            return request.answer

        if late_notice:
            token = token_response(200)

            async def finish_token():
                await asyncio.sleep(0)
                if late_notice == "denied":
                    # Protection arrives while the first background notice is being drained.
                    self.page.context.emit("response", token_response(401))

            token.finished = finish_token

        def emit_background_notice():
            self.page.context.emit("response", token)
            self.pending_notice = (len(self.gate._tasks), len(self.gate._background_notices))

        async def cancel_fixture(task):
            nonlocal trailing_cancellations
            await cancel(task)
            if alarm_checked:
                trailing_cancellations += 1
                # The operation, gate stop, and user stop watchers have all settled.
                if trailing_cancellations == 3:
                    emit_background_notice()

        async def wait_at_spacing(delay):
            if not at_spacing.is_set():
                self.spacing_delay = delay
                at_spacing.set()
                # The duplicate arrives before this reserved pacing slot may dispatch.
                await asyncio.Future()
            else:
                await clock.sleep(delay)

        @asynccontextmanager
        async def browser_guard(page, gate):
            self.gate = gate
            if overlap:
                gate.clock, gate.sleep = clock, wait_at_spacing
            yield

        async def select_frame(navigation, request):
            if overlap and request["_jilin_navigation"]["dataset"] == FIRST:
                async with navigation.gate.navigation("leaf", request):
                    await self.page.context.handler(self.companion)
            return self.page

        async def evaluate_fixture(script, argument=None):
            nonlocal alarm_checked
            if script == SIGNALS_JS and late_notice and not alarm_checked and self.gate.reason == OUTSIDE_SCOPE:
                alarm_checked = True
                self.at_protection_check = (self.gate.inflight, len(self.gate._handlers), len(self.gate._tasks))
                if late_notice != "cancel":
                    emit_background_notice()
            if script in (BINDER, _CHECK_JS):
                return True
            if script != _COMPONENT_JS:
                return await evaluate(script, argument)
            dataset = argument["match"]["__pmosJilinDataset"]
            self.calls.append(dataset)
            if dataset == FIRST and overlap:
                first_handler = asyncio.create_task(self.page.context.handler(self.first))
                self.route_tasks.append(first_handler)
                await at_spacing.wait()
                self.before_overlap = (self.gate.target is self.first.request, self.gate.target_sent,
                                       self.first.continue_calls)
                await self.page.context.handler(self.duplicate)
                await asyncio.shield(first_handler)
            else:
                if dataset == NEXT:
                    self.hold_at_next = self.state.read("dataset_holds", {}).get(FIRST)
                    self.stops_at_next = self.driver.stop.await_count
                route = self.first if dataset == FIRST else self.next
                await self.page.context.handler(route)
            return True

        self.page.evaluate = evaluate_fixture
        cancel_hook = patch.object(production, "_cancel", cancel_fixture) if late_notice == "cancel" else nullcontext()
        with patch.object(JilinNavigation, "ensure_frame", select_frame), cancel_hook:
            try:
                self.result = await asyncio.wait_for(production.accept(
                    self.province, handoff, attach=self.attach, stopped=asyncio.Event(), decoder=DECODER,
                    browser_guard=browser_guard), timeout=6)
            finally:
                await asyncio.gather(*self.route_tasks)
        self.attach.assert_awaited_once_with(self.province)
        self.driver.stop.assert_awaited_once()
        with closing(Ledger(self.instance / "ledger.sqlite3")) as ledger:
            self.rows = [tuple(row) for row in ledger.db.execute(
                "SELECT a.dataset,r.sequence,r.charged,r.outcome,r.http_status,r.reason,r.run "
                "FROM production_requests r JOIN attempts a ON a.id=r.attempt_id "
                "WHERE r.path=? ORDER BY r.sequence", (TARGET,))]
            self.task_status = {name: ledger.task(name, TRIAL)["status"] for name in (FIRST, NEXT)}
            self.assertEqual(production.pending_requests(ledger), 0)
        self.events = [json.loads(line) for line in self.gate.log.path.read_text().splitlines()]

    def resumed_events(self):
        return [event for event in self.events if event["event"] == "production_jilin_dataset_gate_resumed"]

    async def test_unsent_overlap_holds_one_report_and_accept_saves_the_next_in_same_session(self):
        await self.run_accept(overlap=True)
        self.assert_overlap_resumed()

    def assert_overlap_resumed(self):
        self.assertEqual(self.calls, [FIRST, NEXT])
        self.assertAlmostEqual(self.spacing_delay, 0.2)
        self.assertEqual(self.before_overlap, (True, False, 0))
        self.assertEqual((self.first.continue_calls, self.duplicate.continue_calls), (0, 0))
        self.assertEqual(self.stops_at_next, 0)
        self.assertEqual((self.hold_at_next["status"], self.hold_at_next["reason"], self.hold_at_next.get("until")),
                         ("paused", "unsent:" + OUTSIDE_SCOPE, None))
        self.assertEqual(self.task_status, {FIRST: "pending", NEXT: "saved"})
        self.assertEqual(self.archive.records(FIRST), [])
        saved, = self.archive.records(NEXT)
        self.assertTrue(self.archive.verify(saved))
        self.assertIsNone(self.result["block"])
        self.assertEqual(self.result["attempts"], 2)  # The companion and the next report.
        resumed, = self.resumed_events()
        self.assertEqual((resumed["dataset"], resumed["reason"]), (FIRST, OUTSIDE_SCOPE))
        self.assertEqual(self.rows, [
            (FIRST, 2, 0, "not_sent", None, OUTSIDE_SCOPE, resumed["run"]),
            (FIRST, 3, 0, "not_sent", None, OUTSIDE_SCOPE, resumed["run"]),
            (NEXT, 4, 1, "finished", 200, None, resumed["run"]),
        ])

    def assert_background_drained_before_resume(self):
        self.assertEqual(self.at_protection_check, (0, 0, 0))
        self.assertEqual(self.pending_notice, (1, 1))
        response, = [(i, event) for i, event in enumerate(self.events)
                     if event["event"] == "response" and event.get("path") == TOKEN]
        resumed, = self.resumed_events()
        self.assertEqual((response[1]["category"], response[1]["outcome"], response[1]["http_status"]),
                         ("background", "finished", 200))
        self.assertLess(response[0], self.events.index(resumed))

    async def test_background_notice_enqueued_by_protection_check_is_drained_before_resuming(self):
        await self.run_accept(overlap=True, late_notice="alarm")
        self.assert_overlap_resumed()
        self.assert_background_drained_before_resume()

    async def test_background_notice_enqueued_during_final_watcher_cancellation_is_drained_before_resuming(self):
        await self.run_accept(overlap=True, late_notice="cancel")
        self.assert_overlap_resumed()
        self.assert_background_drained_before_resume()

    async def test_auth_failure_while_draining_background_notice_prevents_resume(self):
        await self.run_accept(overlap=True, late_notice="denied")
        self.assertEqual(self.at_protection_check, (0, 0, 0))
        self.assertEqual(self.pending_notice, (1, 1))
        self.assertEqual(self.calls, [FIRST])
        self.assertEqual(self.task_status, {FIRST: "pending", NEXT: "pending"})
        self.assertEqual((self.first.continue_calls, self.duplicate.continue_calls, self.next.continue_calls), (0, 0, 0))
        self.assertEqual(self.result["attempts"], 1)
        self.assertEqual(self.archive.records(), [])
        self.assertEqual(self.resumed_events(), [])
        block = self.state.blocked()
        self.assertEqual((block["reason"], block["category"], block["keepalive_allowed"]),
                         ("observation_http_401", "auth", False))
        self.assertEqual([entry[:6] for entry in self.rows], [
            (FIRST, 2, 0, "not_sent", None, OUTSIDE_SCOPE),
            (FIRST, 3, 0, "not_sent", None, OUTSIDE_SCOPE),
        ])

    def assert_stopped(self, *, status, reason, block_category, outcome="stopped"):
        self.assertEqual(self.calls, [FIRST])
        self.assertEqual((self.first.continue_calls, self.next.continue_calls), (1, 0))
        self.assertEqual(self.rows, [(FIRST, 1, 1, outcome, status, reason, self.gate.log.run)])
        self.assertEqual(self.result["attempts"], 1)
        self.assertLess(self.result["attempts"], self.budget)
        self.assertEqual(self.task_status[NEXT], "pending")
        self.assertEqual(self.archive.records(), [])
        self.assertEqual(self.resumed_events(), [])
        if block_category:
            block = self.state.blocked()
            self.assertEqual((block["reason"], block["category"], block["keepalive_allowed"]),
                             (reason, block_category, False))
        else:
            self.assertIsNone(self.state.blocked())
            self.assertEqual(self.result["status"]["phase"], reason)

    async def test_http_401_keeps_auth_block_and_does_not_advance(self):
        await self.run_accept(status=401)
        self.assert_stopped(status=401, reason="observation_http_401", block_category="auth")

    async def test_http_403_keeps_permission_block_and_does_not_advance(self):
        await self.run_accept(status=403)
        self.assert_stopped(status=403, reason="observation_http_403", block_category="permission")

    async def test_http_412_keeps_block_and_does_not_advance(self):
        await self.run_accept(status=412)
        self.assert_stopped(status=412, reason="observation_http_412", block_category="unknown")

    async def test_http_429_keeps_rate_limit_block_and_does_not_advance(self):
        await self.run_accept(status=429)
        self.assert_stopped(status=429, reason="observation_http_429", block_category="rate_limit")

    async def test_unknown_business_code_stops_even_without_persistent_block(self):
        await self.run_accept(business_status=987654)
        self.assert_stopped(status=200, reason="observation_unexpected_business_status", block_category=None)

    async def test_http_200_with_unfinished_body_keeps_unknown_block_and_does_not_advance(self):
        await self.run_accept(unfinished=True)
        self.assert_stopped(status=200, reason="observation_unknown_request", block_category="unknown", outcome="unknown")
        answer = self.first.request.answer
        answer.finished.assert_awaited_once()
        answer.body.assert_not_awaited()
