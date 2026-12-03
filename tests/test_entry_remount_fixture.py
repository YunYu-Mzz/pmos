"""Exercise the combined Playwright route and CDP guard on loopback."""
import asyncio
from contextlib import ExitStack, closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from pmos import production
from pmos.browser.entry_remount import EntryRemount
from pmos.browser.observation import province_owner
from pmos.browser.sampling import (
    ENTRY_STATIC_INTERCEPTION_GONE, GUARD_FAILED, GUARD_REQUEST_GONE, _cdp_error_category, guard_browser,
)
from pmos.browser.transport import ObserveGate
from pmos.production_accounting import ProductionLog
from pmos.province_registry import GateRegistration
import test_navigation_inspection_fixture as local_ui
import test_recon_fixture as local_recon
from test_production_reopen import DAY, ProductionCollectionFixture


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
class EntryRemountBrowserFixture(ProductionCollectionFixture, unittest.IsolatedAsyncioTestCase):
    async def test_streaming_entry_bundle_extends_reload_under_the_real_guard(self):
        await self.run_remount(expire_document=False)

    async def test_expired_document_id_after_response_stays_pending(self):
        await self.run_remount(expire_document=True)

    async def test_expired_document_id_on_ordinary_entry_stays_pending(self):
        await self.run_remount(expire_document=True, ordinary_entry=True)

    async def test_expired_document_waits_for_the_next_commit_event(self):
        await self.run_remount(expire_document=True, ordinary_entry=True, commit_delay=0)

    async def test_expired_document_waits_for_commit_50_ms_later(self):
        await self.run_remount(expire_document=True, ordinary_entry=True, commit_delay=.05)

    async def test_business_started_while_waiting_for_commit_is_not_sent_or_charged(self):
        await self.run_remount(expire_document=True, ordinary_entry=True, commit_delay=.004, late_business=True)

    async def test_expired_document_without_commit_blocks(self):
        await self.run_remount(expire_document=True, ordinary_entry=True, commit_delay=0, commit_outcome="timeout")

    async def test_expired_document_with_a_different_commit_loader_blocks(self):
        await self.run_remount(expire_document=True, ordinary_entry=True, commit_delay=0, commit_outcome="mismatch")

    async def test_entry_drain_waits_for_prior_business_and_background(self):
        await self.run_entry_traffic(drain=True)

    async def test_entry_drain_timeout_does_not_reload_or_cancel_prior_requests(self):
        await self.run_entry_traffic(drain=True, expire=True)

    async def test_committed_navigation_cancellation_of_a_side_request_is_charged(self):
        await self.run_entry_traffic(drain=False)

    async def test_committed_navigation_cancellation_of_a_target_keeps_it_held(self):
        await self.run_entry_traffic(drain=False, target=True)

    async def test_entry_keeps_running_after_expired_old_css_and_js_and_new_css(self):
        await self.run_static_interceptions("assets")

    async def test_entry_business_interception_expiry_is_not_a_static_cancellation(self):
        await self.run_static_interceptions("business")

    async def test_entry_static_cancellation_limit_escalates(self):
        await self.run_static_interceptions("limit")

    async def test_detached_old_iframe_stylesheet_expires_before_entry_commit(self):
        await self.run_static_interceptions("old_child")

    async def test_new_iframe_stylesheet_is_attributed_to_the_entry(self):
        await self.run_static_interceptions("new_child")

    async def test_cross_origin_iframe_stylesheet_is_not_tolerated(self):
        await self.run_static_interceptions("cross_origin")

    async def run_static_interceptions(self, scenario):
        self.fixture("AA", [DAY])
        entry = "/pxf-settlement-outnetpub/"
        old_page = "/pxf-service-omarketservice/"
        old_assets = {"/assets/old.css", "/assets/old.js"}
        report_path = "/report-frame"
        child_css = "/assets/child.css"
        old_child = scenario in ("old_child", "cross_origin")
        wire = []

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                if path.endswith(".css"):
                    self.reply(b':root { color: black; }', "text/css")
                elif path.endswith(".js"):
                    self.reply(b'window.fixtureOldScript = true;', "application/javascript")
                else:
                    document = b'<link rel="icon" href="data:,">'
                    if (path == old_page and old_child) or (path == entry and scenario == "new_child"):
                        document += f'<iframe src="{report_path}"></iframe>'.encode()
                    self.reply(document, "text/html")

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.reply(b'{"status":0,"data":[{"value":7}]}', "application/json")

            def reply(self, body, media):
                wire.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        async def until(test):
            async with asyncio.timeout(3):
                while not test():
                    await asyncio.sleep(.01)

        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            self.province.origin = origin
            await page.goto(origin + old_page)
            with (province_owner(self.province_id),
                  patch.object(GateRegistration, "plan", lambda _, spec: {"dataset": spec.id, "entry": entry}),
                  patch.object(GateRegistration, "same_route", lambda _, url, route, site: url == site + route)):
                engine = self.engine()
                engine.acquire()
                try:
                    epoch = time.monotonic()
                    engine.clock = engine.ledger.clock = lambda: self.clock + time.monotonic() - epoch
                    log = ProductionLog(engine.ledger, "entry-static-fixture")
                    gate = production.ProductionGate(page, engine, log, asyncio.Event(), dataset_paths=frozenset({"/data/AA"}),
                                                     background_paths=(), telemetry_paths=())
                    attach = page.context.new_cdp_session
                    starts, pauses = {}, {}
                    expired = set()
                    held = set()
                    frames = []
                    entry_committed = asyncio.Event()
                    child_pause_checked = asyncio.Event()
                    before_commit = []
                    delayed_commit = None
                    frame_navigated = EntryRemount.frame_navigated

                    def postpone_commit(remount, event):
                        nonlocal delayed_commit
                        frame = event["frame"]
                        if old_child and frame["id"] == remount.frame_id and not child_pause_checked.is_set():
                            delayed_commit = event
                            return False
                        return frame_navigated(remount, event)

                    record = gate.record

                    def record_guard(event, **fields):
                        record(event, **fields)
                        if (event in (ENTRY_STATIC_INTERCEPTION_GONE, GUARD_FAILED, GUARD_REQUEST_GONE)
                                and fields.get("request_id") in expired):
                            child_pause_checked.set()

                    def navigated(event):
                        frame = event["frame"]
                        frames.append(frame)
                        if frame["url"] == origin + entry:
                            entry_committed.set()

                    async def instrument(target):
                        session = await attach(target)
                        send = session.send
                        session.on("Network.requestWillBeSent", lambda event: starts.update({event["requestId"]: event}))
                        session.on("Page.frameNavigated", navigated)

                        def inspect_pause(event):
                            pauses[event["requestId"]] = {**event}
                            if old_child and urlsplit(event["request"]["url"]).path == child_css and scenario != "cross_origin":
                                # Keep the real Network receipt and model an incomplete
                                # Fetch receipt as the frame is being removed.
                                event["request"] = {}

                        session.on("Fetch.requestPaused", inspect_pause)

                        async def expire(method, params):
                            try:
                                await send("Fetch.failRequest", {**params, "errorReason": "Aborted"})
                            except Exception as error:
                                if _cdp_error_category("Fetch.failRequest", error) != "invalid_interception_id":
                                    raise
                            return await send(method, params)

                        async def command(method, params=None):
                            if method == "Fetch.enable":
                                # Exercise the request-stage pause as well as the regular
                                # response-stage pause on the second CDP session.
                                request_paths = [origin + "/assets/old.js"]
                                if old_child:
                                    request_paths.append("*" + child_css + "*")
                                params = {"patterns": [*params["patterns"], *({"urlPattern": path, "requestStage": "Request"}
                                           for path in request_paths)]}
                            if method != "Fetch.continueRequest":
                                return await send(method, params)
                            event = pauses[params["requestId"]]
                            path = urlsplit(event["request"]["url"]).path
                            if path == child_css:
                                if old_child:
                                    held.add(path)
                                    await entry_committed.wait()
                                try:
                                    return await expire(method, params)
                                except Exception as error:
                                    self.assertEqual(_cdp_error_category(method, error), "invalid_interception_id")
                                    expired.add(event["requestId"])
                                    before_commit.append(gate.entry_remount.document_commit == "pending")
                                    raise
                            if path in old_assets:
                                held.add(path)
                                await entry_committed.wait()
                            if path in old_assets or path in ("/assets/new.css", "/entry-business"):
                                # A debugger pause can outlive the old document on Chromium.
                                # Cancel any remaining pauses and use the real expired-ID error.
                                return await expire(method, params)
                            return await send(method, params)

                        session.send = command
                        return session

                    async def cancel_stylesheets(count):
                        await page.evaluate("""async n => {
                            for (let i = 0; i < n; i++) {
                                await new Promise(resolve => {
                                    const css = document.createElement('link');
                                    css.rel = 'stylesheet'; css.href = '/assets/new.css?' + i;
                                    css.onload = css.onerror = resolve;
                                    document.head.append(css);
                                });
                            }
                        }""", count)

                    async def child_stylesheet(address):
                        report, = [frame for frame in page.frames if frame.url == origin + report_path]
                        await report.evaluate("""url => {
                            const css = document.createElement('link');
                            css.rel = 'stylesheet'; css.href = url;
                            document.head.append(css);
                        }""", address)

                    async def invoke(request):
                        async with gate.navigation("entry", request):
                            if scenario == "assets":
                                await page.evaluate("""() => {
                                    const css = document.createElement('link');
                                    css.rel = 'stylesheet'; css.href = '/assets/old.css';
                                    const js = document.createElement('script');
                                    js.async = true; js.src = '/assets/old.js';
                                    document.head.append(css, js);
                                }""")
                                await until(lambda: held == old_assets)
                            if old_child:
                                # A different port is a different origin but
                                # still the same loopback site and browser target.
                                child_origin = other_origin if scenario == "cross_origin" else origin
                                await child_stylesheet(child_origin + child_css + "?cache=fixture-only")
                                await until(lambda: child_css in held)
                                await gate.open_entry(page, origin + entry)
                                await asyncio.wait_for(child_pause_checked.wait(), 3)
                                # Chrome schedules frame teardown and main commit
                                # together. Deliver the real commit receipt after
                                # the failure, matching the field order.
                                self.assertIsNotNone(delayed_commit)
                                gate.entry_remount_cdp._impl_obj.emit("Page.frameNavigated", delayed_commit)
                            else:
                                await gate.open_entry(page, origin + entry)
                            if scenario == "business":
                                await page.evaluate("() => fetch('/entry-business', {method:'POST', body:'{}'}).catch(() => {})")
                            elif scenario == "new_child":
                                await until(lambda: any(frame.url == origin + report_path for frame in page.frames))
                                await child_stylesheet(origin + child_css + "?cache=fixture-only")
                                await asyncio.wait_for(child_pause_checked.wait(), 3)
                            elif not old_child:
                                await cancel_stylesheets(1)
                        if scenario == "limit":
                            async with gate.navigation("entry", request):
                                await gate.open_entry(page, origin + entry)
                                await cancel_stylesheets(51)
                        if not gate.closed:
                            gate.expect(page.main_frame, request)
                            await page.evaluate("""({path, body}) => fetch(path, {method:'POST', body:JSON.stringify(body),
                                headers:{'Content-Type':'application/json'}}).then(r => r.json())""",
                                {"path": request["path"], "body": request["match_request_body"]})

                    engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), gate)
                    with ExitStack() as servers:
                        other_origin = None
                        if scenario == "cross_origin":
                            server = servers.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Site))
                            thread = Thread(target=server.serve_forever, daemon=True)
                            thread.start()
                            servers.callback(thread.join)
                            servers.callback(server.shutdown)
                            other_origin = f"http://127.0.0.1:{server.server_port}"
                        with (patch.object(page.context, "new_cdp_session", instrument), patch.object(gate, "record", record_guard),
                              patch.object(EntryRemount, "frame_navigated", postpone_commit)):
                            async with guard_browser(page, gate), gate, asyncio.timeout(12):
                                try:
                                    await engine.tick()
                                finally:
                                    child_pause_checked.set()
                                    entry_committed.set()
                    events = [json.loads(line) for line in log.path.read_text().splitlines()]
                    tolerated = [row for row in events if row["event"] == ENTRY_STATIC_INTERCEPTION_GONE]
                    attempts = [dict(row) for row in engine.ledger.db.execute("SELECT * FROM attempts")]
                    requests = [dict(row) for row in engine.ledger.db.execute("SELECT * FROM production_requests")]
                    if scenario == "business":
                        self.assertEqual(tolerated, [])
                        self.assertEqual(self.state.blocked()["reason"], "observation_unknown_request")
                        self.assertEqual(wire.count("/entry-business"), 1)
                        row, = requests
                        self.assertEqual((row["path"], row["charged"], row["outcome"]), ("/entry-business", 1, "unknown"))
                        self.assertEqual(attempts[0]["outcome"], "unknown")
                        return
                    if scenario == "cross_origin":
                        self.assertEqual(tolerated, [])
                        self.assertEqual(before_commit, [True])
                        failed, = [row for row in events if row["event"] == "observation_stopped"]
                        # Chromium may independently report terminal cancel. The
                        # legacy guard stops the attempt (or blocks if unproved).
                        self.assertIn(failed["reason"], (GUARD_FAILED, GUARD_REQUEST_GONE))
                        self.assertEqual(requests, [])
                        self.assertNotIn("/data/AA", wire)
                        return
                    self.assertFalse(any(row["event"] == "production_browser_guard_request_gone_count" for row in events))
                    intents = [row["navigation_id"] for row in events if row["event"] == "production_navigation_intent"]
                    self.assertTrue(all(row["navigation_id"] in intents and row["stage"] == "entry"
                                        and row["error_category"] == "invalid_interception_id" for row in tolerated))
                    if scenario == "limit":
                        first, second = intents
                        self.assertNotEqual(first, second)
                        self.assertEqual((tolerated[0]["navigation_id"], tolerated[0]["count"]), (first, 1))
                        self.assertEqual([row["count"] for row in tolerated[1:] if row["navigation_id"] == second],
                                         list(range(1, 51)))
                        self.assertEqual(len(tolerated), 51)
                        stopped, = [row for row in events if row["event"] == GUARD_FAILED]
                        self.assertEqual((stopped["count"], stopped["limit"], stopped["navigation_id"]),
                                         (51, 50, second))
                        self.assertEqual(self.state.blocked()["reason"], GUARD_FAILED)
                        self.assertEqual(attempts[0]["outcome"], "failed")
                        self.assertEqual(requests, [])
                        self.assertNotIn("/data/AA", wire)
                    elif scenario in ("old_child", "new_child"):
                        self.assertEqual(len(tolerated), 1, (wire, list(starts), expired, before_commit, events))
                        gone, = tolerated
                        commit, = [row for row in events if row["event"] == "production_entry_navigation_committed"]
                        self.assertNotEqual(gone["frame_id"], commit["frame_id"])
                        self.assertEqual(gone["loader_id"], starts[gone["network_id"]]["loaderId"])
                        self.assertEqual(gone["path_pattern"], "/:part/:part.css")
                        self.assertNotIn("fixture-only", json.dumps(gone))
                        self.assertEqual((gone["asset_frame"], gone["entry_commit"], gone["fetch_stage"], before_commit),
                                         ("old_child", "pending", "request", [True]) if old_child else
                                         ("new_child", "matched", "response", [False]))
                        if old_child:
                            self.assertLess(events.index(gone), events.index(commit))
                            self.assertNotIn(child_css + "?cache=fixture-only", wire)
                            self.assertFalse(any(frame.url == origin + report_path for frame in page.frames))
                        self.assertIsNone(self.state.blocked(), log.path.read_text())
                        self.assertEqual(attempts[0]["outcome"], "success")
                        row, = requests
                        self.assertEqual((row["path"], row["charged"], row["outcome"]), ("/data/AA", 1, "finished"))
                    else:
                        self.assertEqual(len(tolerated), 3, (wire, log.path.read_text()))
                        self.assertEqual({(row["asset_document"], row["resource_type"], row["fetch_stage"]) for row in tolerated},
                                         {("old", "Stylesheet", "response"), ("old", "Script", "request"),
                                          ("new", "Stylesheet", "response")})
                        committed, = [frame for frame in frames if frame["url"] == origin + entry]
                        for row in tolerated:
                            start = starts[row["network_id"]]
                            self.assertEqual((row["loader_id"], row["frame_id"]), (start["loaderId"], committed["id"]))
                            self.assertEqual(row["loader_id"] == committed["loaderId"], row["asset_document"] == "new")
                        self.assertIsNone(self.state.blocked(), log.path.read_text())
                        self.assertEqual(attempts[0]["outcome"], "success")
                        row, = requests
                        self.assertEqual((row["path"], row["charged"], row["outcome"]), ("/data/AA", 1, "finished"))
                finally:
                    await local_recon.ReconFixture.cancel_finished_waiters(self)
                    engine.release()

    async def run_entry_traffic(self, *, drain, expire=False, target=False):
        self.fixture("AA", [DAY])
        self.state.write("directory_view_dirty", True)
        trace = []
        side = "/data/AA" if target else "/prior-menu-config"
        background = "/px-gateway/systemTime/getSystemTime"
        release_side, release_background = Event(), Event()

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                trace.append(("start", self.path))
                self.reply(b'<link rel="icon" href="data:,">', "text/html")

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                trace.append(("start", self.path))
                if self.path == side:
                    release_side.wait(5)
                if self.path == background:
                    release_background.wait(5)
                self.reply(b'{"status":0,"data":[{"value":7}]}', "application/json")

            def reply(self, payload, media):
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                trace.append(("end", self.path))

            def log_message(self, *args):
                pass

        async def until(test):
            async with asyncio.timeout(3):
                while not test():
                    await asyncio.sleep(.01)

        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            self.province.origin = origin
            await page.goto(origin + "/#/home")
            with (province_owner(self.province_id),
                  patch.object(GateRegistration, "plan", lambda _, spec: {"dataset": spec.id, "entry": "/#/home"}),
                  patch.object(GateRegistration, "same_route", lambda _, url, route, site: url == site + route)):
                engine = self.engine()
                engine.acquire()
                epoch = time.monotonic()
                engine.clock = engine.ledger.clock = lambda: self.clock + time.monotonic() - epoch
                log = ProductionLog(engine.ledger, "entry-traffic-fixture")
                gate = production.ProductionGate(page, engine, log, asyncio.Event(), dataset_paths=frozenset({"/data/AA"}),
                                                 background_paths=(), telemetry_paths=())
                gate.navigation_registration = replace(gate.navigation_registration,
                    production_entry_drain_seconds=.2 if expire else 3)

                async def post(path, body=None):
                    await page.evaluate("""({path, body}) => {
                        fetch(path, {method:'POST', body:JSON.stringify(body)}).catch(() => {});
                    }""", {"path": path, "body": body})

                async def invoke(request):
                    self.assertTrue(drain and not expire, "an abandoned entry started a target")
                    gate.expect(page.main_frame, request)
                    await post(request["path"], request["match_request_body"])

                engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), gate)
                emitted_cancellations = []
                native_reload = page.reload
                frame_navigated = EntryRemount.frame_navigated

                async def reload(**kwargs):
                    await post(side)
                    await until(lambda: ("start", side) in trace and bool(gate._entry_wire_requests))
                    return await native_reload(**kwargs)

                def committed(remount, event):
                    if not frame_navigated(remount, event):
                        return False
                    if not drain:
                        # Actual loopback request and browser commit. Supply
                        # the terminal CDP receipt explicitly so its delivery
                        # after commit is deterministic across Chromium builds.
                        network_id, = [key for key, item in remount.old_requests.items() if item.signature[0] == origin + side]
                        failure = {"requestId": network_id, **({"errorText": "net::ERR_ABORTED"} if target else {"canceled": True})}
                        emitted_cancellations.append(network_id)
                        gate.entry_remount_cdp._impl_obj.emit("Network.loadingFailed", failure)
                    return True

                async def admit_target_for_fixture(route, menu, sequence):
                    # Normal entry admission forbids dataset requests. Inject
                    # one already selected target to exercise its settlement.
                    gate.target = route.request
                    await ObserveGate._business(gate, route, menu, sequence)

                try:
                    with (patch.object(page, "reload", new=native_reload if drain else reload),
                          patch.object(EntryRemount, "frame_navigated", committed),
                          patch.object(gate, "_navigation_business", new=(admit_target_for_fixture if target
                                                                                 else gate._navigation_business))):
                        async with guard_browser(page, gate), gate:
                            if drain:
                                prior = engine.ledger.begin("probe")
                                gate.attempt = log.attempt = prior
                                await post(side)
                                await post(background)
                                await until(lambda: ("start", side) in trace and ("start", background) in trace)
                                engine.ledger.finish(prior, "success")
                                gate.attempt = log.attempt = None
                                tick = asyncio.create_task(engine.tick())
                                await until(lambda: gate.entry_draining)
                                await post("/late-callback")
                                await until(lambda: '"path": "/late-callback"' in log.path.read_text())
                                if not expire:
                                    release_side.set()
                                    await until(lambda: ("end", side) in trace)
                                    self.assertEqual(trace.count(("start", "/")), 1)
                                    release_background.set()
                                await asyncio.wait_for(tick, 5)
                                if expire:
                                    self.assertFalse(release_side.is_set())
                                    self.assertEqual(trace.count(("start", "/")), 1)
                                    self.assertEqual(engine.ledger.db.execute(
                                        "SELECT outcome FROM production_requests WHERE path=?", (side,)).fetchone()[0], "pending")
                                    release_side.set()
                                    release_background.set()
                                    await gate.wait_idle()
                            else:
                                await asyncio.wait_for(engine.tick(), 5)
                                await asyncio.wait_for(engine.tick(), 5)
                    self.assertIsNone(engine.state.blocked(), (trace, log.path.read_text()))
                    rows = [dict(row) for row in engine.ledger.db.execute("SELECT * FROM production_requests")]
                    attempt = engine.ledger.db.execute("SELECT * FROM attempts WHERE kind='collect'").fetchone()
                    events = [json.loads(line) for line in log.path.read_text().splitlines()]
                    if drain:
                        late, = [row for row in rows if row["path"] == "/late-callback"]
                        self.assertEqual((late["outcome"], late["charged"], late["attempt_id"]), ("not_sent", 0, None))
                        self.assertNotIn(("start", "/late-callback"), trace)
                        prior_end, = [event for event in events if event["event"] == "business_response" and event["outcome"] == "finished"
                                      and event.get("official_attempt_id") == prior]
                        self.assertLess(prior_end["official_attempt_id"], attempt["id"])
                        if expire:
                            self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", production.ENTRY_DRAIN_TIMEOUT))
                            self.assertFalse(any(event["event"] == "production_navigation_intent" for event in events))
                        else:
                            self.assertEqual((attempt["outcome"], trace.count(("start", "/"))), ("success", 2))
                            self.assertLess(trace.index(("end", background)), len(trace) - 2)
                    else:
                        self.assertEqual(len(emitted_cancellations), 1)
                        row, = rows
                        self.assertEqual((row["path"], row["outcome"], row["charged"]), (side, production.CANCELLED_BY_NAVIGATION, 1))
                        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", production.CANCELLED_BY_NAVIGATION))
                        terminal, = [event for event in events if event["event"] == "business_response"]
                        self.assertIs(terminal["navigation_cancellation"]["target"], target)
                        self.assertTrue(engine.ledger.consumed("AA", DAY))
                        self.assertEqual(trace.count(("start", side)), 1)
                        if target:
                            self.assertEqual(engine.dataset_holds()["AA"]["attempt"], attempt["id"])
                        else:
                            self.assertEqual(engine.ledger.task("AA", DAY)["status"], "failed")
                finally:
                    release_side.set()
                    release_background.set()
                    await local_recon.ReconFixture.cancel_finished_waiters(self)
                    engine.release()

    async def run_remount(self, *, expire_document, ordinary_entry=False, commit_delay=None, commit_outcome="matched",
                          late_business=False):
        self.fixture("AA", [DAY])
        wire = []
        reserved_on_wire = []
        stream = False
        database = self.database
        html = (b'<link rel="icon" href="data:,"><link rel="stylesheet" href="/static/app.css">'
                b'<script>window.fixtureReady = true;</script><div>Fixture</div>')
        css = b':root {color:black;} /*' + b'x' * 128_000 + b'*/'

        class Site(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                wire.append(self.path)
                if self.path in ("/", "/pxf-settlement-outnetpub/"):
                    self.reply(html, "text/html")
                elif self.path == "/static/app.css":
                    self.reply(css, "text/css", slow=stream)
                else:
                    self.send_error(404)

            def do_POST(self):
                wire.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
                    reserved_on_wire.extend(db.execute("SELECT outcome,charged FROM production_requests WHERE path=?",
                                                       (self.path,)).fetchall())
                self.reply(b'{"status":0,"data":[{"value":7}]}', "application/json")

            def reply(self, body, media, *, slow=False):
                self.send_response(200)
                self.send_header("Cache-Control", "max-age=3600" if media == "text/css" else "no-store")
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    for offset in range(0, len(body), 8192):
                        self.wfile.write(body[offset:offset + 8192])
                        if slow:
                            time.sleep(.07)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            self.province.origin = origin
            entry = "/pxf-settlement-outnetpub/#/home" if ordinary_entry else "/#/home"
            if not ordinary_entry:
                self.state.write("directory_view_dirty", True)
            await page.goto(origin + "/" if ordinary_entry else origin + entry)
            stream = not expire_document
            with (province_owner(self.province_id),
                  patch.object(GateRegistration, "plan", lambda _, spec: {"dataset": spec.id, "entry": entry}),
                  patch.object(GateRegistration, "same_route", lambda _, url, route, site: url == site + route)):
                engine = self.engine()
                engine.acquire()
                try:
                    log = ProductionLog(engine.ledger, "entry-remount-fixture")
                    gate = production.ProductionGate(page, engine, log, asyncio.Event(), dataset_paths=frozenset({"/data/AA"}),
                                                     background_paths=(), telemetry_paths=())
                    if stream:
                        gate.timeout = .5
                        gate.navigation_registration = replace(gate.navigation_registration, production_entry_remount_max_seconds=3)
                    attach = page.context.new_cdp_session
                    trace = []
                    frame_navigated = EntryRemount.frame_navigated
                    loop = asyncio.get_running_loop()
                    commit_event, expired_id = loop.create_future(), loop.create_future()
                    release_commit = commit_delay is None

                    def hold_commit(remount, event):
                        if release_commit or event["frame"]["id"] != remount.frame_id:
                            return frame_navigated(remount, event)
                        if not commit_event.done():
                            commit_event.set_result(event)
                        return False

                    async def deliver_commit():
                        nonlocal release_commit
                        network_id = await expired_id
                        event = await commit_event
                        self.assertEqual(event["frame"]["loaderId"], network_id)
                        self.assertTrue(gate.entry_draining, "the failed allow must close business admission before waiting")
                        if late_business:
                            self.assertTrue(await page.evaluate("""() => fetch('/late-during-commit',
                                {method:'POST', body:'{}'}).then(() => false, () => true)"""))
                        if commit_outcome == "timeout":
                            return
                        await asyncio.sleep(commit_delay)
                        if commit_outcome == "mismatch":
                            event = {**event, "frame": {**event["frame"], "loaderId": "unrelated-fixture-loader"}}
                        release_commit = True
                        gate.entry_remount_cdp._impl_obj.emit("Page.frameNavigated", event)

                    async def instrument(target):
                        session = await attach(target)
                        send = session.send
                        paused_ids, received = {}, asyncio.Event()

                        def response_seen(event):
                            if event.get("type") == "Document":
                                trace.append(("document_response", event["response"]["status"]))
                                received.set()

                        def paused(event):
                            if event.get("resourceType") == "Document":
                                paused_ids[event["requestId"]] = event["networkId"]
                                trace.append(("document_paused", event["responseStatusCode"]))

                        async def command(method, params=None):
                            result = await send(method, params)
                            if method == "Fetch.continueRequest" and params["requestId"] in paused_ids:
                                trace.append(("document_continued", 200))
                                if expire_document:
                                    await asyncio.wait_for(received.wait(), 3)
                                    # Deliberately reproduce the error using the same local
                                    # response ID after Chromium has accepted it once.
                                    try:
                                        await send(method, params)
                                    except Exception:
                                        if not expired_id.done():
                                            expired_id.set_result(paused_ids[params["requestId"]])
                                        raise
                            return result

                        session.on("Network.responseReceived", response_seen)
                        session.on("Fetch.requestPaused", paused)
                        session.send = command
                        return session

                    async def invoke(request):
                        if ordinary_entry:
                            async with gate.navigation("entry", request):
                                await gate.open_entry(page, origin + entry)
                            self.assertTrue(gate.closed, "entry cannot continue to the leaf before the guard settles")
                            return
                        self.assertTrue(await page.evaluate("fixtureReady"))
                        gate.expect(page.main_frame, request)
                        await page.evaluate("""({path, body}) => fetch(path, {method:'POST', body:JSON.stringify(body),
                            headers:{'Content-Type':'application/json'}}).then(r => r.json())""",
                            {"path": request["path"], "body": request["match_request_body"]})

                    engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), gate)
                    with (patch.object(page.context, "new_cdp_session", instrument),
                          patch.object(EntryRemount, "frame_navigated", hold_commit)):
                        async with guard_browser(page, gate), gate, asyncio.timeout(8):
                            if commit_delay is None:
                                await engine.tick()
                            else:
                                async with asyncio.TaskGroup() as tasks:
                                    tasks.create_task(engine.tick())
                                    tasks.create_task(deliver_commit())
                    events = [json.loads(line) for line in log.path.read_text().splitlines()]
                    self.assertIn(("document_paused", 200), trace)
                    self.assertIn(("document_response", 200), trace)
                    if expire_document:
                        attempt, = engine.ledger.db.execute("SELECT id,outcome,reason FROM attempts").fetchall()
                        rows = engine.ledger.db.execute("SELECT path,attempt_id,charged,outcome,reason FROM production_requests").fetchall()
                        self.assertEqual([tuple(row) for row in rows], [("/late-during-commit", None, 0, "not_sent",
                                                                       production.ENTRY_DRAIN_ABORT)] if late_business else [])
                        self.assertEqual(reserved_on_wire, [])
                        self.assertNotIn("/data/AA", wire)
                        self.assertNotIn("/late-during-commit", wire)
                        self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
                        if commit_outcome != "matched":
                            self.assertEqual(engine.state.blocked()["reason"], GUARD_FAILED)
                            self.assertEqual(tuple(attempt)[1:], ("failed", GUARD_FAILED))
                            failure, = [event for event in events if event["event"] == GUARD_FAILED]
                            self.assertEqual((failure["entry_document"], failure["entry_commit"], failure["official_attempt_id"]),
                                             (True, commit_outcome, attempt["id"]))
                            self.assertFalse(any(event["event"] == GUARD_REQUEST_GONE for event in events))
                            return
                        self.assertIsNone(engine.state.blocked(), (wire, trace, events))
                        self.assertEqual(tuple(attempt)[1:], ("not_sent", GUARD_REQUEST_GONE))
                        self.assertEqual(engine.ledger.task("AA", DAY)["status"], "pending")
                        self.assertFalse(engine.ledger.consumed("AA", DAY))
                        failure, = [event for event in events if event["event"] == GUARD_REQUEST_GONE]
                        intent, = [event for event in events if event["event"] == "production_navigation_intent"]
                        self.assertEqual(failure["navigation_id"], intent["navigation_id"])
                        self.assertEqual((failure["entry_remount"], failure["error_category"], failure["http_status"]),
                                         (not ordinary_entry, "invalid_interception_id", 200))
                        if ordinary_entry:
                            self.assertIn("/pxf-settlement-outnetpub/", wire)
                            self.assertFalse(any(row["event"].endswith("remount") for row in events))
                        if commit_delay is not None:
                            waiting, = [row for row in events if row["event"] == "production_entry_document_commit_wait"]
                            committed, = [row for row in events if row["event"] == "production_entry_navigation_committed"]
                            self.assertLess(events.index(waiting), events.index(committed))
                            self.assertLess(events.index(committed), events.index(failure))
                            for event in (waiting, committed, failure):
                                self.assertEqual((event["official_attempt_id"], event["navigation_id"], event["network_id"],
                                                  event["frame_id"]), (attempt["id"], intent["navigation_id"],
                                                                      expired_id.result(), waiting["frame_id"]))
                            if late_business:
                                aborted, = [row for row in events if row["event"] == "business_aborted"]
                                self.assertLess(events.index(waiting), events.index(aborted))
                                self.assertLess(events.index(aborted), events.index(committed))
                    else:
                        self.assertIsNone(engine.state.blocked(), (wire, trace, events))
                        self.assertEqual(engine.ledger.task("AA", DAY)["status"], "saved", (wire, trace, events))
                        self.assertEqual(reserved_on_wire, [("pending", 1)])
                        self.assertEqual(wire, ["/", "/static/app.css", "/", "/static/app.css", "/data/AA"])
                        for event in ("request", "response"):
                            self.assertEqual([row["path"] for row in events if row["event"] == event
                                              and row.get("category") == "static"], ["/", "/static/app.css"])
                        extension, = [row for row in events if row["event"] == "production_entry_static_assets_wait_extended"]
                        self.assertGreater(extension["received_bytes"], 0)
                finally:
                    await local_recon.ReconFixture.cancel_finished_waiters(self)
                    engine.release()
