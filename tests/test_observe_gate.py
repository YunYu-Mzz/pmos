"""Response-end admission and stop evidence use fake routes and an injectable clock."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from pmos import platform
from pmos.browser.observation import EvidenceLog, observation_owner
from pmos.browser.transport import ObserveGate
from observation_helpers import Clock, Page, Request, Response, Route


class ObserveGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.instance = Path(temporary.name)
        self.page, self.clock = Page(), Clock()

    def gate(self, budget=20, **kwargs):
        return ObserveGate(self.page, "https://example.invalid", self.instance, max_business_requests=budget,
                           clock=self.clock, sleep=self.clock.sleep, **kwargs)

    def records(self):
        return [json.loads(line) for line in (self.instance / "evidence/observe.jsonl").read_text().splitlines()]

    def marker(self):
        return json.loads((self.instance / "state/block.json").read_text())

    async def test_intent_is_written_and_fsynced_before_business_forwarding(self):
        real_fsync = os.fsync
        with patch("os.fsync", wraps=real_fsync) as fsync:
            def before():
                self.assertEqual(self.records()[-1]["event"], "business_request")
                self.assertEqual(self.records()[-1]["sequence"], 1)
                self.assertGreaterEqual(fsync.call_count, 2)

            route = Route(before=before)
            async with self.gate() as gate:
                gate.select_menu({"id": "m1", "path": ["合成报表"]})
                await gate.handle(route)
        self.assertEqual(route.continue_calls, 1)
        self.assertEqual(self.records()[1]["menu_id"], "m1")

    async def test_only_one_business_request_is_inflight_and_spacing_begins_at_response_end(self):
        first = Route(Request(response=Response(hold=True)))
        issued = []
        second = Route(before=lambda: issued.append(self.clock()))
        async with self.gate(interval=5) as gate:
            task1 = asyncio.create_task(gate.handle(first))
            await asyncio.wait_for(first.continued.wait(), 1)
            task2 = asyncio.create_task(gate.handle(second))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertFalse(second.continued.is_set())
            self.clock.now += 23
            first.request.answer.ended.set()
            await asyncio.gather(task1, task2)
            self.assertEqual(gate.max_inflight, 1)
            self.assertEqual(self.clock.waits, [5])
            self.assertEqual(issued, [128])
            self.assertEqual(gate.counts["business"], 2)

    async def test_static_and_auth_pass_immediately_during_a_business_request(self):
        first = Route(Request(response=Response(hold=True)))
        async with self.gate(interval=8) as gate:
            business = asyncio.create_task(gate.handle(first))
            await first.continued.wait()
            for request in (Request("https://example.invalid/app.js", method="GET", resource_type="script"),
                            Request("https://example.invalid/px-gateway/GatewayConfig/security")):
                route = Route(request)
                await asyncio.wait_for(gate.handle(route), 1)
                self.assertTrue(route.continued.is_set())
            self.assertEqual((gate.counts["static"], gate.counts["auth"]), (1, 1))
            self.assertEqual(self.clock.waits, [])
            first.request.answer.ended.set()
            await business

    async def test_other_origins_and_service_workers_are_allowed_counted_and_have_no_query_values(self):
        async with self.gate() as gate:
            for request in (Request("https://assets.invalid/resource?opaque=synthetic-secret"), Request(worker=True)):
                route = Route(request)
                await gate.handle(route)
                self.assertTrue(route.continued.is_set())
            self.assertEqual(gate.counts["other"], 2)
            self.assertEqual(gate.counts["business"], 0)
        self.assertNotIn("synthetic-secret", (self.instance / "evidence/observe.jsonl").read_text())

    async def test_service_worker_event_is_counted_even_when_no_route_callback_runs(self):
        request = Request(worker=True)
        async with self.gate() as gate:
            self.page.context.emit("request", request)
            await gate.wait_idle()
            self.assertEqual(gate.counts["other"], 1)
            await gate.handle(Route(request))
            self.assertEqual(gate.counts["other"], 1)

    async def test_budget_closes_at_exact_limit_and_rejects_following_business_calls(self):
        async with self.gate(1) as gate:
            await gate.handle(Route())
            next_route = Route()
            await gate.handle(next_route)
            self.assertEqual(gate.reason, "observation_budget_exhausted")
            self.assertEqual(gate.counts["business"], 1)
            self.assertEqual(next_route.continue_calls, 0)
            self.assertTrue(next_route.aborted.is_set())
            self.assertFalse(gate.blocked)
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_each_security_http_status_stops_and_aborts_the_waiting_business_queue(self):
        for status in (401, 403, 412, 429):
            with self.subTest(status=status):
                instance = self.instance / str(status)
                gate = ObserveGate(self.page, "https://example.invalid", instance, max_business_requests=10,
                                   clock=self.clock, sleep=self.clock.sleep)
                first = Route(Request(response=Response(status=status, hold=True)))
                second = Route()
                async with gate:
                    task1 = asyncio.create_task(gate.handle(first))
                    await first.continued.wait()
                    task2 = asyncio.create_task(gate.handle(second))
                    await asyncio.wait_for(second.aborted.wait(), 1)
                    self.assertFalse(first.request.answer.ended.is_set(), "queue abort must not wait for response body")
                    first.request.answer.ended.set()
                    await asyncio.gather(task1, task2)
                    self.assertEqual(gate.reason, f"observation_http_{status}")
                    self.assertEqual(second.continue_calls, 0)
                self.assertEqual(json.loads((instance / "state/block.json").read_text())["reason"], f"observation_http_{status}")

    async def test_rate_messages_auth_and_permission_business_codes_stop(self):
        payloads = [({"status": 0, "message": message}, "observation_rate_limited")
                    for message in ("访问频繁", "请求过于频繁", "稍后再试")]
        payloads += [({"status": code}, reason) for code, reason in
                     ((10003, "observation_business_unauthenticated"), (401, "observation_business_unauthenticated"),
                      (40302, "observation_business_denied"))]
        for index, (payload, reason) in enumerate(payloads):
            with self.subTest(payload=payload):
                gate = ObserveGate(self.page, "https://example.invalid", self.instance / str(index), max_business_requests=5)
                async with gate:
                    await gate.handle(Route(Request(response=Response(payload=payload))))
                    self.assertTrue(gate.blocked)
                    self.assertEqual(gate.reason, reason)
        gate = ObserveGate(self.page, "https://example.invalid", self.instance / "plain-text", max_business_requests=5)
        response = Response()
        response.payload = "访问频繁".encode()
        async with gate:
            await gate.handle(Route(Request(response=response)))
            self.assertEqual(gate.reason, "observation_rate_limited")

    async def test_failure_is_unknown_never_reissued_and_persistent_block_refuses_a_later_run(self):
        route = Route(Request(response=Response(error="synthetic transport error")))
        async with self.gate() as gate:
            await gate.handle(route)
            await gate.handle(Route())
            self.assertEqual(gate.counts["business"], 1)
        self.assertEqual((route.continue_calls, route.request.response_calls), (1, 1))
        self.assertTrue(any(record.get("outcome") == "unknown" for record in self.records()))
        before = (self.instance / "state/block.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "requires_human_review"):
            async with self.gate():
                self.fail("blocked run must not enter")
        self.assertEqual((self.instance / "state/block.json").read_bytes(), before)

    async def test_response_timeout_is_unknown_without_retry(self):
        request = Request(response=Response(hold=True))
        async with self.gate(request_timeout=0.01) as gate:
            route = Route(request)
            await gate.handle(route)
            self.assertEqual(gate.reason, "observation_unknown_request")
            self.assertEqual(route.continue_calls, 1)
        self.assertEqual(self.marker()["keepalive_allowed"], False)

    async def test_records_keep_only_parameter_names_types_and_response_shape(self):
        value = "某某电厂合成值"
        request = Request("https://example.invalid/data?entity=" + value,
                          body={"station": value, "nested": {"id": "synthetic-ID", "enabled": True}, "dates": ["1999-07-13"]},
                          response=Response(payload={"status": 0, "data": [{"company": value, "amount": 987654.321}]}))
        async with self.gate() as gate:
            await gate.handle(Route(request))
        output = (self.instance / "evidence/observe.jsonl").read_text()
        for private in (value, "synthetic-ID", "1999-07-13", "987654.321"):
            self.assertNotIn(private, output)
        intent = next(record for record in self.records() if record["event"] == "business_request")
        self.assertEqual(intent["body"]["fields"]["station"], {"type": "string"})
        self.assertEqual(intent["query"]["entity"]["items"], [{"type": "string"}])

    async def test_passive_tree_mode_aborts_even_the_first_business_attempt(self):
        async with self.gate(0, passive=True) as gate:
            route = Route()
            await gate.handle(route)
            self.assertEqual((gate.business_seen, gate.counts["business"]), (1, 0))
            self.assertEqual(route.continue_calls, 0)
            self.assertEqual(gate.reason, "observation_tree_business_attempt")
            self.assertTrue(route.aborted.is_set())
            self.assertFalse(gate.blocked)
        self.assertFalse((self.instance / "state/block.json").exists())
        aborted = next(row for row in self.records() if row["event"] == "business_aborted")
        self.assertEqual((aborted["outcome"], aborted["reason"]), ("not_sent", "observation_tree_business_attempt"))

    async def test_all_native_background_paths_record_success_and_failure_without_business_budget_or_spacing(self):
        async with self.gate(0, passive=True) as gate:
            gate.select_menu({"id": "m1", "path": ["合成报表"]})
            for path in sorted(platform.NATIVE_BACKGROUND_PATHS):
                for status, code in ((200, 0), (200, 4000), (500, 40302)):
                    request = Request("https://example.invalid" + path, response=Response(status=status, payload={
                        "status": code, "token": "synthetic-private-token", "message": "未登录，请稍后再试"}))
                    route = Route(request)
                    await gate.handle(route)
                    self.page.context.emit("response", request.answer)
                    await gate.wait_idle()
                    self.assertEqual(route.continue_calls, 1)
                    self.assertFalse(gate.closed)
            count = 3 * len(platform.NATIVE_BACKGROUND_PATHS)
            self.assertEqual(gate.counts["background"], count)
            self.assertEqual(gate.by_menu["m1"]["background"], count)
            self.assertEqual((gate.counts["business"], gate.business_seen, gate.counts["auth"]), (0, 0, 0))
            self.assertEqual(self.clock.waits, [])
        self.assertFalse((self.instance / "state/block.json").exists())
        responses = [row for row in self.records() if row["event"] == "response" and row["category"] == "background"]
        self.assertEqual(len(responses), count)
        self.assertEqual({row["business_status"] for row in responses}, {"0", "4000", "40302"})
        self.assertEqual({row["http_status"] for row in responses}, {200, 500})
        self.assertNotIn("synthetic-private-token", (self.instance / "evidence/observe.jsonl").read_text())

    async def test_background_passes_during_inflight_business_and_after_business_budget_exhaustion(self):
        first = Route(Request(response=Response(hold=True)))
        async with self.gate(1, interval=10) as gate:
            running = asyncio.create_task(gate.handle(first))
            await first.continued.wait()
            for phase in ("inflight", "finished"):
                if phase == "finished":
                    first.request.answer.ended.set()
                    await running
                    self.assertEqual(gate.reason, "observation_budget_exhausted")
                route = Route(Request("https://example.invalid/px-gateway/systemTime/getSystemTime"))
                await asyncio.wait_for(gate.handle(route), 1)
                self.page.context.emit("response", route.request.answer)
                if phase == "finished":
                    await gate.wait_idle()
                else:
                    await asyncio.sleep(0)
                self.assertEqual(route.continue_calls, 1)
            self.assertEqual((gate.counts["business"], gate.counts["background"]), (1, 2))
            self.assertEqual(self.clock.waits, [])
            self.assertFalse(gate.blocked)

    async def test_background_body_failure_timeout_or_unknown_business_code_does_not_stop(self):
        for index, response in enumerate((Response(error="synthetic failure"), Response(hold=True),
                                          Response(payload={"status": 10003}), Response(payload={"status": 429}))):
            with self.subTest(index=index):
                request = Request("https://example.invalid/px-common-authcenter/sso/token", response=response)
                async with self.gate(request_timeout=0.01) as gate:
                    await gate.handle(Route(request))
                    self.page.context.emit("response", response)
                    await gate.wait_idle()
                    self.assertFalse(gate.closed)
                    self.assertFalse(gate.blocked)
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_background_security_http_status_still_persists_block_and_aborts_queue(self):
        for status in (401, 403, 412, 429):
            with self.subTest(status=status):
                gate = ObserveGate(self.page, "https://example.invalid", self.instance / str(status), max_business_requests=3)
                first = Route(Request(response=Response(hold=True)))
                response = Response(status=status, payload={"status": 4000}, hold=True)
                background = Route(Request("https://example.invalid/px-gateway/systemTime/getSystemTime", response=response))
                waiting = Route()
                async with gate:
                    running = asyncio.create_task(gate.handle(first))
                    await first.continued.wait()
                    queued = asyncio.create_task(gate.handle(waiting))
                    await gate.handle(background)
                    self.page.context.emit("response", response)
                    await asyncio.wait_for(waiting.aborted.wait(), 1)
                    self.assertFalse(response.ended.is_set())
                    self.assertEqual(gate.reason, f"observation_http_{status}")
                    response.ended.set()
                    first.request.answer.ended.set()
                    await asyncio.gather(running, queued)
                self.assertEqual(json.loads((gate.instance / "state/block.json").read_text())["reason"], f"observation_http_{status}")

    async def test_same_origin_non_get_document_ping_and_beacon_obey_budget_and_response_end_spacing(self):
        async with self.gate(3, interval=5) as gate:
            for kind in ("document", "ping", "beacon", "image"):
                route = Route(Request(resource_type=kind, method="POST"))
                await gate.handle(route)
                if kind == "image":
                    self.assertEqual(route.continue_calls, 0)
                    self.assertTrue(route.aborted.is_set())
                else:
                    self.assertEqual(route.continue_calls, 1)
            self.assertEqual((gate.counts["business"], gate.counts["other"], gate.counts["static"]), (3, 0, 0))
            self.assertEqual(self.clock.waits, [5, 5])
            self.assertEqual(gate.reason, "observation_budget_exhausted")

    async def test_passive_non_get_document_ping_and_beacon_are_aborted_before_sending(self):
        for kind in ("document", "ping", "beacon"):
            with self.subTest(kind=kind):
                async with self.gate(0, passive=True) as gate:
                    route = Route(Request(resource_type=kind))
                    await gate.handle(route)
                    self.assertEqual(route.continue_calls, 0)
                    self.assertTrue(route.aborted.is_set())
                    self.assertEqual(gate.reason, "observation_tree_business_attempt")
                    self.assertFalse(gate.blocked)
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_security_response_after_a_passive_abort_still_persists_block(self):
        async with self.gate(0, passive=True) as gate:
            await gate.handle(Route())
            self.assertFalse(gate.blocked)
            request = Request("https://example.invalid/px-common-authcenter/sso/token", response=Response(status=401))
            self.page.context.emit("response", request.answer)
            await gate.wait_idle()
            self.assertEqual(gate.reason, "observation_http_401")
            self.assertTrue(gate.blocked)
            self.assertEqual((gate.counts["background"], gate.counts["other"]), (1, 0))
        self.assertEqual(self.marker()["reason"], "observation_http_401")

    async def test_response_that_started_before_the_gate_is_not_silently_treated_as_zero_requests(self):
        request = Request()
        async with self.gate(0, passive=True) as gate:
            self.page.context.emit("response", request.answer)
            await gate.wait_idle()
            self.assertTrue(gate.blocked)
            self.assertEqual(gate.reason, "observation_untracked_business")

    async def test_request_gate_original_class_is_independent(self):
        from pmos.browser.transport import RequestGate
        self.assertFalse(issubclass(ObserveGate, RequestGate))

    async def test_stopping_during_spacing_aborts_without_waiting_out_the_delay(self):
        sleeping = asyncio.Event()
        async def sleep(delay):
            sleeping.set()
            await asyncio.Event().wait()
        gate = self.gate()
        gate.sleep = sleep
        async with gate:
            await gate.handle(Route())
            route = Route()
            waiting = asyncio.create_task(gate.handle(route))
            await asyncio.wait_for(sleeping.wait(), 1)
            gate.stop("observation_captcha")
            await asyncio.wait_for(waiting, 1)
            self.assertEqual(route.continue_calls, 0)
            self.assertTrue(route.aborted.is_set())

    async def test_evidence_failure_prevents_forwarding_and_leaves_human_block(self):
        class FailedLog(EvidenceLog):
            def append(self, record):
                if record["event"] == "business_request":
                    raise OSError("synthetic disk full")
                super().append(record)
        gate = self.gate(log=FailedLog(self.instance / "evidence/observe.jsonl"))
        async with gate:
            route = Route()
            await gate.handle(route)
            self.assertEqual(route.continue_calls, 0)
            self.assertTrue(route.aborted.is_set())
            self.assertTrue(gate.blocked)
        self.assertEqual(self.marker()["reason"], "observation_evidence_write_failed")
        self.assertFalse(any(row["event"] == "business_response" for row in self.records()))

    async def test_form_encoded_and_opaque_request_bodies_never_save_values(self):
        async with self.gate() as gate:
            for raw in ("station=synthetic-private-name&option=synthetic-private-id", "synthetic-private-binary"):
                request = Request()
                request.post_data = raw
                await gate.handle(Route(request))
        output = (self.instance / "evidence/observe.jsonl").read_text()
        for value in ("synthetic-private-name", "synthetic-private-id", "synthetic-private-binary"):
            self.assertNotIn(value, output)

    async def test_cancelling_a_waiting_route_aborts_it_and_does_not_leak_the_serial_lock(self):
        first = Route(Request(response=Response(hold=True)))
        second = Route()
        async with self.gate() as gate:
            running = asyncio.create_task(gate.handle(first))
            await first.continued.wait()
            queued = asyncio.create_task(gate.handle(second))
            await asyncio.sleep(0)
            queued.cancel()
            await asyncio.wait_for(queued, 1)
            first.request.answer.ended.set()
            await running
            self.assertTrue(second.aborted.is_set())
            self.assertFalse(gate._serial.locked())
            self.assertFalse(gate.closed)
            await gate.handle(Route())
            self.assertEqual(gate.counts["business"], 2)
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_cancellation_during_spacing_is_not_sent_and_next_request_still_passes(self):
        waiting = asyncio.Event()
        async def sleep(delay):
            waiting.set()
            await asyncio.Event().wait()
        async with self.gate() as gate:
            await gate.handle(Route())
            gate.sleep = sleep
            second = Route()
            queued = asyncio.create_task(gate.handle(second))
            await asyncio.wait_for(waiting.wait(), 1)
            queued.cancel()
            await asyncio.wait_for(queued, 1)
            self.assertTrue(second.aborted.is_set())
            self.assertEqual(second.continue_calls, 0)
            self.assertFalse(gate.closed)
            self.assertFalse(gate._serial.locked())
            gate.sleep = self.clock.sleep
            await gate.handle(Route())
            self.assertEqual(gate.counts["business"], 2)
        rows = self.records()
        aborted = next(row for row in rows if row.get("sequence") == 2)
        self.assertEqual((aborted["event"], aborted["outcome"], aborted["reason"]),
                         ("business_aborted", "not_sent", "page_cancelled_before_send"))
        self.assertFalse(any(row.get("sequence") == 2 and row["event"] in ("business_request", "business_response") for row in rows))
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_presend_exceptions_in_queue_spacing_or_structure_are_not_sent_and_recover(self):
        for phase in ("queue", "spacing", "structure"):
            with self.subTest(phase=phase):
                gate = self.gate()
                target = (patch.object(gate, "_acquire", AsyncMock(side_effect=RuntimeError("synthetic"))) if phase == "queue" else
                          patch.object(gate, "_spacing", AsyncMock(side_effect=RuntimeError("synthetic"))) if phase == "spacing" else
                          patch("pmos.browser.observation.request_structure", side_effect=RuntimeError("synthetic")))
                async with gate:
                    route = Route()
                    with target:
                        await gate.handle(route)
                    self.assertEqual((route.continue_calls, gate.counts["business"]), (0, 0))
                    self.assertTrue(route.aborted.is_set())
                    self.assertFalse(gate.closed)
                    self.assertFalse(gate._serial.locked())
                    await gate.handle(Route())
                    self.assertEqual(gate.counts["business"], 1)
        self.assertFalse((self.instance / "state/block.json").exists())
        self.assertEqual(len([row for row in self.records() if row["event"] == "business_aborted"
                              and row["reason"] == "request_failed_before_send"]), 3)

    async def test_abort_failure_on_a_presend_exception_is_not_a_security_failure(self):
        async with self.gate() as gate:
            route = Route()
            route.abort = AsyncMock(side_effect=RuntimeError("already cancelled"))
            with patch.object(gate, "_spacing", AsyncMock(side_effect=asyncio.CancelledError())):
                await gate.handle(route)
            self.assertFalse(gate.closed)
            self.assertEqual(route.continue_calls, 0)
            route.abort.assert_awaited_once()
            await gate.handle(Route())
            self.assertEqual(gate.counts["business"], 1)
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_requestfailed_before_sending_cancels_only_waiting_business_and_leaves_no_listener(self):
        first = Route(Request(response=Response(hold=True)))
        second = Route()
        async with self.gate() as gate:
            running = asyncio.create_task(gate.handle(first))
            await first.continued.wait()
            queued = asyncio.create_task(gate.handle(second))
            await asyncio.sleep(0)
            self.page.context.emit("requestfailed", second.request)
            await asyncio.wait_for(queued, 1)
            self.assertTrue(second.aborted.is_set())
            self.assertFalse(gate.closed)
            self.assertFalse(running.done())
            first.request.answer.ended.set()
            await running
            await gate.handle(Route())
        self.assertEqual(self.page.context.listeners["requestfailed"], [])
        self.assertEqual(gate._waiting_business, {})
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_idle_timeout_for_only_presend_waiters_is_not_an_unknown_block(self):
        async with self.gate(request_timeout=0.01) as gate:
            await gate.handle(Route())
            waiting = asyncio.Event()
            async def forever(delay):
                waiting.set()
                await asyncio.Event().wait()
            gate.sleep = forever
            task = asyncio.create_task(gate.handle(Route()))
            await asyncio.wait_for(waiting.wait(), 1)
            await gate.wait_idle()
            self.assertTrue(task.done())
            self.assertFalse(gate.closed)
            gate.sleep = self.clock.sleep
            await gate.handle(Route())
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_cancellation_after_forwarding_is_still_unknown_and_persists_block(self):
        async with self.gate() as gate:
            route = Route(Request(response=Response(hold=True)))
            task = asyncio.create_task(gate.handle(route))
            await asyncio.wait_for(route.continued.wait(), 1)
            task.cancel()
            await asyncio.wait_for(task, 1)
            self.assertEqual(gate.reason, "observation_unknown_request")
            self.assertTrue(gate.blocked)
            self.assertFalse(gate._serial.locked())
            self.assertEqual((gate.inflight, gate.counts["business"]), (0, 1))
            next_route = Route()
            await gate.handle(next_route)
            self.assertTrue(next_route.aborted.is_set())
        self.assertEqual(self.marker()["reason"], "observation_unknown_request")
        self.assertTrue(any(row["event"] == "business_response" and row.get("sequence") == 1
                            and row["outcome"] == "unknown" for row in self.records()))

    async def test_continue_error_is_conservatively_unknown_even_if_driver_did_not_confirm_send(self):
        async with self.gate() as gate:
            route = Route()
            route.continue_ = AsyncMock(side_effect=RuntimeError("send may have happened"))
            await gate.handle(route)
            self.assertTrue(gate.blocked)
            self.assertEqual(gate.reason, "observation_unknown_request")
        self.assertEqual(self.marker()["reason"], "observation_unknown_request")

    async def test_telemetry_is_aborted_counted_without_budget_spacing_or_passive_failure(self):
        async with self.gate(0, passive=True, telemetry_paths=["/additional/telemetry"]) as gate:
            gate.select_menu({"id": "m1", "path": ["合成报表"]})
            for path in ("/px-gateway/exception/sendError", "/additional/telemetry") * 3:
                route = Route(Request("https://example.invalid" + path + "?detail=synthetic-secret",
                                      body={"error": "synthetic-secret"}))
                await gate.handle(route)
                self.assertEqual(route.continue_calls, 0)
                self.assertTrue(route.aborted.is_set())
            self.assertEqual(gate.counts["telemetry"], 6)
            self.assertEqual(gate.by_menu["m1"]["telemetry"], 6)
            self.assertEqual((gate.counts["business"], gate.business_seen), (0, 0))
            self.assertEqual(self.clock.waits, [])
            self.assertFalse(gate.closed)
        requests = [row for row in self.records() if row.get("category") == "telemetry"]
        self.assertEqual(len(requests), 6)
        self.assertTrue(all(row["outcome"] == "not_sent" and row["reason"] == "page_telemetry_suppressed" for row in requests))
        self.assertNotIn("synthetic-secret", (self.instance / "evidence/observe.jsonl").read_text())
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_telemetry_during_inflight_business_passes_no_data_and_abort_failure_does_not_stop(self):
        first = Route(Request(response=Response(hold=True)))
        async with self.gate(1) as gate:
            running = asyncio.create_task(gate.handle(first))
            await first.continued.wait()
            route = Route(Request("https://example.invalid/px-gateway/exception/sendError"))
            route.abort = AsyncMock(side_effect=RuntimeError("already cancelled"))
            await asyncio.wait_for(gate.handle(route), 1)
            self.assertEqual((route.continue_calls, gate.counts["telemetry"]), (0, 1))
            self.assertFalse(gate.blocked)
            first.request.answer.ended.set()
            await running
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_telemetry_response_security_signal_still_persists_block(self):
        for status in (401, 403, 412, 429):
            with self.subTest(status=status):
                gate = ObserveGate(self.page, "https://example.invalid", self.instance / str(status), max_business_requests=0)
                async with gate:
                    request = Request("https://example.invalid/px-gateway/exception/sendError", response=Response(status=status))
                    self.page.context.emit("response", request.answer)
                    await gate.wait_idle()
                    self.assertEqual(gate.reason, f"observation_http_{status}")
                    self.assertTrue(gate.blocked)

    async def test_telemetry_evidence_failure_still_stops(self):
        class FailedLog(EvidenceLog):
            def append(self, row):
                if row.get("category") == "telemetry":
                    raise OSError("synthetic disk full")
                super().append(row)
        async with self.gate(log=FailedLog(self.instance / "evidence/observe.jsonl")) as gate:
            route = Route(Request("https://example.invalid/px-gateway/exception/sendError"))
            await gate.handle(route)
            self.assertTrue(gate.blocked)
            self.assertTrue(route.aborted.is_set())
            self.assertEqual(route.continue_calls, 0)
        self.assertEqual(self.marker()["reason"], "observation_evidence_write_failed")


class ObservationOwnership(unittest.TestCase):
    def test_exclusive_lock_is_released_without_stealing_or_clearing_a_block(self):
        with tempfile.TemporaryDirectory() as temporary:
            with observation_owner(temporary):
                with self.assertRaisesRegex(ValueError, "already_owned"):
                    with observation_owner(temporary):
                        self.fail("second owner")
            with observation_owner(temporary):
                pass
            marker = Path(temporary) / "state/block.json"
            marker.parent.mkdir()
            marker.write_text('{"reason":"observation_captcha"}')
            with self.assertRaisesRegex(ValueError, "requires_human_review"):
                with observation_owner(temporary):
                    self.fail("must retain block")
