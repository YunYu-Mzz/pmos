"""Exercise Jilin in-place retries with synthetic browser events and durable accounting."""

import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from observation_helpers import Page, Request, Response, Route
from pmos import production
from pmos.browser.jilin_navigation import JilinNavigation, PORTAL
from pmos.engine import collection_page_scope
from pmos.faults import Fault
from pmos.production_accounting import ProductionLog
from pmos.production_jilin_list_retry import DELAY, LIST_QUERY, UNKNOWN_REQUEST, open_checkpoint, recorded
from pmos.production_jilin_review import list_timeout_counts
from pmos.production_jilin_unknown_evidence import GUARD_UNKNOWN
from test_jilin_production_review import JilinReviewFixture, PERIOD
from test_production import ACCOUNT
from test_production_recheck import period_decoder


class JilinInPlaceRetryTests(JilinReviewFixture, IsolatedAsyncioTestCase):
    def setup_attempt(self, outcomes, *, path=LIST_QUERY, threshold=None, drift=False):
        spec = self.spec
        spec.scopes = []
        self.scope = ""
        spec.request.update(path=path, method="POST", call="__pmosJilinQuery", frame="/report/#/fixture",
                            args=["{date}", 1, 10], match_request_body={"date": "{date}", "page": 1, "size": 10},
                            prepare=[{"script": "jilin_bind_query", "args": {"dataset": spec.id, "route": "/fixture",
                                      "periodKind": "day", "dateInputCount": 1, "preparePeriod": "{date}",
                                      "preparePageSize": 10}}])
        spec.request["pagination"].update(page_size=10, page="args.1")
        spec.source["menu_path"] = ["合成报表", "合成列表"]
        scripts = self.spec_path.parent.parent / "scripts"
        scripts.mkdir(exist_ok=True)
        (scripts / "jilin_bind_query.js").write_text("() => true")
        spec.save(self.spec_path)
        self.prepare_ledger()
        from pmos.province import Province

        engine = self.engine = production.ProductionEngine(Province.load("jilin"), ACCOUNT,
                                                           SimpleNamespace(decode=period_decoder), clock=lambda: self.time)
        self.addCleanup(engine.release)
        engine.state.set_control(collect=True)
        page = self.page = Page()
        page.url = engine.province.origin + PORTAL
        page.on, page.remove_listener = page.context.on, page.context.remove_listener
        page.main_frame = page
        frame = SimpleNamespace(url=engine.province.origin + "/report/#/fixture", page=page, is_detached=lambda: False)
        gate = self.gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, "in-place-fixture"),
                                                      asyncio.Event(), dataset_paths={path}, background_paths=(), telemetry_paths=())
        gate.clock = lambda: self.time
        nav = self.navigation = JilinNavigation(page, engine.province, gate)
        self.sends = []
        self.actions = []
        self.threshold = threshold

        async def send(request):
            outcome = outcomes[len(self.sends)]
            business = 401 if outcome == "business_401" else 5030 if outcome == "rate" else 200
            status = outcome if isinstance(outcome, int) else 200
            response = Response(status=status, payload={"status": business,
                "data": {"current": 1, "size": 10, "total": 1, "records": [{"value": 1}]}})
            response.headers = {"content-type": "application/json"}
            request = Request(engine.province.origin + path, body={"date": PERIOD, "page": 1, "size": 10}, response=response)
            request.post_data_json = {"date": PERIOD, "page": 1, "size": 10}
            request.frame = frame
            request.failure = None
            if outcome in ("failed", "deadline", "unconfirmed"):
                async def terminal():
                    request.failure = "net::ERR_EMPTY_RESPONSE"
                    if outcome != "unconfirmed":
                        page.context.emit("requestfailed", request)
                    if outcome == "deadline":
                        raise TimeoutError()
                    return None
                request.response = terminal
            elif isinstance(outcome, str) and outcome.startswith("aborted"):
                async def page_abort():
                    self.time += 12 if outcome == "aborted_short" else 60
                    if outcome == "aborted_detached":
                        page.context.emit("framedetached", frame)
                    elif outcome == "aborted_navigated":
                        page.context.emit("framenavigated", frame)
                    elif outcome == "aborted_cancelled":
                        gate.user_stop.set()
                    elif outcome == "aborted_drain":
                        gate._drained.add(asyncio.current_task())
                    request.failure = "net::ERR_ABORTED"
                    page.context.emit("requestfailed", request)
                    return None

                request.response = page_abort
            elif outcome == "after_headers":
                async def interrupted():
                    raise TimeoutError()
                response.finished = interrupted
            route = Route(request, before=lambda: self.sends.append(self.time))
            await page.context.handler(route)

        async def invoke(request):
            self.actions.append("initial")
            nav._prepared_frame = frame
            gate.expect(frame, request)
            await send(request)

        async def evaluate(script, args):
            self.actions.append("native_retry")
            self.assertEqual(args["paginationRetry"]["page"], 1)
            await send(gate.operation[1])
            return True

        frame.evaluate = evaluate
        nav._frame = AsyncMock(return_value=frame)
        nav._selected = AsyncMock(return_value=True)
        native = SimpleNamespace(invoke=invoke, scripts={"jilin_bind_query": "fixture"})
        engine.transport = production.ProductionTransport(native, gate, nav)
        original_wait = asyncio.wait_for

        async def wait(awaitable, timeout):
            if timeout == DELAY:
                awaitable.close()
                self.time += timeout + 0.01
                if drift:
                    frame.url += "?new-document"
                raise TimeoutError()
            return await original_wait(awaitable, timeout=timeout)

        self.wait_patch = patch("pmos.production.asyncio.wait_for", side_effect=wait)
        self.alarm_patch = patch("pmos.production._alarm", new_callable=AsyncMock)
        self.nav_alarm_patch = patch("pmos.browser.jilin_navigation._alarm", new_callable=AsyncMock)

    async def collect(self):
        from pmos import paging

        spec = self.spec
        identity = self.engine.task_identity(spec, PERIOD, "", page=1)
        request = paging.apply(spec.build(PERIOD), spec.request["pagination"], 1)
        with self.wait_patch, self.alarm_patch, self.nav_alarm_patch:
            async with self.gate:
                if self.threshold is not None:
                    with patch("pmos.production_jilin_review.list_timeout_counts", return_value=self.threshold):
                        return await self.engine.request("collect", request, spec.response, dataset=spec.id, period=PERIOD,
                                                         scope=collection_page_scope("", 1), identity=identity)
                return await self.engine.request("collect", request, spec.response, dataset=spec.id, period=PERIOD,
                                                 scope=collection_page_scope("", 1), identity=identity)

    def wire(self):
        return [tuple(row) for row in self.engine.ledger.db.execute(
            "SELECT charged,outcome,http_status FROM production_requests WHERE run=? ORDER BY sequence", (self.gate.log.run,))]

    async def test_failure_then_success_keeps_unknown_charge_and_same_identity(self):
        self.setup_attempt(["failed", "success"])
        await self.collect()
        self.assertEqual(self.actions, ["initial", "native_retry"])
        self.assertGreaterEqual(self.sends[1] - self.sends[0], DELAY)
        self.assertEqual(self.wire(), [(1, "unknown", None), (1, "finished", 200)])
        db = self.engine.ledger.db
        rows = db.execute("SELECT id,outcome FROM attempts ORDER BY id").fetchall()
        self.assertEqual([row["outcome"] for row in rows], ["unknown", "success"])
        self.assertEqual(recorded(db, rows[0]["id"]), ("in-place-fixture", 1, rows[0]["id"]))
        self.assertFalse(open_checkpoint(db))
        self.assertTrue(self.gate._cleanup_is_settled())
        self.assertIsNone(self.engine.state.blocked())
        original = db.execute("SELECT * FROM production_requests WHERE sequence=1").fetchone()
        self.assertEqual(list_timeout_counts(self.engine.ledger, self.engine.instance, original,
                                             as_of=self.time + 1),
                         {"last_hour": 0, "today": 0, "failed_today": 0, "rescued_today": 1})

    async def test_browser_terminated_deadline_then_second_failure_blocks_without_third_send(self):
        self.setup_attempt(["deadline", "failed"])
        with self.assertRaisesRegex(Fault, UNKNOWN_REQUEST):
            await self.collect()
        self.assertEqual(self.actions, ["initial", "native_retry"])
        self.assertEqual(self.wire(), [(1, "unknown", None), (1, "unknown", None)])
        self.assertEqual(self.engine.state.blocked()["reason"], UNKNOWN_REQUEST)
        target = self.engine.ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence DESC LIMIT 1").fetchone()
        self.assertEqual(list_timeout_counts(self.engine.ledger, self.engine.instance, target),
                         {"last_hour": 1, "today": 1, "failed_today": 1, "rescued_today": 0})

    async def test_page_timeout_abort_retries_and_records_reason(self):
        self.setup_attempt(["aborted", "success"])
        await self.collect()
        self.assertEqual(self.actions, ["initial", "native_retry"])
        self.assertGreaterEqual(self.sends[1] - self.sends[0], 60 + DELAY)
        evidence = self.engine.instance / "evidence/production_requests.jsonl"
        events = [json.loads(line) for line in evidence.read_text().splitlines()]
        self.assertEqual([event.get("retry_reason") for event in events if event.get("outcome") == "unknown"],
                         ["page_timeout_aborted"])

    async def test_previous_guard_deadline_does_not_break_retry_counting_with_a_sqlite_row(self):
        self.setup_attempt(["aborted", "success"])
        ledger = self.engine.ledger
        prior = ledger.begin("collect", self.spec.id, "2026-01-18", "p0065")
        log = ProductionLog(ledger, "guard-history-fixture")
        log.attempt = prior
        log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": LIST_QUERY})
        self.time += 120
        log.append({"event": "business_response", "sequence": 1, "outcome": "unknown", "http_status": 200,
                    "reason": GUARD_UNKNOWN, "source": "page_guard", "stage": "finish", "failure": "deadline",
                    "headers_received": True, "finish_confirmed": False, "response_complete": False})
        ledger.finish(prior, "unknown", reason=GUARD_UNKNOWN)
        self.time += 1

        await self.collect()

        self.assertEqual(self.actions, ["initial", "native_retry"])
        self.assertGreaterEqual(self.sends[1] - self.sends[0], 60 + DELAY)
        self.assertEqual(self.wire(), [(1, "unknown", None), (1, "finished", 200)])
        self.assertFalse(open_checkpoint(ledger.db))
        self.assertIsNone(self.engine.state.blocked())
        target = ledger.db.execute("SELECT * FROM production_requests WHERE run=? AND sequence=1",
                                   (self.gate.log.run,)).fetchone()
        counts = list_timeout_counts(ledger, self.engine.instance, target, as_of=self.time + 1)
        self.assertEqual(counts, {"last_hour": 1, "today": 1, "failed_today": 0,
                                  "rescued_today": 1, "guard_last_hour": 1})

    async def check_abort_refused(self, outcome):
        self.setup_attempt([outcome])
        with self.assertRaises(Fault):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])

    async def test_short_abort_never_retries(self):
        await self.check_abort_refused("aborted_short")

    async def test_detached_frame_abort_never_retries(self):
        await self.check_abort_refused("aborted_detached")

    async def test_navigated_frame_abort_never_retries(self):
        await self.check_abort_refused("aborted_navigated")

    async def test_user_cancelled_abort_never_retries(self):
        await self.check_abort_refused("aborted_cancelled")

    async def test_drained_abort_never_retries(self):
        await self.check_abort_refused("aborted_drain")

    async def test_threshold_prevents_second_send(self):
        self.setup_attempt(["failed"], threshold={"last_hour": 3, "today": 3, "failed_today": 3})
        with self.assertRaisesRegex(Fault, UNKNOWN_REQUEST):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])
        self.assertEqual(self.wire(), [(1, "unknown", None)])
        self.assertEqual(self.engine.state.blocked()["reason"], UNKNOWN_REQUEST)

    async def test_429_never_retries(self):
        self.setup_attempt([429])
        with self.assertRaisesRegex(Fault, "observation_http_429"):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])
        self.assertEqual(self.wire(), [(1, "stopped", 429)])

    async def test_business_401_never_retries(self):
        self.setup_attempt(["business_401"])
        with self.assertRaisesRegex(Fault, "observation_business_unauthenticated"):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])

    async def test_non_list_query_never_retries(self):
        self.setup_attempt(["failed"], path="/fixture/not-list")
        with self.assertRaises(Fault):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])
        self.assertEqual(len(self.sends), 1)

    async def test_response_headers_prevent_retry(self):
        self.setup_attempt(["after_headers"])
        with self.assertRaisesRegex(Fault, UNKNOWN_REQUEST):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])
        self.assertEqual(self.wire(), [(1, "unknown", 200)])

    async def test_no_browser_terminal_event_prevents_retry(self):
        self.setup_attempt(["unconfirmed"])
        with self.assertRaisesRegex(Fault, UNKNOWN_REQUEST):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])

    async def test_view_drift_blocks_without_click_or_second_send(self):
        self.setup_attempt(["failed"], drift=True)
        with self.assertRaises(Fault):
            await self.collect()
        self.assertEqual(self.actions, ["initial"])
        self.assertEqual(self.wire(), [(1, "unknown", None)])
        self.assertEqual(self.engine.state.blocked()["reason"], UNKNOWN_REQUEST)
