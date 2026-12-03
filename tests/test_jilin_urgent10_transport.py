"""Synthetic Jilin production routing and stopped-response evidence."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos import production
from pmos import production_jilin_service_unavailable as service_unavailable
from pmos.archive import ArchiveError
from pmos.browser.jilin_navigation import PORTAL
from pmos.browser.transport import ObserveGate
from pmos.faults import Fault
from pmos.production_accounting import ProductionLog
from observation_helpers import Clock, Page, Request, Response, Route
from sampling_helpers import DECODER, profile
from test_production import ACCOUNT, TRIAL, approve, sample, set_production


TICKET_MENU = "/px-gateway/GatewayConfig/getMenuListByTicket"
OPTIONAL_COMPANIONS = (
    "/px-service-imembershare/configRegister/queryConfigByCode",
    "/px-service-omemberregister/getApplication/queryMarketId",
)
TARGET = "/sample-data"
COMPANION = "/synthetic-companion"
STOP = "observation_unexpected_business_status"


class JilinStoppedTargetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.province, plan = profile(root, pages=(2,))
        self.assertTrue((await sample(self.province, plan, root))["completed_all"])
        set_production(self.province)
        self.spec = self.province.datasets()["fixture"]
        self.spec.source["menu_path"] = ["合成披露", "合成报表"]
        self.spec.request.update(frame="/report/#/fixture", match_request_body={"date": "{date}", "page": 1},
                                 prepare=[{"script": "jilin_bind_query", "args": {"dataset": "fixture"}}])
        self.spec.save()
        scripts = self.province.directory / "scripts"
        scripts.mkdir()
        (scripts / "jilin_bind_query.js").write_text("() => {}")

        env = patch.dict(os.environ, PMOS_DATA=str(root / "production"))
        env.start()
        self.addCleanup(env.stop)
        approve(self.province, root, 20)
        self.engine = production.ProductionEngine(self.province, ACCOUNT, DECODER)
        self.addCleanup(self.engine.release)
        self.engine.seed()
        self.page = Page()
        self.page.url = self.province.origin + PORTAL
        self.page.main_frame = self.page.page = self.page
        self.page.is_detached = self.page.is_closed = lambda: False
        self.frame = self.frame_at(self.spec.request["frame"])
        self.sibling = self.frame_at("/sibling/#/menu")
        self.gate = production.ProductionGate(self.page, self.engine, ProductionLog(self.engine.ledger, "urgent10-fixture"),
                                              asyncio.Event(), dataset_paths={TARGET}, background_paths=(), telemetry_paths=())

    def frame_at(self, path, page=None):
        return SimpleNamespace(url=self.province.origin + path, page=self.page if page is None else page,
                               is_detached=lambda: False)

    def route(self, path, *, frame=None, body=None, method="POST", status=200, code=0,
              page=1, unfinished=False, resource_type="xhr"):
        payload = {"status": code, "data": {"current": page, "size": 1, "records": [{"value": page}], "total": 2}}
        response = Response(status=status, payload=payload, error="fixture unfinished" if unfinished else None)
        response.headers = {"content-type": "application/json"}
        request = Request(self.province.origin + path, method=method, resource_type=resource_type, body=body, response=response)
        request.post_data_json = body
        request.frame = self.frame if frame is None else frame
        return Route(request)

    async def collect(self, *, cold=None, target=None, late=None, external=None, after_stop=None, cold_stage="leaf",
                      navigation_dataset=None):
        handler = None
        spawned = []

        async def invoke(request):
            if cold:
                navigation = request if navigation_dataset is None else {
                    **request, "_jilin_navigation": {**request["_jilin_navigation"], "dataset": navigation_dataset}}
                async with self.gate.navigation(cold_stage, navigation):
                    await handler(cold)
            self.gate.expect(self.frame, request)
            if target is None or self.gate.closed:
                return
            if late:
                original_body = target.request.answer.body

                async def target_body():
                    # The new route appears when the page receives the target;
                    # the gate still serializes it behind the target receipt.
                    spawned.append(asyncio.create_task(handler(late)))
                    return await original_body()

                target.request.answer.body = target_body
                if external:
                    late.before = lambda: self.page.context.emit("response", external.request.answer)
            await handler(target)

        self.engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), self.gate)
        async with self.gate:
            handler = self.page.context.handler
            try:
                return await self.engine.collect(self.spec, TRIAL)
            finally:
                if spawned:
                    await asyncio.gather(*spawned)
                if after_stop:
                    await handler(after_stop)

    def facts(self):
        return [tuple(row) for row in self.engine.ledger.db.execute(
            "SELECT path,charged,outcome,reason FROM production_requests ORDER BY sequence")]

    def evidence(self, event):
        return [record for line in self.gate.log.path.read_text().splitlines()
                if (record := json.loads(line))["event"] == event]

    def target(self, **kwargs):
        return self.route(TARGET, body=kwargs.pop("body", {"date": TRIAL, "page": 1}), **kwargs)

    async def test_answered_5030_is_charged_quarantined_and_rechecked_after_sixty_seconds(self):
        clock = Clock()
        clock.now = self.engine.clock()
        self.engine.clock = self.engine.ledger.clock = self.gate.clock = clock
        failed, successful = self.target(), self.target()
        failed.request.answer.payload = '{"status":5030,"message":"服务暂不可用，请稍后再试"}'.encode()
        routes = iter((failed, successful))

        async def invoke(request):
            self.gate.expect(self.frame, request)
            await self.gate.handle(next(routes))

        self.engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), self.gate)
        async with self.gate:
            with self.assertRaisesRegex(Fault, "^site_service_unavailable$"):
                await self.engine.collect(self.spec, TRIAL)
            self.assertFalse(self.gate.closed)
            self.assertIsNone(self.engine.state.blocked())
            self.assertEqual(self.facts(), [(TARGET, 1, "failed", "site_service_unavailable")])
            attempt = self.engine.ledger.last_attempt("collect")
            self.assertEqual((attempt["outcome"], attempt["http_status"], attempt["business_status"]), ("failed", 200, "5030"))
            stored = list(self.engine.quarantine.records(self.spec.id))
            self.assertEqual([record["sha256"] for record in stored],
                             [hashlib.sha256(failed.request.answer.payload).hexdigest()])
            self.assertEqual(self.evidence("business_response")[0]["message"], "服务暂不可用，请稍后再试")
            clock.now += 59
            self.assertEqual(service_unavailable.wait(self.engine), 1)
            self.assertEqual(successful.continue_calls, 0)
            clock.now += 1
            self.assertIsNone(service_unavailable.wait(self.engine))
            task, _ = self.engine._next_sendable([self.spec])
            self.assertEqual((task["dataset"], task["period"], task["scope"]), (self.spec.id, TRIAL, ""))
            saved = await self.engine.collect(self.spec, TRIAL)
            self.assertEqual(saved.outcome.result, "saved")
            self.assertEqual(successful.continue_calls, 1)
            self.assertEqual(self.engine.state.read(service_unavailable.DEFERRED_TASKS), [])

    async def test_five_answered_5030_failures_start_persisted_business_cooldown(self):
        clock = Clock()
        clock.now = self.engine.clock()
        self.engine.clock = self.engine.ledger.clock = clock
        log = self.gate.log
        self.engine.state.set_control(collect=True)
        for sequence in range(1, 6):
            attempt = self.engine.ledger.begin("collect", self.spec.id, TRIAL, "p0001")
            log.attempt = attempt
            log.append({"event": "business_request", "sequence": sequence, "method": "POST", "path": TARGET})
            log.append({"event": "business_response", "sequence": sequence, "outcome": "failed", "http_status": 200,
                        "reason": "site_service_unavailable", "message": "服务暂不可用"})
            self.engine.ledger.finish(attempt, "failed", http_status=200, business_status="5030",
                                      reason="site_service_unavailable")
            if sequence < 5:
                self.assertEqual(service_unavailable.wait(self.engine), 30)
                clock.now += 60
                self.assertIsNone(service_unavailable.wait(self.engine))
        self.assertEqual(await self.engine.tick(), 30)
        self.assertEqual(self.engine.state.read(service_unavailable.COOLDOWN_STATE)["until"], clock.now + 600)
        self.assertIsNone(self.engine.state.blocked())
        clock.now += 599
        self.assertEqual(await self.engine.tick(), 1)
        clock.now += 1
        self.assertIsNone(service_unavailable.wait(self.engine))

    def test_second_answered_failure_yields_to_another_task_and_keeps_page_cursor(self):
        clock = Clock()
        clock.now = self.engine.clock()
        self.engine.clock = clock
        key = (self.spec.id, TRIAL, "")
        cursor = {"dataset": self.spec.id, "period": TRIAL, "scope": "", "page": 2,
                  "pages": [{"page": 1, "sha256": "e" * 64, "records": 1}], "records": 1}
        self.engine.state.write("page_cursor", cursor)
        reason = "site_service_unavailable"
        service_unavailable.defer_task(self.engine, key, Fault(reason, "site_data", detail={"attempt": 12}))
        self.assertEqual(self.engine.state.read("page_cursor"), cursor)
        clock.now += 60
        service_unavailable.defer_task(self.engine, key, Fault(reason, "site_data", detail={"attempt": 13}))
        self.assertIsNone(self.engine.state.read("page_cursor"))
        self.assertIsNone(service_unavailable.wait(self.engine))
        other = SimpleNamespace(id="another")
        def select(eligible):
            self.assertEqual(eligible, [other])
            return {"dataset": other.id, "period": TRIAL, "scope": ""}, set()

        task, _ = service_unavailable.next_task(self.engine, [self.spec, other], select)
        self.assertEqual(task["dataset"], other.id)
        clock.now += 60
        task, _ = service_unavailable.next_task(self.engine, [self.spec, other], select)
        self.assertEqual(task["dataset"], self.spec.id)
        self.assertEqual(self.engine.state.read("page_cursor"), cursor)

    async def test_jilin_list_uses_separate_headers_and_body_deadlines(self):
        for header_delay, finish_delay, status, expected in (
                (89, 119, 200, ("finished", "classify", None)),
                (90, 0, 200, ("unknown", "response", "observation_unknown_request")),
                (89, 120, 200, ("unknown", "finish", "observation_unknown_request")),
                (2, 100, 429, ("unknown", "finish", "observation_http_429"))):
            with self.subTest(header_delay=header_delay, finish_delay=finish_delay, status=status):
                clock = Clock()
                gate = production.ProductionGate(self.page, self.engine, self.gate.log, asyncio.Event(),
                                                 dataset_paths={TARGET}, background_paths=(), telemetry_paths=())
                gate.clock = clock
                route = self.target(status=status)
                gate.expect(self.frame, {"_jilin_collect_list": True})
                gate.target = route.request
                answer = route.request.answer

                async def response():
                    clock.now += header_delay
                    return answer

                async def finished():
                    clock.now += finish_delay

                route.request.response = response
                answer.finished = finished
                with patch.object(gate, "record") as record, patch.object(gate, "_admit_business", return_value=True):
                    await ObserveGate._business(gate, route, gate.menu, 1)
                result = [call.kwargs for call in record.call_args_list if call.args[0] == "business_response"][-1]
                self.assertEqual((result["outcome"], result["stage"], gate.reason), expected)
                self.assertEqual(route.continue_calls, 1)
                self.assertEqual(gate._request_timeout(self.route(COMPANION).request), gate.timeout)
                self.assertIsNone(gate._response_body_timeout(self.route(COMPANION).request))

    async def test_ticket_menu_is_unsent_on_cold_open_and_after_a_bound_reply(self):
        cold = self.route(TICKET_MENU, frame=self.page, code=40301)
        late = self.route(TICKET_MENU, frame=self.sibling, code=40301)
        result = await self.collect(cold=cold, target=self.target(), late=late)
        self.assertEqual(result.outcome.result, "saved")
        self.assertEqual(self.evidence("observation_stopped"), [])
        self.assertEqual(self.facts(), [
            (TICKET_MENU, 0, "not_sent", "jilin_optional_ticket_menu_not_sent"),
            (TARGET, 1, "finished", None),
            (TICKET_MENU, 0, "not_sent", "jilin_optional_ticket_menu_not_sent"),
        ])
        self.assertEqual([(route.continue_calls, route.abort_calls) for route in (cold, late)], [(0, 1), (0, 1)])
        self.assertEqual([(e["phase"], e["frame_role"]) for e in self.evidence("production_jilin_optional_ticket_menu")],
                         [("leaf", "main"), ("bound", "same_origin_sibling")])

    async def _assert_optional_companion_not_sent(self, path):
        companion = self.route(path, frame=self.page, code=40301)
        result = await self.collect(cold=companion, target=self.target())
        self.assertEqual(result.outcome.result, "saved")
        self.assertEqual(self.evidence("observation_stopped"), [])
        self.assertEqual(self.facts(), [
            (path, 0, "not_sent", "jilin_optional_companion_not_sent"),
            (TARGET, 1, "finished", None),
        ])
        self.assertEqual((companion.continue_calls, companion.abort_calls), (0, 1))
        self.assertEqual([(event["path"], event["frame_role"]) for event in
                          self.evidence("production_jilin_optional_companion")], [(path, "main")])

    async def test_query_config_by_code_is_unsent_before_it_can_stop_a_report(self):
        await self._assert_optional_companion_not_sent(OPTIONAL_COMPANIONS[0])

    async def test_query_market_id_is_unsent_before_it_can_stop_a_report(self):
        await self._assert_optional_companion_not_sent(OPTIONAL_COMPANIONS[1])

    async def test_jl245_cancels_reviewed_page_view_statistics_at_entry(self):
        companion = self.route(production.JILIN_PAGE_VIEW_STATISTICS, frame=self.page, unfinished=True)
        result = await self.collect(cold=companion, target=self.target(), cold_stage="entry", navigation_dataset="JL245")
        self.assertEqual(result.outcome.result, "saved")
        self.assertEqual(self.facts(), [
            (production.JILIN_PAGE_VIEW_STATISTICS, 0, "not_sent", "jilin_optional_companion_not_sent"),
            (TARGET, 1, "finished", None),
        ])
        self.assertEqual((companion.continue_calls, companion.abort_calls), (0, 1))

    async def test_page_view_statistics_in_other_operations_keeps_existing_protection(self):
        companion = self.route(production.JILIN_PAGE_VIEW_STATISTICS, frame=self.page)
        result = await self.collect(cold=companion, target=self.target(), navigation_dataset="JL245")
        self.assertEqual(result.outcome.result, "saved")
        self.assertEqual(self.facts()[0], (production.JILIN_PAGE_VIEW_STATISTICS, 1, "finished", None))
        self.assertEqual(self.evidence("production_jilin_optional_companion"), [])

    async def test_exact_path_owned_by_a_dataset_is_not_optional(self):
        self.gate.dataset_paths.add(TICKET_MENU)
        cold = self.route(TICKET_MENU, frame=self.page, code=40301)
        self.assertEqual((await self.collect(cold=cold, target=self.target())).outcome.result, "saved")
        self.assertEqual(self.facts()[0], (TICKET_MENU, 0, "not_sent", "production_navigation_default_not_sent"))
        self.assertEqual(self.evidence("production_jilin_optional_ticket_menu"), [])

    async def test_same_path_from_another_page_retains_the_existing_protection(self):
        cold = self.route(TICKET_MENU, frame=self.frame_at("/sibling/#/menu", page=object()), code=40301)
        with self.assertRaises(Fault) as fault:
            await self.collect(cold=cold, target=self.target())
        self.assertEqual(fault.exception.code, "production_navigation_left_site")
        self.assertEqual((cold.continue_calls, cold.abort_calls), (0, 1))
        self.assertEqual(self.evidence("production_jilin_optional_ticket_menu"), [])

    async def test_get_of_the_same_path_keeps_its_protective_business_stop(self):
        cold = self.route(TICKET_MENU, method="GET", code=40301)
        with self.assertRaises(Fault) as fault:
            await self.collect(cold=cold, target=self.target())
        self.assertEqual(fault.exception.code, STOP)
        self.assertEqual(self.facts(), [(TICKET_MENU, 1, "stopped", STOP)])
        self.assertEqual(self.evidence("production_jilin_optional_ticket_menu"), [])

    async def test_later_companion_preserves_only_the_bound_finished_target(self):
        target = self.target()
        similar_path = TICKET_MENU + "Archive"
        beyond_stop = self.route("/synthetic-never-forwarded")
        with self.assertRaises(Fault) as fault:
            await self.collect(target=target, late=self.route(similar_path, code=40301), after_stop=beyond_stop)
        self.assertEqual(fault.exception.code, STOP)
        self.assertEqual(self.facts(), [(TARGET, 1, "finished", None), (similar_path, 1, "stopped", STOP),
                                       (beyond_stop.request.url.removeprefix(self.province.origin), 0,
                                        "not_sent", "production_outside_operation")])
        self.assertEqual((beyond_stop.continue_calls, beyond_stop.abort_calls), (0, 1))
        attempt = self.engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", STOP))
        self.assertEqual(self.engine.ledger.task(self.spec.id, TRIAL)["status"], "pending")
        record, = self.engine.quarantine.records(self.spec.id)
        payload = target.request.answer.payload
        self.assertEqual((self.engine.quarantine.root / record["path"]).read_bytes(), payload)
        self.assertEqual(record["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(record["identity_key"], self.engine.task_identity(self.spec, TRIAL, "", page=1).key)
        self.assertEqual((record["acquisition"], record["attempt_id"], record["attempt_scope"], record["period"],
                          record["request_sequence"], record["companion_sequence"]),
                         ("stopped_operation_target", attempt["id"], attempt["scope"], TRIAL, 1, 2))
        self.assertEqual(list(self.engine.archive.records(self.spec.id)), [])

    async def test_wrong_response_page_retains_raw_bytes_as_unvalidated(self):
        target = self.target(page=2)
        with self.assertRaises(Fault) as fault:
            await self.collect(target=target, late=self.route(COMPANION, code=40301))
        self.assertEqual(fault.exception.code, STOP)
        record, = self.engine.quarantine.records(self.spec.id)
        self.assertEqual(record["acquisition"], "stopped_operation_target_unvalidated")
        self.assertEqual(record["validation_issue"], "fixture_page_mismatch")
        self.assertEqual((self.engine.quarantine.root / record["path"]).read_bytes(), target.request.answer.payload)
        self.assertEqual(list(self.engine.archive.records(self.spec.id)), [])

    async def test_static_401_is_not_attributed_to_an_active_successful_companion(self):
        companion = self.route(COMPANION)
        auth = self.route("/fixture.js", method="GET", status=401, resource_type="script")
        with self.assertRaises(Fault) as fault:
            await self.collect(target=self.target(), late=companion, external=auth)
        self.assertEqual(fault.exception.code, "observation_http_401")
        self.assertEqual(self.engine.state.blocked()["category"], "auth")
        self.assertEqual(self.facts(), [(TARGET, 1, "finished", None), (COMPANION, 1, "stopped", "observation_http_401")])
        self.assertEqual(list(self.engine.quarantine.records(self.spec.id)), [])

    async def test_archive_failure_retains_the_original_protective_stop(self):
        with patch.object(self.engine.quarantine, "store", side_effect=ArchiveError("synthetic archive failure")):
            with self.assertRaises(Fault) as fault:
                await self.collect(target=self.target(), late=self.route(COMPANION, status=429))
        self.assertEqual(fault.exception.code, "observation_http_429")
        self.assertEqual(self.engine.state.blocked()["category"], "rate_limit")
        self.assertIn("stopped_target_preservation_failed", (self.engine.state.root / "events.jsonl").read_text())

    async def test_formal_request_with_wrong_date_cannot_produce_saved_evidence(self):
        with self.assertRaises(Fault) as fault:
            await self.collect(target=self.target(body={"date": "2026-01-01", "page": 1}),
                               late=self.route(COMPANION, code=40301))
        self.assertEqual(fault.exception.code, "sampling_request_outside_scope")
        self.assertEqual(self.facts(), [(TARGET, 0, "not_sent", "sampling_request_outside_scope")])
        self.assertEqual(list(self.engine.quarantine.records(self.spec.id)), [])

    async def test_rejected_formal_target_cannot_produce_saved_evidence(self):
        with self.assertRaises(Fault) as fault:
            await self.collect(target=self.target(status=403), late=self.route(COMPANION, code=40301))
        self.assertEqual(fault.exception.code, "observation_http_403")
        self.assertEqual(self.facts()[0], (TARGET, 1, "stopped", "observation_http_403"))
        self.assertEqual(list(self.engine.quarantine.records(self.spec.id)), [])

    async def test_partial_formal_target_cannot_produce_saved_evidence(self):
        with self.assertRaises(Fault) as fault:
            await self.collect(target=self.target(unfinished=True), late=self.route(COMPANION, code=40301))
        self.assertEqual(fault.exception.code, "observation_unknown_request")
        self.assertEqual(self.facts(), [(TARGET, 1, "unknown", "observation_unknown_request")])
        self.assertEqual(list(self.engine.quarantine.records(self.spec.id)), [])

    async def test_pre_header_failure_records_only_sanitized_network_diagnostics(self):
        target = self.target()

        async def fail():
            raise ConnectionError("Browser response: net::ERR_CONNECTION_RESET at https://example.invalid/?key=fixture-secret")

        target.request.response = fail
        with self.assertRaises(Fault) as fault:
            await self.collect(target=target)
        self.assertEqual(fault.exception.code, "observation_unknown_request")
        receipt, = self.evidence("business_response")
        self.assertEqual(tuple(receipt[key] for key in ("stage", "headers_received", "failure", "error_class", "net_error_code")),
                         ("response", False, "failed", "ConnectionError", "net::ERR_CONNECTION_RESET"))
        self.assertNotIn("fixture-secret", self.gate.log.path.read_text())
