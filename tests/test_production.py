"""Offline production handoff, request discipline and lifecycle regressions."""
import asyncio
from contextlib import closing
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import production, production_lifecycle, sampling
from pmos.browser.observation import observation_owner
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.health import health
from pmos.production_accounting import ProductionLog, RETRY_MAX_ATTEMPTS, RETRY_MIN_SECONDS, retry_state
from pmos.production_handoff import first_handoff
from pmos.state import StateStore
from observation_helpers import Page, Request, Response, Route
from sampling_helpers import DECODER, browser, fake_guard, plan, profile

ACCOUNT = "fixture-account"
APPROVAL = "合成夹具明确授权"
TRIAL = "2026-01-19"
CODE = "b" * 40


def sample_instance(province, root):
    return root / "sample" / province.id


async def sample(province, path, root, *, empty=False, total=2):
    attach, native, _, page = browser(province, empty=empty, total=total)
    page.url = province.origin + "/#/home"
    with patch.dict(os.environ, PMOS_DATA=str(root / "sample")):
        return await sampling.run_session(
            province, plan(province, path), 1, APPROVAL, ACCOUNT, attach=attach,
            record_intent=lambda: None, transport_factory=native.factory, browser_guard=fake_guard,
            decoder_module=DECODER, install_signals=False)


def approve(province, root, budget, **kwargs):
    args = SimpleNamespace(sample_instance=sample_instance(province, root), account_alias=ACCOUNT, datasets="fixture",
                           trial_date=TRIAL, budget=budget, keepalive_dataset=None, keepalive_period=None,
                           approval=APPROVAL)
    vars(args).update(kwargs)
    return first_handoff(province, args, code_revision=lambda: (CODE, "git"),
                         record=lambda instance: (instance / "operations.jsonl").write_text(APPROVAL))


def set_production(province):
    path = province.directory / "province.json"
    data = json.loads(path.read_bytes())
    data["release"]["mode"] = "production"
    path.write_text(json.dumps(data))
    spec = province.datasets()["fixture"]
    spec.status = "enabled"
    spec.save()


class Endpoint:
    """Run the actual gate on synthetic target and companion traffic."""
    def __init__(self, page, province, gate, *, total=4, companion=False, failure=None, status=200,
                 media="application/json"):
        self.page, self.gate, self.origin = page, gate, province.origin
        self.page.page = page
        self.total, self.failure, self.status, self.media = total, failure, status, media
        self.companion = companion
        self.routes, self.calls = [], []
        self.times = []
        self.hold = False

    async def invoke(self, request):
        num = request["args"][1]
        self.gate.expect(self.page, request)
        paths = ["/dictionary", request["path"]] if self.companion else [request["path"]]
        for path in paths:
            response = Response(status=self.status, payload={"status": 0, "data": {
                "current": num, "size": 1, "records": [{"value": num}], "total": self.total}}, hold=self.hold)
            response.headers = {"content-type": self.media}
            if self.media == "text/html":
                response.payload = b'<form><input type="password"></form>'
            native = Request(self.origin + path, response=response)
            native.frame = self.page

            async def no_response(route_request=native):
                route_request.failure = self.failure
                return None

            if self.failure:
                native.response = no_response

            def sending(url=path, page_num=num):
                self.calls.append((url, page_num))
                self.times.append(self.gate.clock())

            route = Route(native, before=sending)
            self.routes.append((route, response))
            asyncio.create_task(self.page.context.handler(route))
        await asyncio.sleep(0)


class ProductionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.province, self.plan = profile(self.root, pages=(2,))
        self.data = self.root / "production"
        env = patch.dict(os.environ, PMOS_DATA=str(self.data))
        env.start()
        self.addCleanup(env.stop)
        self.instance = self.province.instance()
        self.page = Page()
        self.page.is_closed = lambda: False

    async def handoff(self, budget):
        result = await sample(self.province, self.plan, self.root, total=4)
        self.assertTrue(result["completed_all"], result)
        set_production(self.province)
        return approve(self.province, self.root, budget)

    def ledger(self):
        return Ledger(self.instance / "ledger.sqlite3")

    def bind(self, engine, **kwargs):
        stopped = asyncio.Event()
        log = ProductionLog(engine.ledger, "unit")
        gate = production.ProductionGate(self.page, engine, log, stopped, dataset_paths={"/sample-data", "/outside"},
                                         background_paths=(), telemetry_paths=())
        native = Endpoint(self.page, self.province, gate, **kwargs)
        engine.transport = production.ProductionTransport(native, gate)
        return gate, native

    async def test_handoff_reuses_sparse_sample_and_recovers_cursor_after_restart(self):
        report = await self.handoff(1)
        frozen = self.instance / "evidence/sampling-ledger.sqlite3"
        self.assertEqual(hashlib.sha256(frozen.read_bytes()).hexdigest(), report["sampling_ledger_sha256"])
        self.assertEqual(report["tombstones"], 1)
        with closing(self.ledger()) as ledger:
            receipt = ledger.handoff()
        attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), self.page))
        natives = []

        def factory(page, province, gate):
            native = Endpoint(page, province, gate)
            natives.append(native)
            return native

        with patch.object(production, "ComponentSampler", side_effect=factory):
            result = await asyncio.wait_for(production.accept(self.province, receipt, attach=attach,
                                            stopped=asyncio.Event(), decoder=DECODER, browser_guard=fake_guard), timeout=8)
            self.assertEqual(result["attempts"], 1)
            self.assertEqual(result["status"]["phase"], "handoff_request_budget_exhausted")
            with closing(self.ledger()) as ledger:
                ledger.extend_handoff(3, APPROVAL)
            result = await asyncio.wait_for(production.accept(self.province, receipt, attach=attach,
                                            stopped=asyncio.Event(), decoder=DECODER, browser_guard=fake_guard), timeout=8)
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(natives[0].calls, [("/sample-data", 1)])
        self.assertEqual(natives[1].calls, [("/sample-data", 3), ("/sample-data", 4)])
        times = natives[0].times + natives[1].times
        self.assertTrue(all(native.gate.max_inflight == 1 for native in natives))
        self.assertTrue(all(right - left >= .19 for left, right in zip(times, times[1:])))
        with closing(self.ledger()) as ledger:
            self.assertEqual(ledger.task("fixture", TRIAL, "")["reason"], "pages=4,records=4")
            self.assertEqual(ledger.attempts_since_handoff(), 3)
        self.assertEqual(len(list((self.instance / "original").rglob("*.json"))), 4)

    async def test_budget_exits_even_when_companion_took_last_slot(self):
        await self.handoff(1)
        with closing(self.ledger()) as ledger:
            receipt = ledger.handoff()
        attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), self.page))
        natives = []

        def factory(page, province, gate):
            native = Endpoint(page, province, gate, companion=True)
            natives.append(native)
            return native

        with patch.object(production, "ComponentSampler", side_effect=factory):
            result = await asyncio.wait_for(production.accept(self.province, receipt, attach=attach,
                                            stopped=asyncio.Event(), decoder=DECODER, browser_guard=fake_guard), timeout=3)
        self.assertEqual(result["attempts"], 1)
        self.assertIsNone(result["block"])
        self.assertEqual(result["status"]["phase"], "handoff_request_budget_exhausted")
        self.assertEqual(natives[0].calls, [("/dictionary", 1)])
        with closing(self.ledger()) as ledger:
            self.assertEqual(ledger.last_attempt("collect")["outcome"], "not_sent")
            self.assertEqual(ledger.task("fixture", TRIAL, "")["status"], "pending")
            outcomes = [tuple(row) for row in ledger.db.execute("SELECT path,charged,outcome FROM production_requests ORDER BY sequence")]
        self.assertEqual(outcomes, [("/dictionary", 1, "finished"), ("/sample-data", 0, "not_sent")])

    async def late_companion(self, *, next_attempt=False, cancel=False, write_failure=False):
        await self.handoff(20)
        engine = production.ProductionEngine(self.province, ACCOUNT, DECODER)
        self.addCleanup(engine.release)
        gate, native = self.bind(engine, total=1)
        spec = self.province.datasets()["fixture"]
        engine.ledger.seed(spec.id, ["2026-02-01", "2026-02-02"])
        late = Route(Request(self.province.origin + "/late-dictionary"))
        late.request.frame = self.page
        queued, resume = asyncio.Event(), asyncio.Event()
        waiter = None
        spacing, invoke = gate._spacing, native.invoke

        async def pause_waiter():
            if asyncio.current_task() is waiter:
                queued.set()
                await resume.wait()
                return True
            return await spacing()

        async def queue_after_drain(*_):
            nonlocal waiter
            if waiter is None:
                # send() has drained the completed target and is reading the
                # page before finally clearing the attempt.
                waiter = asyncio.create_task(gate.handle(late))
                await queued.wait()

        async def second_target(request):
            self.assertNotEqual(gate.attempt, first)
            if cancel:
                waiter.cancel()
            else:
                resume.set()
            await waiter
            await invoke(request)

        gate._spacing = pause_waiter
        with patch.object(production, "_alarm", side_effect=queue_after_drain):
            async with gate:
                await engine.collect(spec, "2026-02-01")
                first = engine.ledger.last_attempt("collect")["id"]
                self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "success")
                self.assertIsNone(gate.attempt)
                if next_attempt:
                    await asyncio.sleep(engine.spacing_wait("collect") + .01)
                    native.invoke = second_target
                    await engine.collect(spec, "2026-02-02")
                    second = engine.ledger.last_attempt("collect")
                    self.assertEqual(second["outcome"], "success")
                    self.assertEqual([tuple(row) for row in engine.ledger.db.execute(
                        "SELECT path,charged,outcome FROM production_requests WHERE attempt_id=?", (second["id"],)
                    )], [("/sample-data", 1, "finished")])
                else:
                    original_path = gate.log.path
                    if write_failure:
                        gate.log.path = original_path.parent  # An actual file open fails, even as root.
                    try:
                        resume.set()
                        await waiter
                    finally:
                        gate.log.path = original_path

        self.assertEqual((late.continue_calls, late.abort_calls), (0, 1))
        row, = engine.ledger.db.execute(
            "SELECT attempt_id,charged,outcome,reason FROM production_requests WHERE path='/late-dictionary'")
        self.assertEqual(tuple(row), (None, 0, "not_sent", "production_request_after_attempt"))
        self.assertEqual(engine.ledger.attempts_since_handoff(), 1 + next_attempt)
        events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
        self.assertFalse(any(event["event"] == "business_request" and event.get("path") == "/late-dictionary"
                             for event in events))
        if write_failure:
            self.assertEqual(engine.state.blocked()["reason"], "observation_evidence_write_failed")
        else:
            self.assertIsNone(engine.state.blocked())
            event, = [event for event in events if event.get("path") == "/late-dictionary"]
            self.assertEqual((event["event"], event["official_attempt_id"], event["reason"]),
                             ("business_aborted", None, "production_request_after_attempt"))

    async def test_waiting_companion_is_not_sent_after_attempt_finishes(self):
        await self.late_companion()

    async def test_waiting_companion_never_charges_next_attempt(self):
        await self.late_companion(next_attempt=True)

    async def test_cancelled_companion_is_not_attached_to_next_attempt(self):
        await self.late_companion(next_attempt=True, cancel=True)

    async def test_real_evidence_file_failure_on_late_companion_still_blocks(self):
        await self.late_companion(write_failure=True)

    async def test_site_outages_are_uncharged_and_recovery_is_automatic(self):
        await self.handoff(3)
        now = [1000.0]
        engine = production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=lambda: now[0])
        self.addCleanup(engine.release)
        engine.state.set_control(collect=True)
        gate, native = self.bind(engine, failure="net::ERR_SSL_PROTOCOL_ERROR")
        async with gate:
            for number, failure in enumerate(("net::ERR_SSL_PROTOCOL_ERROR", "net::ERR_CONNECTION_REFUSED",
                                              "net::ERR_TIMED_OUT", "net::ERR_EMPTY_RESPONSE"), 1):
                native.failure = failure
                await engine.tick()
                wait = retry_state(engine.ledger.db, now[0])
                self.assertEqual(wait["failures"], number)
                self.assertGreaterEqual(wait["retry_at"] - now[0], RETRY_MIN_SECONDS)
                self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
                self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "not_sent")
                self.assertIsNone(engine.state.blocked())
                await engine.tick()
                self.assertEqual(len(native.calls), number)
                now[0] = wait["retry_at"]
            native.failure = None
            await engine.tick()
        self.assertIsNone(retry_state(engine.ledger.db, now[0]))
        self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "success")

    async def test_retry_window_stops_at_bound_without_setting_a_block(self):
        await self.handoff(2)
        now = [1000.0]
        engine = production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=lambda: now[0])
        self.addCleanup(engine.release)
        engine.state.set_control(collect=True)
        gate, native = self.bind(engine, failure="net::ERR_EMPTY_RESPONSE")
        async with gate:
            for _ in range(RETRY_MAX_ATTEMPTS + 1):
                await engine.tick()
                retry = retry_state(engine.ledger.db, now[0])
                if retry["exhausted"]:
                    break
                now[0] = retry["retry_at"]
            await engine.tick()
        self.assertTrue(retry["exhausted"])
        self.assertLessEqual(len(native.calls), RETRY_MAX_ATTEMPTS)
        self.assertEqual(len(native.calls), retry["failures"])
        self.assertIsNone(engine.state.blocked())

    async def test_unlimited_seeds_the_year_and_crosses_midnight_idempotently(self):
        await self.handoff(1)
        spec = self.province.datasets()["fixture"]
        spec.period["start"] = "2025-12-01"
        spec.save()
        engine = production.ProductionEngine(self.province, ACCOUNT, DECODER)
        self.addCleanup(engine.release)
        with patch("pmos.engine.today", return_value=date(2026, 1, 19)):
            engine.seed()
            self.assertEqual(engine.ledger.summary(), {"fixture": {"pending": 1}})
            engine.ledger.unlimit_handoff("annual", APPROVAL)
            engine.seed()
            self.assertEqual(engine.ledger.summary(), {"fixture": {"pending": 19}})
        with patch("pmos.engine.today", return_value=date(2026, 1, 20)):
            engine.seed()
            engine.seed()
        self.assertEqual(engine.ledger.oldest_task_period("fixture"), "2026-01-01")
        self.assertEqual(engine.ledger.summary(), {"fixture": {"pending": 20}})
        self.assertIsNotNone(engine.ledger.task("fixture", TRIAL, ""))
        self.assertEqual(engine.ledger.attempts_since_handoff(), 0)

    async def test_existing_idle_keeper_shares_budget_and_health_uses_wire_counts(self):
        plan_value = json.loads(self.plan.read_text())
        plan_value["tasks"][0]["page"] = 1
        self.plan.write_text(json.dumps(plan_value))
        await sample(self.province, self.plan, self.root, total=4)
        set_production(self.province)
        approve(self.province, self.root, 3, keepalive_dataset="fixture", keepalive_period=TRIAL)
        now = [1000.0]
        engine = production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=lambda: now[0])
        self.addCleanup(engine.release)
        engine.state.set_control(paused=True)
        gate, native = self.bind(engine, companion=True)
        gate.clock = engine.clock
        gate.sleep = lambda delay: self.advance(now, delay)
        async with gate:
            await engine.tick()
            self.assertEqual(native.calls, [("/dictionary", 1), ("/sample-data", 1)])
            now[0] += engine.policy.renew_after_idle_seconds - 1
            await engine.tick()
        self.assertEqual(engine.ledger.last_attempt("keepalive")["outcome"], "success")
        self.assertEqual(engine.ledger.attempts_since_handoff(), 2)
        snapshot = health(self.instance, "jilin", "active", now=now[0], production=True)
        self.assertTrue(snapshot["instance_exists"])
        self.assertEqual(snapshot["requests_last_hour"], 2)
        self.assertEqual(snapshot["attempts_used"], 2)
        self.assertIsNotNone(snapshot["last_keepalive_at"])

    async def advance(self, clock, delay):
        clock[0] += delay + 1e-6
        await asyncio.sleep(0)

    async def test_sensitive_http_login_and_post_header_failures_stop(self):
        await self.handoff(20)
        engine = production.ProductionEngine(self.province, ACCOUNT, DECODER)
        self.addCleanup(engine.release)
        cases = [(code, {}, f"observation_http_{code}") for code in (401, 403, 412, 429)]
        cases += [(200, {"media": "text/html"}, "production_auth_html"),
                  (200, {}, "observation_login_form"), (200, {}, "observation_captcha"),
                  (200, {}, "observation_unknown_request")]
        for i, (code, kwargs, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                log = ProductionLog(engine.ledger, str(i))
                gate = production.ProductionGate(self.page, engine, log, asyncio.Event(), dataset_paths={"/sample-data"},
                                                 background_paths=(), telemetry_paths=())
                native = Endpoint(self.page, self.province, gate, status=code, **kwargs)
                self.page.flags = {"login_form": True} if reason == "observation_login_form" else (
                    {"captcha": True} if reason == "observation_captcha" else {})
                native.hold = reason == "observation_unknown_request"
                gate.timeout = 0.04
                gate.last_end = None
                engine.transport = production.ProductionTransport(native, gate)
                engine.state.set_control(collect=True)
                await asyncio.sleep(.21)
                async with gate:
                    if self.page.flags:
                        await production._alarm(self.page, self.province, gate)
                    else:
                        # Each subcase observes a fresh identity.
                        with self.assertRaises(Fault):
                            await engine.collect(self.province.datasets()["fixture"], f"2026-02-{i + 1:02}")
                self.assertEqual(engine.state.blocked()["reason"], reason)
                self.assertIsNone(retry_state(engine.ledger.db, engine.clock()))
                engine.state.clear_block(reason)

    async def test_handoff_refuses_old_locks_pending_rows_and_nonempty_target(self):
        await sample(self.province, self.plan, self.root)
        set_production(self.province)
        source = sample_instance(self.province, self.root)
        with observation_owner(source), self.assertRaisesRegex(ValueError, "sampling_owner_still_active"):
            approve(self.province, self.root, 3)
        with closing(Ledger(source / "ledger.sqlite3")) as ledger:
            ledger._write("UPDATE sampling_requests SET outcome='pending'")
            with self.assertRaisesRegex(ValueError, "sampling_handoff_unsettled"):
                approve(self.province, self.root, 3)
            ledger._write("UPDATE sampling_requests SET outcome='finished'")
        with patch.object(Ledger, "grant_handoff", side_effect=ValueError("handoff_requires_a_fresh_ledger")):
            with self.assertRaisesRegex(ValueError, "handoff_requires_a_fresh_ledger"):
                approve(self.province, self.root, 3)
        self.assertFalse(self.instance.exists())
        approve(self.province, self.root, 3)
        with self.assertRaisesRegex(ValueError, "production_fresh_instance_required"):
            approve(self.province, self.root, 3)

    async def test_lifecycle_uses_two_distinct_nonempty_periods_and_git_worktree(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git required to make synthetic province worktree")
        checkout = self.root / "checkout"
        checkout.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "province/jilin-adapt", str(checkout)], check=True)
        province, path = profile(checkout / "pmos", pages=(1,))
        for period, empty in ((TRIAL, False), ("2026-01-20", True), ("2026-01-21", False)):
            plan_value = json.loads(path.read_text())
            plan_value["tasks"][0]["period"] = period
            path.write_text(json.dumps(plan_value))
            result = await sample(province, path, self.root, empty=empty)
            self.assertTrue(result["completed_all"], result)
            if empty:
                summary = production_lifecycle.promote(checkout, province.id, [sample_instance(province, self.root)],
                                                       ACCOUNT, decoder=DECODER)
                self.assertEqual(summary["changed"], {"fixture": "sampled"})
        source = sample_instance(province, self.root)
        summary = production_lifecycle.promote(checkout, province.id, [source], ACCOUNT, enable=["fixture"], decoder=DECODER)
        self.assertEqual(summary["changed"], {"fixture": "enabled"})
        history = province.datasets()["fixture"].history
        self.assertEqual([note["result"] for note in history if note["event"] == "sample_ok"], ["saved", "empty", "saved"])
        self.assertEqual(production_lifecycle.promote(checkout, province.id, [source], ACCOUNT, decoder=DECODER)["changed"], {})
        (checkout / "pmos/RELEASE.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "lifecycle_province_worktree_required"):
            production_lifecycle.promote(checkout, province.id, [source], ACCOUNT, decoder=DECODER)
