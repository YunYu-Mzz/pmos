"""The CDP guard keeps a real protection stop distinct from cleanup failures."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from observation_helpers import CDPSession, Page, Request, Response, Route
from pmos import production
from pmos.browser.observation import province_owner
from pmos.browser.sampling import GUARD_REQUEST_GONE, SampleGate, _cdp_error_category, _GuardRequest, _GuardRequests, guard_browser
from pmos.production_accounting import ProductionLog
from test_production_reopen import DAY, PREVIOUS, ProductionCollectionFixture


def pause(session, name, *, status=200, network_event=None, network_fields=None, **fields):
    network_id = f"net-{name}"
    session.emit("Network.requestWillBeSent", {"requestId": network_id})
    if network_event:
        session.emit(network_event, {"requestId": network_id, **(network_fields or {})})
    session.emit("Fetch.requestPaused", {"requestId": name, "networkId": network_id, "responseStatusCode": status, **fields})


def pause_route(session, gate, name, *, path="/portal", kind="Document", method="GET", status=200):
    pause(session, name, status=status, resourceType=kind,
          request={"url": gate.origin + path, "method": method})


class BrowserGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def gate(self, *commands):
        page = Page()
        gate = SampleGate(page, "https://example.invalid", self.root, max_business_requests=5, dataset_paths={"/data"})
        return gate, CDPSession(page, *commands)

    def events(self, gate):
        return [json.loads(line) for line in gate.log.path.read_text().splitlines()]

    async def test_active_continue_failure_blocks_and_records_request_id(self):
        gate, session = self.gate("Fetch.continueRequest")
        async with guard_browser(gate.page, gate), gate:
            session.emit("Fetch.requestPaused", {"requestId": "unrelated", "responseStatusCode": 200})
            await gate.wait_idle()
            self.assertTrue(gate.blocked)
        self.assertEqual(gate.reason, "sampling_browser_guard_failed")
        failure, = [event for event in self.events(gate) if event["event"] == gate.reason]
        self.assertEqual((failure["guard_phase"], failure["cdp_method"], failure["request_id"]),
                         ("allow", "Fetch.continueRequest", "unrelated"))

    async def test_client_aborted_cdp_id_can_be_cleaned_up_while_gate_is_active(self):
        gate, session = self.gate("Fetch.continueRequest")
        async with guard_browser(gate.page, gate), gate:
            session.emit("Fetch.requestPaused", {"requestId": "aborted", "responseErrorReason": "BlockedByClient"})
            await gate.wait_idle()
            self.assertFalse(gate.closed)
        cleanup, = [event for event in self.events(gate) if event["event"] == "sampling_browser_guard_cleanup_error"]
        self.assertEqual((cleanup["cdp_method"], cleanup["request_id"], cleanup["stop_reason"]),
                         ("Fetch.continueRequest", "aborted", None))

    async def test_active_redirect_rejection_failure_remains_a_block(self):
        gate, session = self.gate("Fetch.failRequest")
        redirect = {"requestId": "redirect", "responseStatusCode": 302, "resourceType": "XHR",
                    "request": {"method": "POST", "url": gate.origin + "/data"}}
        async with guard_browser(gate.page, gate), gate:
            session.emit("Fetch.requestPaused", redirect)
            await gate.wait_idle()
            self.assertTrue(gate.blocked)
        self.assertEqual(gate.reason, "sampling_redirect_refused")
        failure, = [event for event in self.events(gate) if event["event"] == "sampling_browser_guard_failed"]
        self.assertEqual((failure["guard_phase"], failure["cdp_method"], failure["request_id"]),
                         ("intercept", "Fetch.failRequest", "redirect"))

    async def test_total_budget_guard_refuses_the_unguarded_hop_of_an_asset_redirect(self):
        gate, session = self.gate()
        event = {"requestId": "asset", "responseStatusCode": 302, "resourceType": "Stylesheet",
                 "request": {"method": "GET", "url": gate.origin + "/asset.css"}}
        async with guard_browser(gate.page, gate, all_redirects=True), gate:
            session.emit("Fetch.requestPaused", event)
            await gate.wait_idle()
        self.assertEqual(gate.reason, "sampling_redirect_refused")
        self.assertIn(("Fetch.failRequest", {"requestId": "asset", "errorReason": "BlockedByClient"}), session.calls)

    async def test_prior_stop_survives_disable_and_detach_errors(self):
        gate, session = self.gate("Fetch.failRequest", "Fetch.disable", "detach")
        async with guard_browser(gate.page, gate), gate:
            gate.stop("sampling_interrupted", block=False)
            session.emit("Fetch.requestPaused", {"requestId": "redirect-after-stop", "responseStatusCode": 302,
                         "resourceType": "XHR", "request": {"method": "POST", "url": gate.origin + "/data"}})
        self.assertFalse(gate.blocked)
        self.assertEqual(gate.reason, "sampling_interrupted")
        self.assertEqual([(event["guard_phase"], event["cdp_method"], event["stop_reason"])
                          for event in self.events(gate) if event["event"] == "sampling_browser_guard_cleanup_error"],
                         [("intercept", "Fetch.failRequest", gate.reason), ("cleanup", "Fetch.disable", gate.reason),
                          ("detach", "detach", gate.reason)])
        self.assertIn(("Network.setBypassServiceWorker", {"bypass": False}), session.calls)

    async def test_detach_failure_without_prior_stop_still_blocks(self):
        gate, session = self.gate("detach")
        async with guard_browser(gate.page, gate), gate:
            pass
        self.assertTrue(gate.blocked)
        self.assertEqual(gate.reason, "sampling_browser_guard_failed")
        failure, = [event for event in self.events(gate) if event["event"] == gate.reason]
        self.assertEqual((failure["guard_phase"], failure["cdp_method"]), ("detach", "detach"))

    def test_fulfill_uses_the_same_terminal_request_classification(self):
        # There is no Fetch.fulfillRequest call in the production guard. If a
        # caller uses it, only this command's expired ID or a terminal event qualifies.
        command = "Fetch.fulfillRequest"
        event = {"requestId": "fetch-id", "responseStatusCode": 200}
        error = RuntimeError("CDPSession.send: Protocol error (Fetch.fulfillRequest): Invalid InterceptionId.")
        self.assertEqual(_GuardRequests.gone(event, _GuardRequest(1), command, error), "invalid_interception_id")
        self.assertIsNone(_GuardRequests.gone(event, _GuardRequest(1), "Fetch.failRequest", error))
        finished = _GuardRequest(1, "network_finished")
        self.assertEqual(_GuardRequests.gone(event, finished, command, RuntimeError()), "network_finished")
        self.assertIsNone(_GuardRequests.gone(event, finished, command, TimeoutError()))
        self.assertIsNone(_GuardRequests.gone(event, _GuardRequest(1), command, RuntimeError(
            "different error, see https://example.invalid/?hint=Invalid InterceptionId")))

    def test_cdp_diagnoses_only_fixed_messages(self):
        command = "Fetch.continueRequest"
        cases = {
            "CDPSession.send: Protocol error (Fetch.continueRequest): Invalid InterceptionId.": "invalid_interception_id",
            "Protocol error (Fetch.continueRequest): Session closed. Most likely the page has been closed.": "session_closed",
            "CDPSession.send: Target page, context or browser has been closed": "target_closed",
            "unexpected: https://example.invalid/?message=Invalid InterceptionId": "other",
        }
        for message, expected in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(_cdp_error_category(command, RuntimeError(message)), expected)


class ProductionBrowserGuardFixture(ProductionCollectionFixture):
    @asynccontextmanager
    async def worker(self, invoke, *failing):
        with province_owner(self.province_id):
            engine = self.engine()
            engine.acquire()
            try:
                page = Page()
                page.page = page
                log = ProductionLog(engine.ledger, f"guard-{self.clock}")
                gate = production.ProductionGate(page, engine, log, asyncio.Event(),
                    dataset_paths={spec.request["path"] for spec in self.province.datasets().values()},
                    background_paths=(), telemetry_paths=())
                session = CDPSession(page, *failing)
                native = SimpleNamespace(invoke=lambda request: invoke(request, gate, session))
                engine.transport = production.ProductionTransport(native, gate)
                async with guard_browser(page, gate), gate:
                    yield engine, gate, session
                self.assertFalse(any(session.listeners.values()))
            finally:
                engine.release()

    def target(self, request, gate):
        response = Response(payload={"status": 0, "data": [{"value": 7}]})
        response.headers = {"content-type": "application/json"}
        actual = Request(gate.origin + request["path"], body=request["match_request_body"], response=response)
        actual.frame = gate.page
        actual.post_data_json = json.loads(actual.post_data)
        gate.expect(gate.page, request)
        route = Route(actual, before=lambda: self.wire.append((request["path"], request["args"][0])))
        return actual, route


class ProductionBrowserGuardTests(ProductionBrowserGuardFixture, unittest.IsolatedAsyncioTestCase):
    async def test_entry_auxiliary_continue_errors_retry_only_the_proven_unsent_target(self):
        self.fixture("AA", [DAY])
        failures = iter((("/", "Document"), ("/pxf-settlement-outnetpub/", "Document"), ("/entry.js", "Script")))

        async def invoke(request, gate, session):
            if (entry := next(failures, None)) is None:
                _, route = self.target(request, gate)
                return await gate.handle(route)
            path, kind = entry
            async with gate.navigation("entry", request):
                pause(session, path, resourceType=kind, request={"url": gate.origin + path, "method": "GET"},
                      network_event="Network.loadingFinished" if kind == "Script" else None)
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            for _ in range(3):
                self.assertEqual(await engine.tick(), 1)
                self.assertTrue(gate.awaiting_target_reopen)
                self.assertFalse(self.state.blocked())
                self.assertEqual(engine.dataset_holds(), {})
                self.assertFalse(engine.ledger.consumed("AA", DAY))
                self.assertEqual(engine.ledger.task("AA", DAY)["status"], "pending")
                self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
                self.clock += 1
            await engine.tick()
            events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            self.assertEqual([(item["entry_route_category"], item["error_category"], item["termination"])
                              for item in events if item["event"] == GUARD_REQUEST_GONE],
                             [("document", "other", None), ("document", "other", None), ("static", "other", "network_finished")])
            self.assertEqual([item["failures_last_hour"] for item in events
                              if item["event"] == "production_browser_guard_request_gone_count"], [1, 2, 3])
            self.assertNotIn("request no longer exists", gate.log.path.read_text())
        self.assertIsNone(self.state.blocked())
        self.assertEqual([row["outcome"] for row in self.entries("attempts")], ["not_sent"] * 3 + ["success"])
        self.assertEqual(self.wire, [("/data/AA", DAY)])

    async def test_entry_auxiliary_error_after_a_finished_business_request_requires_review(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                response = Response(payload={"status": 0, "data": []})
                response.headers = {"content-type": "application/json"}
                actual = Request(gate.origin + "/menu-config", response=response)
                actual.frame = gate.page
                await gate.handle(Route(actual))
                pause_route(session, gate, "static", path="/entry.css", kind="Stylesheet")
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            await engine.tick()
            self.assertEqual(gate.reason, "sampling_browser_guard_failed")
            self.assertTrue(gate.blocked)
            self.assertTrue(engine.ledger.consumed("AA", DAY))
        wire, = self.entries("production_requests")
        self.assertEqual((wire["path"], wire["outcome"], wire["charged"]), ("/menu-config", "finished", 1))

    async def test_unproved_entry_business_guard_failure_still_blocks(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                pause_route(session, gate, "query", kind="XHR", path="/menu-config", method="POST")
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            await engine.tick()
            self.assertTrue(gate.blocked)
        self.assertEqual(self.state.blocked()["reason"], "sampling_browser_guard_failed")

    async def test_closed_cdp_session_does_not_reopen_the_gate(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            send = session.send

            async def closed(method, params=None):
                if method == "Fetch.continueRequest":
                    raise RuntimeError("CDPSession.send: Protocol error (Fetch.continueRequest): Session closed.")
                return await send(method, params)

            session.send = closed
            async with gate.navigation("entry", request):
                pause_route(session, gate, "document")
                await gate.wait_idle()

        async with self.worker(invoke) as (engine, gate, _):
            await engine.tick()
            self.assertTrue(gate.blocked)
            self.assertIn('"error_category": "session_closed"', gate.log.path.read_text())
            self.assertNotIn("Session closed.", gate.log.path.read_text())

    async def test_entry_auxiliary_failure_does_not_hide_an_inflight_business_request(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                response = Response(hold=True)
                actual = Request(gate.origin + "/menu-config", response=response)
                actual.frame = gate.page
                route = Route(actual)
                gate._spawn(gate.handle(route))
                await asyncio.wait_for(route.continued.wait(), 1)
                pause_route(session, gate, "static", path="/entry.css", kind="Stylesheet")
                await gate.stopped.wait()
                response.ended.set()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            await engine.tick()
            self.assertTrue(gate.blocked)
            self.assertEqual(gate.reason, "sampling_browser_guard_failed")
            self.assertTrue(engine.ledger.consumed("AA", DAY))

    async def test_cancelled_navigation_fails_only_one_attempt_and_never_resends(self):
        self.write_spec("AA")
        self.write_spec("BB")
        self.handoff({"AA": [DAY], "BB": [DAY]})

        async def invoke(request, gate, session):
            if request["path"] == "/data/AA":
                async with gate.navigation("entry", request):
                    pause(session, "old-page", network_event="Network.loadingFailed", network_fields={"canceled": True})
                    await gate.wait_idle()
                    route = Route(Request(gate.origin + "/next.js", method="GET", resource_type="script"))
                    await gate.handle(route)
                    self.assertEqual((route.continue_calls, route.abort_calls), (0, 1))
            else:
                _, route = self.target(request, gate)
                await gate.handle(route)

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, session):
            self.assertEqual(await engine.tick(), 1)
            self.assertTrue(gate.awaiting_target_reopen)
            self.assertFalse(self.state.blocked())
            self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
            # The next task may proceed; the failed target never goes on wire.
            self.clock += 1
            await engine.tick()
            await engine.tick()
            self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
            events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            failure, = [item for item in events if item["event"] == GUARD_REQUEST_GONE]
            self.assertEqual((failure["stage"], failure["cdp_method"], failure["error_type"], failure["termination"]),
                             ("entry", "Fetch.continueRequest", "RuntimeError", "network_cancelled"))
            self.assertNotIn("request no longer exists", json.dumps(events))
            self.assertEqual([params["requestId"] for method, params in session.calls if method == "Fetch.continueRequest"],
                             ["old-page"])
        self.assertFalse(self.state.blocked())
        failed, saved = self.entries("attempts")
        self.assertEqual((failed["outcome"], failed["reason"], saved["outcome"]), ("failed", GUARD_REQUEST_GONE, "success"))
        self.assertEqual(self.task("AA", DAY)["status"], "failed")
        self.assertEqual(self.task("BB", DAY)["status"], "saved")
        self.assertEqual(self.wire, [("/data/BB", DAY)])

    async def test_fourth_failure_stops_within_the_rolling_hour_even_after_restart(self):
        await self.threshold(3599, should_block=True)

    async def test_failure_at_the_left_boundary_leaves_the_rolling_hour(self):
        await self.threshold(3600, should_block=False)

    async def threshold(self, fourth_at, *, should_block):
        names = ("AA", "BB", "CC", "DD", "EE")
        for name in names:
            self.write_spec(name)
        self.handoff({name: [DAY] for name in names})

        async def invoke(request, gate, session):
            label = request["path"].split("/")[-1]
            async with gate.navigation("entry", request):
                pause_route(session, gate, label, path="/entry.js", kind="Script")
                await gate.wait_idle()

        start = self.clock
        for index, offset in enumerate((0, 60, 120, fourth_at)):
            self.clock = start + offset
            async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
                await engine.tick()
                self.assertEqual(gate.blocked, index == 3 and should_block)
                self.assertFalse(engine.ledger.consumed("AA", DAY))
                if gate.blocked:
                    self.assertEqual(self.state.blocked()["reason"], production.GUARD_REQUEST_GONE_LIMIT)
                    await engine.tick()  # The fifth item is still pending.
        self.assertEqual([(row["outcome"], row["reason"]) for row in self.entries("attempts")],
                         [("not_sent", GUARD_REQUEST_GONE)] * 4)
        self.assertEqual(self.task("AA", DAY)["status"], "pending")
        self.assertEqual(self.task("EE", DAY)["status"], "pending")

    async def test_only_the_cancelled_routed_request_is_settled_and_still_charged(self):
        self.write_spec("AA")
        self.handoff({"AA": [DAY, PREVIOUS]})
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                async def invoke(request, gate, session):
                    actual, route = self.target(request, gate)

                    async def response():
                        pause(session, "cancelled-target", network_event="Network.loadingFailed", network_fields={"canceled": True})
                        await gate.stopped.wait()
                        actual.failure = "net::ERR_ABORTED" if confirmed else None
                        return None

                    actual.response = response
                    # The route callback is independent of the cancelled UI action.
                    gate._spawn(gate.handle(route))

                async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
                    await engine.tick()
                    wire = engine.ledger.db.execute("SELECT * FROM production_requests ORDER BY rowid DESC").fetchone()
                    self.assertEqual(wire["charged"], 1)
                    self.assertEqual(wire["outcome"], "stopped" if confirmed else "unknown")
                    self.assertEqual(wire["reason"], GUARD_REQUEST_GONE if confirmed else "observation_unknown_request")
                    self.assertEqual(engine.ledger.attempts_since_handoff(), 1 if confirmed else 2)
                    self.assertEqual(gate.blocked, not confirmed)
                    self.assertTrue(engine.ledger.consumed("AA", DAY if confirmed else PREVIOUS))
                    records = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
                    end, = [item for item in records if item["event"] == "business_response"
                            and item["run"] == gate.log.run]
                    self.assertEqual(end["outcome"], wire["outcome"])
                self.clock += 1
        self.assertCountEqual(self.wire, [("/data/AA", DAY), ("/data/AA", PREVIOUS)])

    async def test_fail_request_after_redirect_cancelled_ends_only_the_attempt(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                pause(session, "redirect", status=302, network_event="Network.loadingFailed", network_fields={"canceled": True},
                      request={"url": gate.origin + "/fixture", "method": "POST"}, resourceType="XHR")
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.failRequest") as (engine, gate, session):
            await engine.tick()
            self.assertEqual(gate.reason, GUARD_REQUEST_GONE)
            self.assertFalse(gate.blocked)
            self.assertEqual(session.calls.count(("Fetch.failRequest", {"requestId": "redirect", "errorReason": "BlockedByClient"})), 1)
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", GUARD_REQUEST_GONE))

    async def test_exact_invalid_interception_id_is_enough_without_a_network_id(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            send = session.send

            async def expire(method, params=None):
                if method == "Fetch.continueRequest":
                    raise RuntimeError("CDPSession.send: Protocol error (Fetch.continueRequest): Invalid InterceptionId.")
                return await send(method, params)

            session.send = expire
            session.emit("Fetch.requestPaused", {"requestId": "expired", "responseStatusCode": 200})
            await gate.wait_idle()

        async with self.worker(invoke) as (engine, gate, _):
            await engine.tick()
            self.assertTrue(gate.awaiting_target_reopen)
            self.assertNotIn("Invalid InterceptionId", gate.log.path.read_text())
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", GUARD_REQUEST_GONE))

    async def test_late_cancellation_from_an_old_request_does_not_fail_the_new_attempt(self):
        self.fixture("AA", [DAY, PREVIOUS])

        async def invoke(request, gate, session):
            if not self.wire:
                session.emit("Network.requestWillBeSent", {"requestId": "old-net"})
            else:
                session.emit("Network.loadingFinished", {"requestId": "old-net"})
                session.emit("Fetch.requestPaused", {"requestId": "old", "networkId": "old-net", "responseStatusCode": 200})
                await gate.wait_idle()
            _, route = self.target(request, gate)
            await gate.handle(route)

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            await engine.tick()
            self.clock += 1
            await engine.tick()
            self.assertFalse(gate.closed)
            events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            cleanup, = [item for item in events if item["event"] == "sampling_browser_guard_cleanup_error"]
            first, second = engine.ledger.db.execute("SELECT id FROM attempts ORDER BY id").fetchall()
            self.assertEqual((cleanup["request_attempt"], cleanup["official_attempt_id"], cleanup["termination"]),
                             (first[0], second[0], "network_finished"))
        self.assertCountEqual([row["outcome"] for row in self.entries("attempts")], ["success", "success"])

    async def test_an_unproved_second_error_is_not_cleanup_of_the_first_request(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                pause(session, "first", network_event="Network.loadingFailed", network_fields={"canceled": True})
                pause(session, "unrelated")
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            await engine.tick()
            self.assertTrue(gate.blocked)
        self.assertEqual(self.state.blocked()["reason"], "sampling_browser_guard_failed")

    async def test_cancelled_429_still_blocks(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                pause(session, "protected", status=429, network_event="Network.loadingFailed", network_fields={"canceled": True},
                      resourceType="Document", request={"url": gate.origin + "/portal", "method": "GET"})
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, _):
            await engine.tick()
            self.assertTrue(gate.blocked)
            self.assertNotIn(GUARD_REQUEST_GONE, gate.log.path.read_text())


class JilinProductionBrowserGuardTests(ProductionBrowserGuardFixture, unittest.IsolatedAsyncioTestCase):
    province_id = "jilin"

    async def test_cancelled_network_id_does_not_change_jilin(self):
        self.fixture("AA", [DAY])

        async def invoke(request, gate, session):
            async with gate.navigation("entry", request):
                pause(session, "cancelled", network_event="Network.loadingFailed", network_fields={"canceled": True},
                      resourceType="Document", request={"url": gate.origin + "/portal", "method": "GET"})
                await gate.wait_idle()

        async with self.worker(invoke, "Fetch.continueRequest") as (engine, gate, session):
            await engine.tick()
            self.assertTrue(gate.blocked)
            self.assertNotIn(("Network.enable", None), session.calls)
        self.assertEqual(self.state.blocked()["reason"], "sampling_browser_guard_failed")
