"""Regression fixtures for distinct wire outcomes and one monotonic deadline."""
import asyncio
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import production, sampling
from pmos.browser.transport import ObserveGate
from pmos.ledger import Ledger
from pmos.production_handoff import validate_scope
from pmos.recon import _page_unknown
from observation_helpers import Clock, Page, Request, Response, Route
from sampling_helpers import DECODER, browser, fake_guard, plan, profile
from test_production import ACCOUNT, APPROVAL, TRIAL, approve, sample, set_production

ORIGIN = "https://example.invalid"


def events(gate):
    return [json.loads(line) for line in gate.log.path.read_bytes().splitlines()]


def terminal(gate):
    (row,) = [row for row in events(gate) if row["event"] == "business_response"]
    return row


class OutcomeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def gate(self, name, budget=3, timeout=45, **kwargs):
        return ObserveGate(Page(), ORIGIN, self.root / name, max_business_requests=budget, request_timeout=timeout, **kwargs)

    async def test_forward_response_finish_and_body_failures_record_one_terminal(self):
        for stage in ("forward", "response", "finish", "body"):
            with self.subTest(stage=stage):
                response = Response(error="fixture finish" if stage == "finish" else None)
                request = Request(response=response)
                route = Route(request)
                method_owner, method = {"forward": (route, "continue_"), "response": (request, "response"),
                                        "finish": (None, None), "body": (response, "body")}[stage]
                if method_owner:
                    setattr(method_owner, method, AsyncMock(side_effect=RuntimeError("fixture failure")))
                async with self.gate(stage) as gate:
                    await gate.handle(route)
                record = terminal(gate)
                self.assertEqual((record["outcome"], record["stage"], record["source"]), ("unknown", stage, "request_handler"))
                self.assertEqual(record["http_status"], 200 if stage in ("finish", "body") else None)
                self.assertEqual(record["finish_confirmed"], stage == "body")
                self.assertFalse(record["response_complete"])
                self.assertTrue(gate.blocked)

    async def test_complete_business_anomalies_stop_without_unknown_or_block(self):
        for index, (raw, code, stage, reason) in enumerate((
                (b'{"code":40301}', "40301", "classify", "observation_unexpected_business_status"),
                (b"{broken", None, "parse", "observation_business_json_invalid"),
                (b'{"data":{}}', None, "classify", "observation_business_status_missing"))):
            with self.subTest(reason=reason):
                response = Response()
                response.payload = raw
                response.headers = {"content-type": "application/json; charset=utf-8"}
                async with self.gate(str(index), budget=1) as gate:
                    await gate.handle(Route(Request(response=response)))
                    extra = Route()
                    await gate.handle(extra)
                record = terminal(gate)
                self.assertEqual((record["outcome"], record["stage"], record["business_status"]), ("stopped", stage, code))
                self.assertEqual(gate.reason, reason)
                self.assertTrue(record["response_complete"] and record["finish_confirmed"])
                self.assertFalse((gate.instance / "state/block.json").exists())
                self.assertEqual(extra.continue_calls, 0)
        response = Response()
        response.payload = b"%PDF-synthetic"
        response.headers = {"content-type": "application/pdf"}
        async with self.gate("binary") as gate:
            await gate.handle(Route(Request(response=response)))
        self.assertEqual(terminal(gate)["outcome"], "finished")

    async def test_jilin_service_unavailable_and_protections_keep_bounded_message(self):
        for index, (status, code, message, reason, blocked) in enumerate((
                (200, 5030, "该服务暂不可用，请稍后再试！" + "一" * 200, "site_service_unavailable", False),
                (200, 5030, "该服务暂不可用，访问频繁，请稍后再试！", "observation_rate_limited", True),
                (200, 500, "请稍后再试！", "observation_rate_limited", True),
                (200, 5030, "请稍后再试！", "observation_rate_limited", True),
                (200, 401, "请重新登录", "observation_business_unauthenticated", True),
                (200, 403, "无权限", "observation_business_denied", True),
                (429, 5030, "服务暂不可用，请稍后再试", "observation_http_429", True))):
            with self.subTest(reason=reason, status=status, code=code):
                answer = Response(status=status, payload={"status": code, "message": message})
                async with self.gate(f"service-{index}", classify_service_unavailable=True) as gate:
                    await gate.handle(Route(Request(response=answer)))
                record = terminal(gate)
                self.assertEqual((record["reason"], record["outcome"], record["message"]),
                                 (reason, "stopped" if blocked else "failed", message[:200]))
                self.assertEqual(gate.blocked, blocked)
                if status == 200:
                    stop = next(event for event in events(gate) if event["event"] == "observation_stopped")
                    self.assertEqual(stop["message"], message[:200])
                self.assertEqual((gate.instance / "state/block.json").exists(), blocked)

    async def test_first_protection_keeps_page_source_when_body_later_fails(self):
        entered, release = asyncio.Event(), asyncio.Event()
        response = Response()

        async def body():
            entered.set()
            await release.wait()
            raise OSError("synthetic")

        response.body = body
        async with self.gate("page") as gate:
            task = asyncio.create_task(gate.handle(Route(Request(response=response))))
            await entered.wait()
            _page_unknown(gate)
            release.set()
            await task
        record = terminal(gate)
        self.assertEqual((record["outcome"], record["stage"], record["source"], record["reason"]),
                         ("unknown", "body", "page_guard", "observation_page_unknown"))

    async def test_drain_cancels_at_the_remaining_deadline_and_reports_its_source(self):
        clock = Clock()
        route = Route(Request(response=Response(hold=True)))
        async with self.gate("drain", timeout=90, clock=clock) as gate:
            handler = asyncio.create_task(gate.handle(route))
            await route.continued.wait()
            self.assertEqual(next(iter(gate._active.values())).stage, "finish")
            clock.now += 60

            async def expired(tasks, *, timeout, return_when):
                self.assertEqual(timeout, 30)
                clock.now += timeout
                return set(), set(tasks)

            with patch("pmos.browser.transport.asyncio.wait", new=expired):
                await gate.wait_idle()
            self.assertTrue(handler.done())
        record = terminal(gate)
        self.assertEqual((record["outcome"], record["stage"], record["source"], record["http_status"]),
                         ("unknown", "finish", "drain", 200))

    async def test_post_terminal_callback_failure_still_has_one_terminal(self):
        async with self.gate("callback") as gate:
            with patch.object(gate, "_business_response_recorded", side_effect=OSError("synthetic")):
                await gate.handle(Route())
        self.assertEqual(terminal(gate)["outcome"], "finished")
        self.assertEqual(gate.reason, "observation_response_processing_failed")


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.province, self.path = profile(self.root, pages=(1,))
        self.province.policy = replace(self.province.policy, request_timeout_seconds=45)
        env = patch.dict(os.environ, PMOS_DATA=str(self.root / "production"))
        env.start()
        self.addCleanup(env.stop)

    def spec_timeout(self, value):
        spec = self.province.datasets()["fixture"]
        spec.request["timeout"] = value
        spec.save()

    def delayed_native(self, gate, request, mode):
        frame = gate.page
        frame.page = frame
        gate.expect(frame, request)
        answer = Response(payload={"status": 0, "data": {"records": [{"value": 1}], "current": 1, "size": 1, "total": 1}})
        answer.headers = {"content-type": "application/json"}
        observed = Request(ORIGIN + ("/dictionary" if mode == "companion" else request["path"]), response=answer)
        observed.frame = frame
        route = Route(observed)
        clock = gate.clock
        prepare = route.continue_

        async def forward():
            await prepare()
            clock.now += 10

        async def response():
            clock.now += 50
            return answer

        async def body():
            if mode == "body_deadline":
                clock.now += 31
            return answer.payload

        route.continue_, observed.response, answer.body = forward, response, body
        return asyncio.create_task(gate.handle(route))

    async def sample_slow(self, mode):
        self.spec_timeout(90)
        attach, _, _, page = browser(self.province, total=1)
        clock = Clock()
        tasks = []

        def make_gate(*args, **kwargs):
            from pmos.browser.sampling import SampleGate
            return SampleGate(*args, **kwargs, clock=clock, sleep=clock.sleep)

        def native(page, province, gate):
            async def invoke(request):
                tasks.append(self.delayed_native(gate, request, mode))
            return SimpleNamespace(invoke=invoke)

        with patch.dict(os.environ, PMOS_DATA=str(self.root / "sample")):
            instance = self.province.instance()
            report = await sampling.run_session(self.province, plan(self.province, self.path), 1, APPROVAL, ACCOUNT,
                attach=attach, record_intent=lambda: None, browser_guard=fake_guard, install_signals=False,
                decoder_module=DECODER, gate_factory=make_gate, transport_factory=native)
        await asyncio.gather(*tasks)
        records = [json.loads(line) for line in (instance / "evidence/sample_requests.jsonl").read_bytes().splitlines()]
        return report, [row for row in records if row["event"] == "business_response"]

    async def test_sample_main_query_finishes_at_sixty_of_ninety_seconds_with_last_slot(self):
        report, records = await self.sample_slow("main")
        self.assertTrue(report["completed_all"], report)
        self.assertEqual([(row["outcome"], row["response_complete"]) for row in records], [("finished", True)])

    async def test_sample_companion_keeps_province_limit(self):
        report, records = await self.sample_slow("companion")
        self.assertFalse(report["completed_all"])
        self.assertEqual([(row["outcome"], row["stage"], row["http_status"]) for row in records], [("unknown", "response", 200)])

    async def test_sample_response_phases_share_the_original_deadline(self):
        report, records = await self.sample_slow("body_deadline")
        self.assertFalse(report["completed_all"])
        self.assertEqual([(row["outcome"], row["stage"], row["response_complete"]) for row in records], [("stopped", "body", True)])

    async def test_accept_main_query_finishes_at_sixty_of_ninety_seconds(self):
        value = json.loads(self.path.read_bytes())
        value["tasks"][0]["period"] = "2026-01-18"
        self.path.write_text(json.dumps(value))
        self.assertTrue((await sample(self.province, self.path, self.root, total=1))["completed_all"])
        self.spec_timeout(90)
        set_production(self.province)
        approve(self.province, self.root, 1)
        instance = self.province.instance()
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            handoff = ledger.handoff()
        attach, _, _, page = browser(self.province)
        page.is_closed = lambda: False
        clock = Clock()
        tasks = []

        def native(page, province, gate):
            gate.clock, gate.sleep = clock, clock.sleep

            async def invoke(request):
                tasks.append(self.delayed_native(gate, request, "main"))
            return SimpleNamespace(invoke=invoke)

        with patch.object(production, "ComponentSampler", side_effect=native):
            report = await asyncio.wait_for(production.accept(self.province, handoff, attach=attach,
                stopped=asyncio.Event(), decoder=DECODER, browser_guard=fake_guard), 3)
        await asyncio.gather(*tasks)
        self.assertIsNone(report["block"])
        self.assertEqual(report["attempts"], 1)
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            self.assertEqual(ledger.task("fixture", TRIAL)["status"], "saved")

    def test_timeout_validation_is_bounded_and_applies_to_both_new_province_paths(self):
        for invalid in (True, "90", None, -1, 181, float("nan"), float("inf")):
            with self.subTest(invalid=invalid):
                self.spec_timeout(invalid)
                with self.assertRaisesRegex(ValueError, "^reviewed_component_timeout_invalid$"):
                    plan(self.province, self.path)
                set_production(self.province)
                with self.assertRaisesRegex(ValueError, "^reviewed_component_timeout_invalid$"):
                    validate_scope(self.province, ["fixture"])
                spec = self.province.datasets()["fixture"]
                spec.status = "candidate"
                spec.save()
