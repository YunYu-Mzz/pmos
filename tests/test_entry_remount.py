"""Entry reloads through the production guard and a temporary ledger."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urldefrag, urlsplit

from observation_helpers import Request, Response, Route
from pmos import production
from pmos.browser.entry_remount import STATIC_ASSETS_SLOW
from pmos.browser.sampling import ENTRY_STATIC_INTERCEPTION_GONE, GUARD_FAILED, GUARD_REQUEST_GONE
from pmos.province_registry import GateRegistration
from test_browser_guard import ProductionBrowserGuardFixture
from test_production_reopen import DAY

ROOT_FRAME = "entry-root"
LOADER = "entry-loader"
OLD_LOADER = "prior-loader"
OLD_CHILD = "prior-child"
OLD_CHILD_LOADER = "prior-child-loader"


def entry_document(gate, session, *, path=None, code=200, frame=ROOT_FRAME, previous=False, redirect=False):
    url = urldefrag(gate.page.url)[0] if path is None else gate.origin + path
    request = {"url": url, "method": "GET"}
    if not previous:
        session.emit("Network.requestWillBeSent", {"requestId": LOADER, "loaderId": LOADER, "frameId": frame,
                     "type": "Document", "request": request, **({"redirectResponse": {"status": 302}} if redirect else {})})
    session.emit("Network.responseReceived", {"requestId": LOADER, "response": {"status": code}})
    return {"requestId": "paused-entry", "networkId": LOADER, "frameId": frame,
            "resourceType": "Document", "responseStatusCode": code, "request": request}


def commit_entry(gate, session, loader=LOADER):
    session.emit("Page.frameNavigated", {"frame": {"id": ROOT_FRAME, "loaderId": loader, "url": gate.page.url}})


def asset_started(gate, session, *, loader=LOADER, kind="Script", origin=None, method="GET", cached=False):
    asset = "static-app"
    url = (origin or gate.origin) + "/static/app.js"
    session.emit("Network.requestWillBeSent", {"requestId": asset, "frameId": ROOT_FRAME, "loaderId": loader,
                 "type": kind, "request": {"url": url, "method": method}})
    session.emit("Network.responseReceived", {"requestId": asset, "response": {"status": 200, "fromDiskCache": cached}})
    return asset


def pause_stylesheet(gate, session, name, *, frame=OLD_CHILD, loader=OLD_CHILD_LOADER, **response):
    request = {"url": gate.origin + "/assets/report/styles/shell.css", "method": "GET"}
    session.emit("Network.requestWillBeSent", {"requestId": name, "frameId": frame, "loaderId": loader,
                 "type": "Stylesheet", "request": request})
    session.emit("Fetch.requestPaused", {"requestId": "pause-" + name, "networkId": name, "frameId": frame,
                 "resourceType": "Stylesheet", "request": request, **response})


class EntryRemountTests(ProductionBrowserGuardFixture, unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def remount(self, reload, *, document_path="/", timeout=None, maximum=None, after_reload=None,
                      failing_method="Fetch.continueRequest"):
        entry = document_path + "#/home"

        async def invoke(request, gate, session):
            self.assertIsNotNone(after_reload, "an abandoned reload entered the leaf")
            await after_reload(request, gate)

        with (patch.object(GateRegistration, "plan", lambda _, spec: {"dataset": spec.id, "entry": entry}),
              patch.object(GateRegistration, "same_route", lambda _, url, route, origin: url == origin + route)):
            self.state.write("directory_view_dirty", True)
            async with self.worker(invoke) as (engine, gate, session):
                send = session.send

                async def cdp(method, params=None):
                    if method == "Page.getFrameTree":
                        return {"frameTree": {"frame": {"id": ROOT_FRAME, "loaderId": OLD_LOADER, "url": gate.page.url},
                                "childFrames": [{"frame": {"id": OLD_CHILD, "loaderId": OLD_CHILD_LOADER,
                                                            "parentId": ROOT_FRAME, "url": gate.origin + "/reports"}}]}}
                    if method == failing_method:
                        raise RuntimeError(f"CDPSession.send: Protocol error ({method}): Invalid InterceptionId.")
                    return await send(method, params)

                async def native_reload(*, wait_until, timeout):
                    self.assertEqual(wait_until, "domcontentloaded")
                    await reload(gate, session)

                session.send = cdp
                gate.page.url = gate.origin + entry
                gate.page.main_frame = gate.page
                gate.page.reload = native_reload
                if timeout is not None:
                    gate.timeout = timeout
                if maximum is not None:
                    gate.navigation_registration = replace(gate.navigation_registration, production_entry_remount_max_seconds=maximum)
                yield engine, gate

    async def test_request_gone_does_not_settle_another_inflight_request_without_its_own_proof(self):
        for case in ("owned_document", "owned_asset", "before_commit", "unrelated_id", "ambiguous", "protected"):
            with self.subTest(case=case):
                self.fixture("AA", [DAY])

                async def reload(gate, session):
                    url = gate.origin + "/side-request"
                    start = {"requestId": "old-xhr", "loaderId": OLD_LOADER, "frameId": ROOT_FRAME,
                             "type": "XHR", "request": {"url": url, "method": "POST"}}
                    session.emit("Network.requestWillBeSent", start)
                    if case == "ambiguous":
                        session.emit("Network.requestWillBeSent", {**start, "requestId": "other-xhr"})
                    request = Request(url)
                    request.frame = gate.page

                    async def unavailable():
                        await gate.stopped.wait()
                        request.failure = "net::ERR_ABORTED"
                        return None

                    request.response = unavailable
                    route = Route(request)
                    gate._spawn(gate.handle(route))
                    await asyncio.wait_for(route.continued.wait(), 1)
                    document = entry_document(gate, session)
                    if case == "owned_document":
                        session.emit("Fetch.requestPaused", document)
                    else:
                        session.emit("Network.requestWillBeSent", {"requestId": "gone-static"})
                        session.emit("Network.loadingFailed", {"requestId": "gone-static", "canceled": True})
                        session.emit("Fetch.requestPaused", {"requestId": "expired-static", "networkId": "gone-static",
                                     "request": {"url": gate.origin + "/stale.css", "method": "GET"}, "resourceType": "Stylesheet"})
                    await gate.stopped.wait()
                    self.assertEqual(gate.reason, GUARD_REQUEST_GONE)
                    terminal = {"requestId": "missing" if case == "unrelated_id" else "old-xhr", "canceled": True}
                    if case == "before_commit":
                        session.emit("Network.loadingFailed", terminal)
                    session.emit("Page.frameNavigated", {"frame": {"id": ROOT_FRAME, "loaderId": LOADER, "url": gate.page.url}})
                    if case == "protected":
                        session.emit("Network.responseReceived", {"requestId": "old-xhr", "response": {"status": 429}})
                    if case != "before_commit":
                        session.emit("Network.loadingFailed", terminal)

                async with self.remount(reload) as (engine, gate):
                    await engine.tick()
                    row, = engine.ledger.db.execute("SELECT charged,outcome,reason FROM production_requests").fetchall()
                    if case.startswith("owned"):
                        self.assertEqual(tuple(row), (1, production.CANCELLED_BY_NAVIGATION, production.CANCELLED_BY_NAVIGATION))
                        self.assertIsNone(engine.state.blocked())
                        self.assertTrue(gate.awaiting_target_reopen)
                    else:
                        self.assertEqual(tuple(row), (1, "unknown", "observation_unknown_request"))
                        self.assertEqual(engine.state.blocked()["reason"], "observation_unknown_request")
                self.database.unlink()
                self.state.remove("block")

    async def test_two_entry_paths_and_fourth_failure_in_rolling_hour(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            event = entry_document(gate, session)
            commit_entry(gate, session)
            session.emit("Network.loadingFinished", {"requestId": LOADER})
            session.emit("Fetch.requestPaused", event)
            await gate.wait_idle()

        for index, path in enumerate(("/", "/pxf-settlement-outnetpub/") * 2, 1):
            self.clock += 1
            async with self.remount(reload, document_path=path) as (engine, gate):
                await engine.tick()
                self.assertEqual(gate.blocked, index == 4)
                self.assertEqual(engine.ledger.task("AA", DAY)["status"], "pending")
                self.assertFalse(engine.ledger.consumed("AA", DAY))
                self.assertEqual(engine.dataset_holds(), {})
                self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
        self.assertEqual(self.state.blocked()["reason"], production.GUARD_REQUEST_GONE_LIMIT)
        self.assertEqual(self.entries("production_requests"), [])
        self.assertEqual([(row["outcome"], row["reason"]) for row in self.entries("attempts")],
                         [("not_sent", GUARD_REQUEST_GONE)] * 4)
        events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
        self.assertEqual([row["failures_last_hour"] for row in events
                          if row["event"] == "production_browser_guard_request_gone_count"], [1, 2, 3, 4])
        self.assertEqual([(row["path"], row["http_status"], row["network_termination"])
                          for row in events if row["event"] == GUARD_REQUEST_GONE and row.get("entry_remount")],
                         [("/", 200, "network_finished"), ("/pxf-settlement-outnetpub/", 200, "network_finished")] * 2)

    async def test_remount_business_route_with_invalid_id_still_blocks(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            session.emit("Fetch.requestPaused", {"requestId": "business", "responseStatusCode": 200,
                         "frameId": ROOT_FRAME, "resourceType": "XHR", "request": {"url": gate.origin + "/data/AA", "method": "POST"}})
            await gate.wait_idle()

        async with self.remount(reload) as (engine, gate):
            await engine.tick()
            self.assertEqual(gate.reason, GUARD_FAILED)
        self.assertEqual(self.state.blocked()["reason"], GUARD_FAILED)

    async def test_old_child_static_pause_joins_a_late_network_start_before_commit(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            entry_document(gate, session)
            session.emit("Page.frameDetached", {"frameId": OLD_CHILD, "reason": "remove"})
            session.emit("Fetch.requestPaused", {"requestId": "asset", "networkId": "old-asset",
                         "resourceType": "Stylesheet", "request": {}})
            await asyncio.sleep(0)  # The CDP command has already failed when Network reports the URL.
            session.emit("Network.requestWillBeSent", {"requestId": "old-asset", "frameId": OLD_CHILD,
                         "loaderId": OLD_CHILD_LOADER,
                         "request": {"url": gate.origin + "/report/hidden-record%2Fother.css;session=secret?token=private#value",
                                     "method": "GET"}})
            await gate.wait_idle()
            self.assertFalse(gate.closed)
            commit_entry(gate, session)

        async def finish(request, gate):
            _, route = self.target(request, gate)
            await gate.handle(route)

        async with self.remount(reload, after_reload=finish) as (engine, gate):
            await engine.tick()
            events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            gone, = [event for event in events if event["event"] == ENTRY_STATIC_INTERCEPTION_GONE]
            self.assertEqual((gone["frame_id"], gone["asset_frame"], gone["loader_id"], gone["entry_commit"], gone["path_pattern"],
                              gone["old_frame_detached"], gone["fetch_stage"]),
                             (OLD_CHILD, "old_child", OLD_CHILD_LOADER, "pending", "/:part/:part.css", True, "request"))
            for parameter in ("hidden-record", "secret", "private", "#value"):
                self.assertNotIn(parameter, json.dumps(gone))
            self.assertEqual(self.wire, [("/data/AA", DAY)])
            self.assertEqual(engine.ledger.task("AA", DAY)["status"], "saved")

    async def test_statusless_static_error_from_old_document_is_tolerated_before_commit(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            entry_document(gate, session)
            pause_stylesheet(gate, session, "child", responseErrorReason="Failed")
            pause_stylesheet(gate, session, "main", frame=ROOT_FRAME, loader=OLD_LOADER,
                             responseErrorReason="Aborted", responseHeaders=[])
            await gate.wait_idle()
            self.assertFalse(gate.closed)
            self.assertEqual(self.entries("production_requests"), [])
            commit_entry(gate, session)

        async def finish(request, gate):
            _, route = self.target(request, gate)
            await gate.handle(route)

        async with self.remount(reload, after_reload=finish) as (engine, gate):
            await engine.tick()
            events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            tolerated = [event for event in events if event["event"] == ENTRY_STATIC_INTERCEPTION_GONE]
            self.assertCountEqual([(event["asset_frame"], event["response_error_category"]) for event in tolerated],
                                  [("old_child", "failed"), ("main", "aborted")])
            for event in tolerated:
                self.assertEqual((event["asset_document"], event["entry_commit"], event["old_frame_detached"],
                                  event["fetch_stage"], event["http_status"]), ("old", "pending", False, "response", None))
            self.assertIsNone(self.state.blocked())
            self.assertEqual(engine.ledger.task("AA", DAY)["status"], "saved")

    async def test_static_error_with_a_protection_signal_or_new_document_still_blocks(self):
        cases = (
            ({"responseStatusCode": 429}, None, "protection_or_invalid_pause"),
            ({"responseErrorReason": "Aborted", "responseHeaders": [{"name": "www-authenticate", "value": "fixture"}]},
             "aborted", "protection_or_invalid_pause"),
            ({"responseErrorReason": "BlockedByResponse"}, "blocked_by_response", "protection_or_invalid_pause"),
            ({"frame": ROOT_FRAME, "loader": LOADER, "responseErrorReason": "Failed"},
             "failed", "terminal_document_unverified"),
        )
        for index, (fields, category, reason) in enumerate(cases):
            with self.subTest(fields=fields):
                self.fixture("AA", [DAY])
                name = f"protected-css-{index}"

                async def reload(gate, session):
                    entry_document(gate, session)
                    pause_stylesheet(gate, session, name, **fields)
                    await gate.wait_idle()

                async with self.remount(reload) as (engine, gate):
                    await engine.tick()
                    self.assertEqual(self.state.blocked()["reason"], GUARD_FAILED)
                    events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
                    self.assertFalse(any(event["event"] == ENTRY_STATIC_INTERCEPTION_GONE for event in events))
                    failure, = [event for event in events if event["event"] == GUARD_FAILED
                                and event.get("request_id") == "pause-" + name]
                    self.assertEqual((failure["fetch_stage"], failure.get("response_error_category"),
                                      failure["entry_static_check"]), ("response", category, reason))
                    self.assertEqual(self.entries("production_requests"), [])
                self.database.unlink()
                self.state.remove("block")

    async def test_static_wait_for_new_child_rechecks_protection(self):
        for protected in (False, True):
            with self.subTest(protected=protected):
                self.fixture("AA", [DAY])
                sent = len(self.wire)

                async def reload(gate, session):
                    entry_document(gate, session)
                    request = {"url": gate.origin + "/child.css", "method": "GET"}
                    session.emit("Network.requestWillBeSent", {"requestId": "child-asset", "frameId": "new-child",
                                 "loaderId": "new-child-loader", "type": "Stylesheet", "request": request})
                    session.emit("Fetch.requestPaused", {"requestId": "asset", "networkId": "child-asset",
                                 "frameId": "new-child", "resourceType": "Stylesheet", "request": request})
                    await asyncio.sleep(0)
                    commit_entry(gate, session)
                    await asyncio.sleep(0)
                    self.assertFalse(gate.closed)
                    self.assertNotIn(ENTRY_STATIC_INTERCEPTION_GONE, gate.log.path.read_text())
                    if protected:
                        session.emit("Network.responseReceived", {"requestId": "child-asset", "response": {"status": 429}})
                    session.emit("Page.frameNavigated", {"frame": {"id": "new-child", "loaderId": "new-child-loader",
                                 "parentId": ROOT_FRAME, "url": gate.origin + "/new-report"}})
                    await gate.wait_idle()

                async def finish(request, gate):
                    _, route = self.target(request, gate)
                    await gate.handle(route)

                async with self.remount(reload, after_reload=finish) as (engine, gate):
                    await engine.tick()
                    events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
                    intent = next(event["navigation_id"] for event in reversed(events)
                                  if event["event"] == "production_navigation_intent")
                    tolerated = [event for event in events if event["event"] == ENTRY_STATIC_INTERCEPTION_GONE
                                 and event["navigation_id"] == intent]
                    if protected:
                        self.assertEqual(tolerated, [])
                        self.assertEqual(self.state.blocked()["reason"], GUARD_FAILED)
                        self.assertEqual(len(self.wire), sent)
                    else:
                        gone, = tolerated
                        self.assertEqual((gone["asset_frame"], gone["entry_commit"]), ("new_child", "matched"))
                        self.assertEqual(engine.ledger.task("AA", DAY)["status"], "saved")
                self.database.unlink()
                self.state.remove("block")

    async def test_static_pause_needs_network_origin_and_frame_proof(self):
        for case in ("cross_origin", "other_frame", "different_url", "different_frame", "redirect_hop", "target", "post",
                     "login_redirect", "login_fragment"):
            with self.subTest(case=case):
                self.fixture("AA", [DAY])

                async def reload(gate, session):
                    origin = "https://off-origin.invalid" if case == "cross_origin" else gate.origin
                    path = "/data/AA" if case == "target" else "/asset.css"
                    request = {"url": origin + path, "method": "POST" if case == "post" else "GET"}
                    if case == "login_fragment":
                        request["urlFragment"] = "#/login?token=fixture"
                    start = {"requestId": "asset", "frameId": "other-frame" if case == "other_frame" else OLD_CHILD,
                             "loaderId": OLD_CHILD_LOADER, "type": "Stylesheet", "request": request}
                    session.emit("Network.requestWillBeSent", start)
                    if case == "redirect_hop":
                        session.emit("Network.requestWillBeSent", {**start, "redirectResponse": {"status": 302}})
                    pause = {"requestId": "pause", "networkId": "asset", "frameId": start["frameId"],
                             "resourceType": "Stylesheet", "request": request}
                    if case == "different_url":
                        pause["request"] = {**request, "url": gate.origin + "/other.css"}
                    if case == "different_frame":
                        pause["frameId"] = ROOT_FRAME
                    if case == "login_redirect":
                        pause.update(responseStatusCode=302, responseHeaders=[{"name": "Location", "value": "/login"}])
                    session.emit("Fetch.requestPaused", pause)
                    await gate.wait_idle()

                async with self.remount(reload) as (engine, gate):
                    await engine.tick()
                    self.assertEqual(gate.reason, GUARD_FAILED)
                    self.assertNotIn(ENTRY_STATIC_INTERCEPTION_GONE, gate.log.path.read_text())
                self.database.unlink()
                self.state.remove("block")

    async def test_expired_fail_request_can_be_tolerated_for_a_proven_static_pause(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            network_id = asset_started(gate, session, kind="Stylesheet")
            # Incomplete Fetch redirect metadata triggers a fail before the
            # next hop. Network still proves the cancelled request's route.
            session.emit("Fetch.requestPaused", {"requestId": "asset", "networkId": network_id,
                         "frameId": ROOT_FRAME, "resourceType": "Stylesheet", "responseStatusCode": 302,
                         "request": {},
                         "responseHeaders": [{"name": "Location", "value": "/static/other.css"}]})
            await gate.wait_idle()

        async def finish(request, gate):
            _, route = self.target(request, gate)
            await gate.handle(route)

        async with self.remount(reload, after_reload=finish, failing_method="Fetch.failRequest") as (engine, gate):
            await engine.tick()
            events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            gone, = [event for event in events if event["event"] == ENTRY_STATIC_INTERCEPTION_GONE]
            self.assertEqual((gone["cdp_method"], gone["guard_phase"], gone["fetch_stage"]),
                             ("Fetch.failRequest", "intercept", "response"))
            self.assertEqual(engine.ledger.task("AA", DAY)["status"], "saved")

    async def test_protected_network_response_is_not_ignored_at_a_request_pause(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            network_id = asset_started(gate, session, kind="Stylesheet")
            session.emit("Network.responseReceived", {"requestId": network_id, "response": {"status": 429}})
            session.emit("Fetch.requestPaused", {"requestId": "asset", "networkId": network_id,
                         "frameId": ROOT_FRAME, "resourceType": "Stylesheet",
                         "request": {"url": gate.origin + "/static/app.js", "method": "GET"}})
            await gate.wait_idle()

        async with self.remount(reload) as (engine, gate):
            await engine.tick()
            self.assertEqual(gate.reason, GUARD_FAILED)
            self.assertNotIn(ENTRY_STATIC_INTERCEPTION_GONE, gate.log.path.read_text())

    async def test_document_exception_requires_the_current_successful_root_reload(self):
        for fields in ({"frame": "iframe"}, {"path": "/other"}, {"path": "/data/AA"},
                       {"code": 304}, {"code": 500}, {"previous": True}, {"redirect": True}):
            with self.subTest(fields=fields):
                self.fixture("AA", [DAY])

                async def reload(gate, session):
                    session.emit("Fetch.requestPaused", entry_document(gate, session, **fields))
                    await gate.wait_idle()

                async with self.remount(reload) as (engine, gate):
                    await engine.tick()
                    self.assertEqual(gate.reason, GUARD_FAILED)
                self.assertEqual(self.state.blocked()["reason"], GUARD_FAILED)
                # Each case needs an unconsumed identity and its own block state.
                self.database.unlink()
                self.state.remove("block")

    async def test_document_exception_cannot_hide_a_completed_navigation_business_request(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            response = Response(payload={"status": 0, "data": []})
            response.headers = {"content-type": "application/json"}
            request = Request(gate.origin + "/menu-config", response=response)
            request.frame = gate.page
            await gate.handle(Route(request))
            session.emit("Fetch.requestPaused", entry_document(gate, session))
            await gate.wait_idle()

        async with self.remount(reload) as (engine, gate):
            await engine.tick()
            self.assertEqual(gate.reason, GUARD_FAILED)
        wire, = self.entries("production_requests")
        self.assertEqual((wire["path"], wire["outcome"], wire["charged"]), ("/menu-config", "finished", 1))

    async def test_document_exception_cannot_hide_the_login_signal_seen_after_reload(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            gate.page.flags["login_form"] = True
            document = entry_document(gate, session)
            session.emit("Fetch.requestPaused", document)
            await asyncio.sleep(0)
            self.assertTrue(gate.entry_draining)
            commit_entry(gate, session)
            await gate.wait_idle()

        async with self.remount(reload) as (engine, gate):
            await engine.tick()
            self.assertEqual(gate.reason, "observation_login_form")
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", "observation_login_form"))

    async def test_commit_cannot_override_a_protection_signal_received_during_the_wait(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            session.emit("Fetch.requestPaused", entry_document(gate, session))
            await asyncio.sleep(0)
            self.assertTrue(gate.entry_draining)
            response = Response(status=429)
            Request(gate.origin + "/static/app.css", method="GET", resource_type="stylesheet", response=response)
            gate._response_event(response)
            commit_entry(gate, session)
            await gate.wait_idle()

        async with self.remount(reload) as (engine, gate):
            await engine.tick()
        self.assertEqual(self.state.blocked()["reason"], "observation_http_429")
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", "observation_http_429"))

    async def _stream(self, gate, session, *, asset_options=None, finish=False):
        entry_document(gate, session)
        asset = asset_started(gate, session, **(asset_options or {}))
        for _ in range(20 if finish else 1000):
            session.emit("Network.dataReceived", {"requestId": asset, "dataLength": 2048})
            await asyncio.sleep(.01)
        session.emit("Network.loadingFinished", {"requestId": asset})

    async def test_active_static_download_reaches_cap_without_advancing_the_unsent_streak(self):
        self.fixture("AA", [DAY])
        self.state.write("unsent_streaks", {"AA": 2})

        async def reload(gate, session):
            await self._stream(gate, session)

        async with self.remount(reload, timeout=.08, maximum=.25) as (engine, gate):
            for _ in range(3):
                self.assertEqual(await engine.tick(), 1)
                self.assertTrue(gate.awaiting_target_reopen)
                self.assertEqual(engine.ledger.task("AA", DAY)["status"], "pending")
                self.assertFalse(engine.ledger.consumed("AA", DAY))
                self.assertIsNone(self.state.blocked())
        self.assertEqual(self.state.read("unsent_streaks"), {"AA": 2})
        self.assertEqual(self.state.read("dataset_holds", {}), {})
        self.assertEqual([(row["outcome"], row["reason"]) for row in self.entries("attempts")],
                         [("not_sent", STATIC_ASSETS_SLOW)] * 3)
        self.assertEqual(self.entries("production_requests"), [])
        events = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
        self.assertEqual([row["active_assets"] for row in events
                          if row["event"] == "production_entry_static_assets_wait_extended"], [1, 1, 1])

    async def test_reload_completes_during_extension_and_target_is_admitted_once(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            await self._stream(gate, session, finish=True)

        async def invoke(request, gate):
            _, route = self.target(request, gate)
            await gate.handle(route)

        async with self.remount(reload, timeout=.08, maximum=.65, after_reload=invoke) as (engine, gate):
            await engine.tick()
            self.assertFalse(gate.closed)
        self.assertEqual(self.wire, [("/data/AA", DAY)])
        self.assertIn('"event": "production_entry_static_assets_wait_extended"', gate.log.path.read_text())
        self.assertEqual(self.task("AA", DAY)["status"], "saved")

    async def test_bytes_from_an_old_loader_leave_the_original_timeout_and_pause(self):
        self.fixture("AA", [DAY])
        self.state.write("unsent_streaks", {"AA": 2})

        async def reload(gate, session):
            await self._stream(gate, session, asset_options={"loader": "old-loader"})

        async with self.remount(reload, timeout=.08, maximum=.3) as (engine, gate):
            await engine.tick()
        self.assertEqual(self.state.read("unsent_streaks"), {"AA": 3})
        self.assertEqual(self.state.read("dataset_holds")["AA"]["reason"], "unsent:" + production.TARGET_NOT_SENT)
        self.assertNotIn("production_entry_static_assets_wait_extended", gate.log.path.read_text())

    async def test_download_that_stalls_after_extension_does_not_settle_as_slow(self):
        self.fixture("AA", [DAY])

        async def reload(gate, session):
            entry_document(gate, session)
            asset = asset_started(gate, session)
            for _ in range(10):
                session.emit("Network.dataReceived", {"requestId": asset, "dataLength": 2048})
                await asyncio.sleep(.01)
            await asyncio.Future()

        with patch("pmos.browser.entry_remount.PROGRESS_WINDOW", .04):
            async with self.remount(reload, timeout=.06, maximum=.4) as (engine, gate):
                await engine.tick()
        self.assertIn("production_entry_static_assets_wait_extended", gate.log.path.read_text())
        self.assertEqual(self.state.read("unsent_streaks"), {"AA": 1})
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", production.TARGET_NOT_SENT))
