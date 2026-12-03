"""Opt-in Chromium check against a loopback HTTP fixture in a fresh profile."""
import asyncio
from contextlib import asynccontextmanager, closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos.browser.navigation_inspection import inspection_expression
from pmos.browser.popup_cdp import PopupCDP
from pmos.contracts import canonical
from pmos.ledger import Ledger
from pmos.pacing import Policy
from pmos.production_accounting import SCHEMA as ACCOUNTING, ProductionLog
from pmos.production_attachment_inspection import AttachmentFileInspection, AttachmentPopup, POPUP_PATH, REASON as FILE_REASON, STAGE as FILE_STAGE
from pmos.production_attachment_writes import APPROVAL as WRITE_APPROVAL, CATEGORY as WRITE_CATEGORY, PATHS as WRITE_PATHS
from pmos.production_candidates import LIMIT, SCHEMA
from pmos.production_navigation_inspection import (
    ATTACHMENT_AUTO, ATTACHMENT_CLICK, ATTACHMENT_PATH, InspectionGate, inspect_menus, plan_inspection,
)
from pmos.province_registry import registration
from pmos.spec import DatasetSpec
from pmos.state import StateStore


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
class NavigationInspectionFixture(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def browser_fixture(self, handler, *, remote_debug=False, popup_blocking=False):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            origin = f"http://127.0.0.1:{server.server_port}"
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                async with async_playwright() as driver:
                    options = {"headless": True, "channel": os.environ.get("PMOS_LOCAL_UI_CHANNEL"),
                               "args": ["--proxy-server=http://127.0.0.1:9", "--disable-background-networking"]}
                    if popup_blocking:
                        options["ignore_default_args"] = ["--disable-popup-blocking"]
                    if remote_debug:
                        with tempfile.TemporaryDirectory() as profile:
                            options["args"].append("--remote-debugging-port=0")
                            context = await driver.chromium.launch_persistent_context(profile, service_workers="block", **options)
                            try:
                                port, path = (Path(profile) / "DevToolsActivePort").read_text().splitlines()[:2]
                                page = context.pages[0]
                                page.fixture_cdp = f"ws://127.0.0.1:{port}{path}"
                                yield page, origin
                            finally:
                                await context.close()
                        return
                    browser = await driver.chromium.launch(**options)
                    try:
                        context = await browser.new_context(service_workers="block")
                        yield await context.new_page(), origin
                    finally:
                        await browser.close()
            finally:
                server.shutdown()
                thread.join()

    async def test_chromium_redirect_admission_and_component_read_boundary(self):
        wire = []

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                wire.append(self.path)
                if self.path == "/from":
                    self.send_response(302)
                    self.send_header("Location", "/to")
                    self.end_headers()
                    return
                payload, media = ((b'{"status":0}', "application/json") if self.path == "/to" else
                    (b'<html><link rel="icon" href="data:,"><div id="report">fixture</div></html>', "text/html"))
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        async with self.browser_fixture(Site) as (page, origin):
            await page.goto(origin + "/fixture", timeout=5000)
            await self.check_page_reads(page, origin)
            with tempfile.TemporaryDirectory() as temporary:
                await self.check_wire(page, origin, Path(temporary), wire)

    async def test_popup_first_document_can_reach_wire_before_a_late_attach(self):
        loop = asyncio.get_running_loop()
        trace = []
        received = asyncio.Event()
        created = asyncio.Event()
        attached = asyncio.Event()
        targets = {}

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith(POPUP_PATH + "?"):
                    loop.call_soon_threadsafe(trace.append, "wire")
                    loop.call_soon_threadsafe(received.set)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b'<link rel="icon" href="data:,">')

            def log_message(self, *args):
                pass

        async with self.browser_fixture(Site, remote_debug=True) as (page, origin):
            await page.goto(origin + "/fixture")
            opener = await page.context.new_cdp_session(page)
            opener_id = (await opener.send("Target.getTargetInfo"))["targetInfo"]["targetId"]

            def event(message):
                info = message["params"].get("targetInfo", {})
                if info.get("openerId") != opener_id:
                    return
                if message["method"] == "Target.targetCreated":
                    targets[info["targetId"]] = info
                    trace.append("created")
                    created.set()
                elif message["method"] == "Target.attachedToTarget":
                    trace.append(("attached", message["params"]["waitingForDebugger"]))
                    attached.set()

            cdp = PopupCDP(event, 5)
            await cdp.open({"cdp_url": page.fixture_cdp})
            try:
                await cdp.send("Target.setDiscoverTargets", {"discover": True})
                for blank in (False, True):
                    with self.subTest(blank=blank):
                        trace.clear()
                        targets.clear()
                        received.clear()
                        created.clear()
                        attached.clear()
                        async with asyncio.timeout(5):
                            await page.evaluate("""([blank, path]) => {
                                const button = document.createElement('button');
                                button.onclick = () => {
                                    if (!blank) window.open(path, '_blank');
                                    else window.open('about:blank', '_blank').location = path;
                                };
                                button.click();
                            }""", [blank, POPUP_PATH + "?fixture=late"])
                            await received.wait()
                            await created.wait()
                            target, = targets
                            await cdp.send("Target.attachToTarget", {"targetId": target, "flatten": True})
                            await attached.wait()
                            await cdp.send("Target.closeTarget", {"targetId": target})
                        self.assertCountEqual(trace[:2], ["created", "wire"])
                        self.assertEqual(trace[2:], [("attached", False)])
            finally:
                await opener.detach()
                await cdp.close()

    async def test_script_click_without_user_gesture_does_not_create_popup(self):
        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b'''<link rel="icon" href="data:,"><button>Open</button><script>
                  const button = document.querySelector('button');
                  button.onclick = e => {
                    const activation = navigator.userActivation.isActive;
                    const child = window.open('about:blank', '_blank');
                    window.clickProof = [e.isTrusted, activation, child !== null];
                  };
                </script>''')

            def log_message(self, *args):
                pass

        async with self.browser_fixture(Site, popup_blocking=True) as (page, origin):
            await page.goto(origin + "/fixture")
            session = await page.context.new_cdp_session(page)
            try:
                await session.send("Runtime.evaluate", {"expression": "document.querySelector('button').click()", "userGesture": False})
                result = await session.send("Runtime.evaluate", {"expression": "window.clickProof", "returnByValue": True})
                self.assertEqual(result["result"]["value"], [False, False, False])
                self.assertEqual(page.context.pages, [page])
                async with page.expect_popup() as popup:
                    await page.locator("button").click()
                self.assertEqual(await page.evaluate("clickProof"), [True, True, True])
                await (await popup.value).close()
            finally:
                await session.detach()

    async def test_hl236_real_navigator_leaf_reads_after_visibility_guard(self):
        async with self.hl236_fixture() as fixture:
            await self.check_hl236_navigation_fixture(fixture)

    @asynccontextmanager
    async def hl236_fixture(self, *, request_timeout=5):
        try:
            from pmos.browser.heilongjiang_navigation import COMPREHENSIVE
        except ModuleNotFoundError as error:
            if error.name != "pmos.browser.heilongjiang_navigation":
                raise
            self.skipTest("requires merged Heilongjiang navigator")
        fixture = Path(__file__).with_name("fixtures")
        html = (fixture / "hl236_navigation_inspection.html").read_bytes()
        html += b"<script>" + (fixture / "disclosure_el_tree.js").read_bytes() + b"""
          const fixtureAside = document.querySelector('#aside');
          const fixtureRoots = Object.values(document.querySelector('#header').__vue__.menuBoxObj).flat();
          fixtureAside.textContent = 'Synthetic tree';
          Object.assign(fixtureAside.__vue__, {$el:fixtureAside, $refs:{tree:fixtureDisclosureTree(fixtureRoots, {opened:0})}});
        </script>"""
        script_name = "heilongjiang_inspect_directory"
        directory = fixture.parents[1] / "provinces/heilongjiang/scripts"
        script = (directory / (script_name + ".js")).read_text(encoding="utf-8")
        document_path, route = COMPREHENSIVE.split("#", 1)
        target = "/px-settlement-infpubquery/ipDisclosureApply/getDataJykstzgk"
        wire = []
        queries = []
        file_prepaid = []
        popup_prepaid = []
        write_prepaid = []
        parent_auth_prepaid = []
        column = "fixture-column-value"
        rows = [{"infoCode": column, "guid": "fixture-row-" + str(index),
                 "attachment": [{"id": "fixture-file-" + str(index)}], "title": "合成公告"}
                for index in range(3)]
        payload = canonical({"status": 0, "data": {"list": rows}})
        file_body = b"%PDF-1.4\nsynthetic\x00\xff\n%%EOF"
        file_path = "/fixture-files/fixture-private-filename.pdf?signature=fixture-private-value"
        opaque_path = "/fixture-files/opaque-private-segment?signature=fixture-private-value"
        popup_auth = "/px-common-authcenter/auth/v2/information"
        popup_clock = "/px-gateway/systemTime/getSystemTime"
        parent_auth = "/px-common-authcenter/sso/token"

        def popup_charged(path):
            with closing(sqlite3.connect(ledger_path)) as audit:
                popup_prepaid.append((path, audit.execute("""SELECT category, request_number
                    FROM production_candidate_navigation_requests WHERE stage=? AND outcome='reserved'
                    AND category LIKE 'attachment_popup_%'""", (FILE_STAGE,)).fetchall()))

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                wire.append(self.path)
                if self.path.startswith(POPUP_PATH + "?"):
                    popup_charged(self.path)
                    if "mode=popupRedirect" in self.path:
                        self.send_response(302)
                        self.send_header("Location", "/fixture-popup/escaped")
                        self.end_headers()
                        return
                    self.reply(b'<link rel="icon" href="data:,"><script src="/fixture-popup/bootstrap.js"></script>', "text/html")
                elif self.path == "/fixture-popup/bootstrap.js":
                    popup_charged(self.path)
                    self.reply(b"""(async () => {
                      const {file, mode} = Object.fromEntries(new URLSearchParams(location.search));
                      await fetch('/px-common-authcenter/auth/v2/information', {method:'POST'});
                      await fetch('/px-common-authcenter/auth/unregistered?file=' + file, {method:'POST'}).catch(() => {});
                      await fetch('/px-gateway/systemTime/getSystemTime', {method:'POST'});
                      await fetch('/fixture-popup/mismatch?file=' + file + '-suffix').catch(() => {});
                      if (mode === 'noFile') return;
                      if (mode === 'popupDownload') {
                        location.assign('/fixture-popup/download?file=' + file);
                        return;
                      }
                      const options = {method:'POST',headers:{'Content-Type':'application/json'},
                                       body:JSON.stringify({request:{file}})};
                      if (mode === 'success') {
                        await fetch('/px-settlement-infpubquery/ipSearchApply/readingAdd', options).catch(() => {});
                      }
                      const result = fetch('/fixture-popup/file', options);
                      fetch('/fixture-popup/second', options).catch(() => {});
                      await result.then(response => response.arrayBuffer());
                    })().catch(() => {});""", "application/javascript")
                elif self.path.startswith("/fixture-popup/download?"):
                    popup_charged(self.path)
                    self.reply(file_body, "application/pdf", disposition="attachment; filename=fixture-private-filename.pdf")
                elif self.path.startswith("/leaf-"):
                    self.reply(b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>', "image/svg+xml")
                elif self.path.startswith("/fixture-files/"):
                    with closing(sqlite3.connect(ledger_path)) as audit:
                        file_prepaid.append(audit.execute("""SELECT method,path,stage,request_number
                            FROM production_candidate_navigation_requests WHERE stage=? AND outcome='reserved'""",
                                                        (FILE_STAGE,)).fetchall())
                    if self.path.startswith("/fixture-files/address?"):
                        self.reply(canonical({"status": 0, "data": {"downloadUrl": opaque_path}}), "application/json")
                    elif self.path.startswith("/fixture-files/redirect?"):
                        self.send_response(302)
                        self.send_header("Location", file_path)
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                    else:
                        self.reply(file_body, "application/pdf", disposition="attachment; filename=fixture-private-filename.pdf")
                else:
                    blank = b'<link rel="icon" href="data:,">'
                    self.reply(html if self.path == document_path else blank, "text/html; charset=utf-8")

            def do_POST(self):
                wire.append(self.path)
                posted = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path == target:
                    with closing(sqlite3.connect(ledger_path)) as audit:
                        prepaid = audit.execute("""SELECT stage,request_number FROM production_candidate_navigation_requests
                            WHERE path=? AND outcome='reserved'""", (target,)).fetchall()
                    queries.append((json.loads(posted), prepaid))
                    self.reply(payload, "application/json; charset=utf-8")
                elif self.path in WRITE_PATHS:
                    with closing(sqlite3.connect(ledger_path)) as audit:
                        prepaid = audit.execute("""SELECT sequence,request_number FROM production_candidate_navigation_requests
                            WHERE stage=? AND category=? AND path=? AND outcome='reserved'""",
                                                (FILE_STAGE, WRITE_CATEGORY, self.path)).fetchall()
                    write_prepaid.append((self.path, posted, prepaid))
                    mode = json.loads(posted).get("mode") if posted else None
                    if mode == "redirect":
                        self.send_response(307)
                        self.send_header("Location", WRITE_PATHS[1])
                        self.end_headers()
                    elif mode == "protected":
                        self.reply(b'{"status":429,"message":"fixture-private-response"}', "application/json", status=429)
                    elif mode == "challenge":
                        self.reply(b'<html><form class="geetest_holder">fixture-private-response</form></html>', "text/html")
                    elif mode == "frequent":
                        self.reply(canonical({"status": 0, "message": "访问频繁 fixture-private-response"}), "application/json")
                    else:
                        response = {"status": 0, "data": {"success": True, "fixture-private-key": "fixture-private-response"}}
                        self.reply(canonical(response), "application/json")
                elif self.path in (popup_auth, popup_clock, "/fixture-popup/file"):
                    popup_charged(self.path)
                    if self.path == "/fixture-popup/file":
                        self.reply(file_body, "application/pdf", disposition="attachment; filename=fixture-private-filename.pdf")
                    else:
                        self.reply(b'{"status":0}', "application/json")
                elif self.path == parent_auth:
                    with closing(sqlite3.connect(ledger_path)) as audit:
                        reserved = audit.execute("""SELECT sequence,request_number
                            FROM production_candidate_navigation_requests
                            WHERE stage=? AND category='attachment_parent_auth' AND path=? AND outcome='reserved'""",
                            (FILE_STAGE, parent_auth)).fetchall()
                    if reserved:
                        parent_auth_prepaid.append(reserved)
                    if self.headers.get("X-Fixture-Auth-Mode") == "authProtected":
                        self.reply(b'{"status":401}', "application/json", status=401)
                    else:
                        self.reply(b'{"status":0}', "application/json")
                elif self.path == "/fixture-files/preopen":
                    with closing(sqlite3.connect(ledger_path)) as audit:
                        file_prepaid.append(audit.execute("""SELECT request_number FROM production_candidate_navigation_requests
                            WHERE stage=? AND category='attachment_parent_business' AND outcome='reserved'""", (FILE_STAGE,)).fetchall())
                    protected = json.loads(posted)["mode"] == "popupParentProtected"
                    self.reply(b'{"status":429}' if protected else b'{"status":0}', "application/json", status=429 if protected else 200)
                else:
                    self.reply(b'{"status":0}', "application/json")

            def reply(self, body, media, *, disposition=None, status=200):
                self.send_response(status)
                self.send_header("Content-Type", media)
                if disposition:
                    self.send_header("Content-Disposition", disposition)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        digest = sha256(b"fixture-menu").hexdigest()
        binding = {"dataset": "HL236", "component": "operationOrganizationQuery", "queryText": "查 询",
                   "documentPath": document_path, "route": route, "menuIdentitySha256": digest,
                   "periodKind": "snapshot", "preparePageSize": 20, "wirePageFields": ["pageInfo.pageNum", "pageInfo.pageSize"]}
        spec = DatasetSpec("HL236", "合成公告", "enabled", {"kind": "snapshot"},
                           {"transport": "component", "frame": COMPREHENSIVE, "path": target, "args": [None, 1, 20],
                            "method": "POST", "pagination": {"page": "args.1", "records": "data.list"},
                            "prepare": [{"script": "heilongjiang_bind_query", "args": binding}]}, {"kind": "json"},
                           source={"menu_path": ["综合披露", "合成目录", "合成公告"], "menu_identity_sha256": digest,
                                   "attachment_metadata_contract": {"fields": {"id": "guid"},
                                                                    "attachments": {"path": "attachment", "id": "id"}},
                                   "decoder_contract": {"profile": "directory", "directory_ownership": {
                                       "request_field": "data.menuId", "request_sha256": sha256(canonical(column)).hexdigest(),
                                       "response": {"row_field": "infoCode", "column_sha256": sha256(canonical(column)).hexdigest()},
                                   }}})

        async def no_op():
            pass

        async with self.browser_fixture(Site, remote_debug=True) as (page, origin):
            with tempfile.TemporaryDirectory() as temporary, closing(Ledger(Path(temporary) / "ledger.sqlite3")) as ledger:
                ledger_path = Path(temporary) / "ledger.sqlite3"
                policy = Policy(response_interval_seconds=.2, request_timeout_seconds=request_timeout)
                province = SimpleNamespace(id="heilongjiang", origin=origin, policy=policy, browser={},
                                           browser_config=lambda: {"cdp_url": page.fixture_cdp},
                                           scripts=lambda: {script_name: script})
                state = StateStore(Path(temporary) / "state")
                engine = SimpleNamespace(province=province, policy=policy, instance=Path(temporary), state=state,
                                         ledger=ledger, clock=ledger.clock)
                ledger.db.executescript(ACCOUNTING + SCHEMA)

                async def attach(_province):
                    return SimpleNamespace(stop=no_op), page

                actions = []
                file_actions = []

                async def inspect(run, attachment_rows=None, *, change_button=None, double_attempt=False, after_leaf=False,
                                  attachment_click=None, double_file_action=False, change_before_file=None,
                                  change_after_file=None, max_requests=120, approval=None):
                    plans, inspector = plan_inspection(province, registration(province.id), ["HL236"], {"HL236": spec},
                                                       attachment_rows=attachment_rows, attachment_click=attachment_click,
                                                       approval=approval)
                    await page.goto(origin + "/fixture", timeout=5000)
                    receipt = canonical({"approval": approval, "targets": [plan.receipt() for plan in plans]})
                    ledger._write("INSERT INTO production_candidate_runs(run,receipt_json,receipt_sha256) VALUES(?,?,?)",
                                  (run, receipt.decode(), sha256(receipt).hexdigest()))
                    frame = page.main_frame
                    evaluate = frame.evaluate

                    async def evaluate_fixture(expression, argument=None):
                        phase = argument.get("phase") if isinstance(argument, dict) else None
                        if phase == "first" and after_leaf:
                            await evaluate("() => document.dispatchEvent(new Event('fixture-ready-to-read'))")
                        if phase == ATTACHMENT_CLICK:
                            if change_button:
                                await evaluate(change_button)
                            first = await evaluate(expression, argument)
                            actions.append(first)
                            if double_attempt:
                                actions.append(await evaluate(expression, argument))
                            return first
                        if phase == FILE_STAGE:
                            if change_before_file:
                                await evaluate(change_before_file)
                            first = await evaluate(expression, argument)
                            file_actions.append(first)
                            if double_file_action:
                                file_actions.append(await evaluate(expression, argument))
                            if change_after_file:
                                await evaluate(change_after_file)
                            return first
                        return await evaluate(expression, argument)

                    with patch.object(frame, "evaluate", evaluate_fixture):
                        return await inspect_menus(engine, ProductionLog(ledger, run), plans, inspector, max_requests,
                                                   {target}, [], [], attach, asyncio.Event())

                yield SimpleNamespace(inspect=inspect, engine=engine, page=page, origin=origin, script=script,
                                      comprehensive=COMPREHENSIVE, document_path=document_path, route=route, digest=digest,
                                      target=target, wire=wire, queries=queries, actions=actions, file_actions=file_actions,
                                      popup_prepaid=popup_prepaid, file_prepaid=file_prepaid, write_prepaid=write_prepaid,
                                      parent_auth_prepaid=parent_auth_prepaid, parent_auth=parent_auth,
                                      rows=rows, payload=payload, file_body=file_body, file_path=file_path, opaque_path=opaque_path,
                                      popup_auth=popup_auth, column=column)

    async def check_hl236_navigation_fixture(self, fixture):
        inspect, engine, page, origin, script = fixture.inspect, fixture.engine, fixture.page, fixture.origin, fixture.script
        COMPREHENSIVE, document_path, route, digest = fixture.comprehensive, fixture.document_path, fixture.route, fixture.digest
        target, wire, queries, actions, file_actions = fixture.target, fixture.wire, fixture.queries, fixture.actions, fixture.file_actions
        popup_prepaid, file_prepaid, ledger = fixture.popup_prepaid, fixture.file_prepaid, engine.ledger
        rows, payload, file_body, file_path = fixture.rows, fixture.payload, fixture.file_body, fixture.file_path
        opaque_path, popup_auth, column = fixture.opaque_path, fixture.popup_auth, fixture.column

        result = await inspect("with-comment")
        item, = result["items"]
        self.assertEqual((item["outcome"], result["reason"], result["block"]),
                         ("inspected", None, None))
        self.assertIsNotNone(item["first"])
        self.assertIsNotNone(item["stable"])
        self.assertEqual(len([row for row in result["requests"] if row["stage"] == "leaf" and row["http_status"] == 200]), 4)
        self.assertEqual((result["targets_sent"], result["requests_reserved"]), (0, 5))
        probe = await page.evaluate_handle(script, {"origin": origin, "documentPath": document_path,
                                                   "route": route, "menuSha256": digest})
        try:
            self.assertIsInstance(await probe.evaluate("probe => probe(false)"), dict)
        finally:
            await probe.dispose()

        await page.evaluate("() => sessionStorage.setItem('fixture_skip_comment', '1')")
        result = await inspect("without-comment")
        item, = result["items"]
        self.assertEqual((result["reason"], item["outcome"], item["same"]), (None, "inspected", True))
        self.assertEqual(item["first"]["mount_generation"], item["stable"]["mount_generation"])
        self.assertIn("$data.queryParam.data.menuId", [field["path"] for field in item["stable"]["fields"]])
        self.assertNotIn("fixture-column-value", str(result))
        self.assertNotIn(target, wire)

        await page.evaluate("() => sessionStorage.setItem('fixture_duplicate_query', '1')")
        for stage in ("leaf", ATTACHMENT_AUTO, ATTACHMENT_CLICK):
            with self.subTest(stage=stage):
                wire.clear()
                queries.clear()
                actions.clear()
                manual, delayed = stage == ATTACHMENT_CLICK, stage == ATTACHMENT_AUTO
                await page.evaluate("""({manual, delayed}) => {
                  sessionStorage.removeItem('fixture_query_after_leaf');
                  if (delayed) sessionStorage.setItem('fixture_query_after_leaf', '1');
                  if (manual) sessionStorage.setItem('fixture_manual_query', '1');
                }""", {"manual": manual, "delayed": delayed})
                result = await inspect(f"attachment-controls-{stage}", attachment_rows=[0, 1, 2],
                                       double_attempt=manual, after_leaf=delayed)
                item, = result["items"]
                leaf = item["disclosure_navigation"]
                self.assertEqual((leaf["disclosure_tree_node_found_before_expansion"], leaf["disclosure_ancestors_expanded"]),
                                 (False, 1))
                proof = item["attachment_query"]
                self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (1, 6, None), result)
                self.assertEqual(wire.count(target), 1)
                accepted, = [row for row in result["requests"] if row["path"] == target and row["request_number"]]
                self.assertEqual((accepted["stage"], accepted["outcome"]), (stage, "finished"))
                self.assertEqual(queries, [({"data": {"menuId": column}}, [(stage, accepted["request_number"])])])
                denied, = [row for row in result["requests"] if row["path"] == target and row["outcome"] == "not_sent"]
                self.assertEqual((denied["reason"], denied["request_number"]), ("candidate_attachment_query_limit", None))
                self.assertFalse(any(path.startswith(ATTACHMENT_PATH) for path in wire))
                self.assertEqual((proof["request_matches"], proof["response_matches"], proof["sha256"]),
                                 (True, True, sha256(payload).hexdigest()))
                self.assertEqual((engine.instance / proof["original"]).read_bytes(), payload)
                self.assertEqual(item["attachment_controls"]["status"], "inspected")
                self.assertEqual([row["row"] for row in item["attachment_controls"]["rows"]], [0, 1, 2])
                for row in item["attachment_controls"]["rows"]:
                    control, = row["controls"]
                    self.assertEqual((row["status"], control["path"], control["target"], control["query_id_matches"],
                                      control["has_click_handler"], control["expected_behavior"]),
                                     ("inspected", ATTACHMENT_PATH, "_blank", {"fileId": True}, False, "new_tab"))
                self.assertEqual(await page.evaluate("[queryClicks, attachmentClicks]"), [int(manual), 0])
                self.assertEqual(actions, ["clicked", "already_clicked"] if manual else [])
                self.assertEqual(page.context.pages, [page])

        wire.clear()
        actions.clear()
        await page.evaluate("""() => {
          sessionStorage.setItem('fixture_query_after_leaf', '1');
          sessionStorage.setItem('fixture_query_url_mismatch', '1');
        }""")
        result = await inspect("attachment-auto-url-mismatch", attachment_rows=[0], after_leaf=True)
        item, = result["items"]
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (0, 5, None), result)
        self.assertFalse(any(path.startswith(target) for path in wire))
        self.assertEqual(item["attachment_query"]["reason"], "candidate_navigation_target_not_sent")
        self.assertEqual(item["attachment_query"]["scope_refusal"], "url_mismatch")
        self.assertEqual(item["attachment_controls"], {"status": "query_unverified", "rows": []})
        self.assertEqual(actions, [])
        await page.evaluate("""() => {
          sessionStorage.removeItem('fixture_query_after_leaf');
          sessionStorage.removeItem('fixture_query_url_mismatch');
        }""")

        button_changes = {
            "ambiguous": ("button_not_unique", "button.after(button.cloneNode(true));"),
            "outside-report": ("button_not_found", "document.querySelector('#header').append(button);"),
            "other-view": ("button_not_found", """
                const other = document.createElement('div');
                other.__vue__ = {$el: other, $data: {viewId: 'other-view'}};
                button.after(other);
                other.append(button);
            """),
            "pagination": ("button_not_found", "document.querySelector('.el-pagination').append(button);"),
            "hidden": ("button_not_found", "button.hidden = true;"),
            "disabled": ("button_not_found", "button.disabled = true;"),
            "changed-menu": ("view_unconfirmed", "button.parentElement.__vue__.$data.viewId = 'other-menu';"),
            "changed-model": ("view_unconfirmed", "button.parentElement.__vue__.$data.queryParam.data.menuId = 'other-column';"),
        }
        for name, (reason, change) in button_changes.items():
            with self.subTest(button=name):
                wire.clear()
                result = await inspect(name, attachment_rows=[0], change_button=(
                    "() => { const button = document.querySelector('#report button'); " + change + " }"))
                item, = result["items"]
                self.assertEqual(item["attachment_query"]["reason"], "candidate_attachment_query_" + reason, result)
                self.assertEqual((result["targets_sent"], result["block"]), (0, None))
                self.assertNotIn(target, wire)
                self.assertEqual(await page.evaluate("[queryClicks, attachmentClicks]"), [0, 0])

        def formal_counts():
            return [ledger.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("tasks", "attempts", "attempt_identities", "production_requests")]

        before = formal_counts()
        cases = {
            "direct": ("same_origin_direct", ["/fixture-files/direct?fileId=fixture-file-0"], []),
            "address": ("address_then_download", ["/fixture-files/address?fileId=fixture-file-0", opaque_path], ["location"]),
            "redirect": ("address_then_download", ["/fixture-files/redirect?fileId=fixture-file-0", file_path], []),
            "popup": ("new_tab", [], ["window_open"]),
            "popupExternal": ("new_tab", [], ["window_open"]),
            "blob": ("blob", ["/fixture-files/direct?fileId=fixture-file-0"], ["create_object_url", "anchor_download"]),
            "detail": ("detail_page", [], ["location"]),
            "detailHash": ("detail_page", [], ["location"]),
        }
        for mode, (mechanism, expected, signals) in cases.items():
            with self.subTest(mode=mode):
                wire.clear()
                file_prepaid.clear()
                file_actions.clear()
                await page.evaluate("mode => sessionStorage.setItem('fixture_attachment_mode', mode)", mode)
                if mode == "direct":
                    result = await inspect("read-handler-only", attachment_rows=[0])
                    control, = result["items"][0]["attachment_controls"]["rows"][0]["controls"]
                    self.assertEqual(control["handler"], {"methods": ["direct"],
                        "paths": ["/fixture-files/:file.pdf", "/fixture-files/direct"], "signals": []})
                    self.assertFalse(any(path.startswith("/fixture-files/") for path in wire))
                    self.assertEqual(await page.evaluate("attachmentClicks"), 0)
                    await page.evaluate("() => sessionStorage.setItem('fixture_delayed_file', '1')")
                    wire.clear()
                result = await inspect(f"file-{mode}", attachment_rows=[0, 1, 2], attachment_click=0,
                                       double_file_action=mode == "direct")
                item, = result["items"]
                evidence = item["attachment_file"]
                control, = item["attachment_controls"]["rows"][0]["controls"]
                self.assertEqual((control["element_type"], control["vue_method"], control["handler"]["methods"],
                                  control["handler"]["signals"]), ("span", True, [mode], signals))
                self.assertEqual((evidence["click"], evidence["mechanism"], result["block"]),
                                 ("clicked", mechanism, None), result)
                self.assertEqual(evidence["parent_sha256"], sha256(canonical(rows[0]["guid"])).hexdigest())
                self.assertEqual(evidence["reference_sha256"], sha256(canonical(rows[0]["attachment"][0]["id"])).hexdigest())
                self.assertEqual([path for path in wire if path.startswith("/fixture-files/")], expected)
                self.assertEqual(await page.evaluate("attachmentClicks"), 2 if mode == "blob" else 1)
                self.assertEqual(file_actions[0].keys(), {"x", "y"})
                self.assertEqual(file_actions[1:], ["already_clicked"] if mode == "direct" else [])
                self.assertIs(evidence["action"]["trusted_click"], True)
                self.assertEqual((page.context.pages, page.url), ([page], origin + COMPREHENSIVE))
                self.assertEqual(result["targets_sent"], 1)
                self.assertEqual(len(file_prepaid), len(expected))
                self.assertTrue(all(len(entries) == 1 for entries in file_prepaid), file_prepaid)
                self.assertEqual([entries[0][3] for entries in file_prepaid],
                                 [hop["request_number"] for hop in evidence["requests"]])
                for field in ("fixture-file-0", "fixture-row-0", "fixture-private-value", "fixture-private-filename",
                              "opaque-private-segment"):
                    self.assertNotIn(field, json.dumps(evidence))
                if mode in ("direct", "address", "redirect"):
                    original = evidence["original"]
                    digest = sha256(file_body).hexdigest()
                    self.assertEqual((original["sha256"], original["bytes"]), (digest, len(file_body)))
                    self.assertEqual((engine.instance / original["path"]).read_bytes(), file_body)
                    self.assertEqual(list((engine.instance / original["path"]).parent.iterdir()), [engine.instance / original["path"]])
                    self.assertTrue(evidence["requests"][0]["reference_matches"])
                    self.assertEqual(evidence["requests"][-1]["content_type"], "application/pdf")
                    self.assertTrue(evidence["requests"][-1]["has_content_disposition"])
                else:
                    self.assertIsNone(evidence["original"])
                    self.assertFalse((engine.instance / "evidence" / "navigation_inspections" / f"file-{mode}" / "attachments").exists())
                if mode == "direct":
                    self.assertIn("repeat_click", {event["kind"] for event in evidence["events"]})
                    denied = [row for row in result["requests"] if row["stage"] == FILE_STAGE and not row["request_number"]]
                    self.assertEqual([row["reason"] for row in denied], [FILE_REASON + "request_limit"] * 2)
                    await page.evaluate("() => sessionStorage.removeItem('fixture_delayed_file')")
                if mode in ("popup", "popupExternal"):
                    self.assertIn({"kind": "new_tab", "same_origin": mode == "popup", "path": "/fixture-files/popup/:part"}, evidence["events"])

        for mode, budget in (("popupDetail", 120), ("popupDownload", 120), ("popupRedirect", 120),
                             ("popupDetail", 8), ("popupBlank", 120), ("popupBlankCross", 120)):
            with self.subTest(mode=mode, budget=budget):
                wire.clear()
                popup_prepaid.clear()
                await page.evaluate("mode => sessionStorage.setItem('fixture_attachment_mode', mode)", mode)
                result = await inspect(f"{mode}-{budget}", attachment_rows=[0], attachment_click=0, max_requests=budget)
                file = result["items"][0]["attachment_file"]
                popup = file["popup"]
                self.assertTrue(popup["closed"], result)
                self.assertEqual(page.context.pages, [page])
                self.assertEqual((result["targets_sent"], result["block"]), (1, None), result)
                self.assertEqual(popup["start"], {"mode": "about_blank" if mode.startswith("popupBlank") else "direct",
                                 "target_created": True, "waiting_for_debugger": True, "guard_ready": True,
                                 "document_paused": True}, result)
                self.assertEqual(popup["outcome"], "attached")
                self.assertIs(file["action"]["trusted_click"], True)
                if mode == "popupBlankCross":
                    self.assertEqual(file["reason"], FILE_REASON + "popup_off_origin", result)
                    self.assertIsNone(file["original"])
                    self.assertIsNone(popup["open_parameters"])
                    self.assertEqual(popup["load_chain"], [])
                    self.assertFalse(any(path.startswith(POPUP_PATH) for path in wire), wire)
                    continue
                self.assertEqual({e["kind"] for e in file["events"]} & {"new_tab", "popup_limit", "popup_off_origin"},
                                 {"new_tab", "popup_limit", "popup_off_origin"})
                self.assertEqual(popup["open_parameters"], {"query_names": ["guid", "file", "mode"], "fragment_query_names": [],
                                                           "parent_matches": ["query.guid"], "reference_matches": ["query.file"]})
                self.assertEqual(len([p for p in wire if p.startswith(POPUP_PATH + "?")]), 1)
                self.assertFalse(any(p.startswith(("/fixture-popup/second", "/fixture-popup/mismatch", "/fixture-popup/escaped"))
                                     for p in wire), wire)
                self.assertFalse(any("/auth/unregistered" in p or "source=parent" in p for p in wire), wire)
                roles = [row["role"] for row in popup["load_chain"]]
                if mode == "popupRedirect":
                    self.assertEqual(roles, ["document"])
                    self.assertEqual(file["reason"], FILE_REASON + "popup_redirect_refused")
                    self.assertIsNone(file["original"])
                elif budget == 8:
                    self.assertEqual(roles, ["document", "static"])
                    self.assertEqual((file["reason"], result["requests_reserved"]), (LIMIT, 8))
                    self.assertIsNone(file["original"])
                else:
                    self.assertEqual(roles, ["document", "static", "auth", "background", "business"], result)
                    self.assertEqual(file["mechanism"], "window_open_response")
                    row, = file["requests"]
                    download = mode == "popupDownload"
                    self.assertEqual(row["parameter_proof"]["reference_matches"], ["query.file" if download else "json.request.file"])
                    self.assertEqual(row["delivery"], "navigation_response" if download else "xhr_response")
                    original = file["original"]
                    self.assertEqual((original["container_head"], original["sequence"], original["bytes"], original["sha256"]),
                                     ("%PDF", row["sequence"], len(file_body), sha256(file_body).hexdigest()))
                    self.assertEqual((engine.instance / original["path"]).read_bytes(), file_body)
                    denied = [row["reason"] for row in result["requests"] if row["request_number"] is None]
                    self.assertIn(FILE_REASON + "popup_reference_mismatch", denied)
                    auth, = [r for r in popup["load_chain"] if r["role"] == "auth"]
                    self.assertEqual((auth["path"], auth["http_status"]), (popup_auth, 200))
                    unknown_auth, = [r for r in result["requests"] if r["reason"] == FILE_REASON + "popup_auth_path_unregistered"]
                    self.assertEqual((unknown_auth["path"], unknown_auth["request_number"]),
                                     ("/px-common-authcenter/auth/unregistered", None))
                    if mode == "popupBlank":
                        parent_auth, = [r for r in result["requests"] if r["reason"] == FILE_REASON + "parent_not_admitting"
                                        and r["path"] == popup_auth]
                        self.assertIsNone(parent_auth["request_number"])
                        self.assertGreaterEqual(sum(e["kind"] == "popup_limit" for e in file["events"]), 3)
                    if not download:
                        self.assertIn(FILE_REASON + "popup_business_limit", denied)
                self.assertEqual(len(popup_prepaid), len(roles))
                for (_, reserved), row in zip(popup_prepaid, popup["load_chain"]):
                    self.assertIn(("attachment_popup_" + row["role"], row["request_number"]), reserved)
                for value in ("fixture-file-0", "fixture-row-0", "fixture-private-filename"):
                    self.assertNotIn(value, json.dumps(file))

        for mode in ("popupParentRefused", "popupParent"):
            with self.subTest(mode=mode):
                wire.clear()
                file_prepaid.clear()
                await page.evaluate("mode => sessionStorage.setItem('fixture_attachment_mode', mode)", mode)
                result = await inspect(mode, attachment_rows=[0], attachment_click=0)
                evidence = result["items"][0]["attachment_file"]
                self.assertIs(evidence["action"]["trusted_click"], True)
                self.assertIsNone(evidence["original"])
                self.assertEqual(page.context.pages, [page])
                if mode == "popupParentRefused":
                    self.assertEqual(evidence["popup"]["outcome"], "parent_request_refused_before_open")
                    self.assertEqual(evidence["reason"], FILE_REASON + "parent_request_refused_before_open")
                    denied, = [r for r in result["requests"] if r["stage"] == FILE_STAGE]
                    self.assertEqual(evidence["popup"]["parent_refusals"], [{"sequence": denied["sequence"],
                                     "path": "/fixture-files/preopen",
                                     "method": "POST", "reason": FILE_REASON + "parent_reference_mismatch",
                                     "category": "configuration", "reference_matches": False}])
                    self.assertFalse(any(path.startswith((POPUP_PATH, "/fixture-files/preopen")) for path in wire))
                else:
                    business, = evidence["requests"]
                    self.assertEqual((business["role"], business["parameter_proof"]["reference_matches"]),
                                     ("parent_business", ["json.reference"]))
                    self.assertEqual(file_prepaid, [[(business["request_number"],)]])
                    self.assertEqual(wire.count("/fixture-files/preopen"), 1)
                    self.assertEqual(evidence["popup"]["outcome"], "attached")
                    self.assertNotIn("/fixture-popup/file", wire)
                    self.assertIn(FILE_REASON + "popup_business_limit", [r["reason"] for r in result["requests"]])

        wire.clear()
        await page.evaluate("() => sessionStorage.setItem('fixture_attachment_mode', 'popupParentConfig')")
        result = await inspect("popup-parent-config", attachment_rows=[0], attachment_click=0)
        item, = result["items"]
        evidence = item["attachment_file"]
        paths = item["attachment_controls"]["rows"][0]["controls"][0]["handler"]["paths"]
        self.assertIn(POPUP_PATH, paths)
        self.assertFalse(any("fixtureConfig" in path for path in paths))
        self.assertIs(evidence["action"]["trusted_click"], True)
        self.assertIs(evidence["action"]["open_called"], False)
        self.assertEqual(evidence["popup"]["outcome"], "parent_request_refused_before_open")
        self.assertEqual((evidence["requests"], evidence["original"], result["block"]), ([], None, None))
        self.assertEqual((page.context.pages, result["targets_sent"], result["requests_reserved"]), ([page], 1, 6))
        self.assertFalse(any(path.startswith(POPUP_PATH) or "/fixtureConfig/" in path for path in wire), wire)
        refusals = evidence["popup"]["parent_refusals"]
        self.assertEqual(len(refusals), 5)
        self.assertCountEqual([r.get("exact_path") for r in refusals], [
            "/px-settlement-infpubmeex/fixtureConfig/readOptions", "/px-settlement-infpubquery/fixtureConfig/getViewSettings",
            None, None, None,
        ])
        route_rows = {r["sequence"]: r for r in result["requests"] if r["stage"] == FILE_STAGE}
        self.assertEqual(set(route_rows), {r["sequence"] for r in refusals})
        for r in refusals:
            route = route_rows[r["sequence"]]
            self.assertEqual((r["method"], r["category"], r["reference_matches"]), ("POST", "configuration", False))
            self.assertEqual((r["path"], r["reason"]), (route["path"], FILE_REASON + "parent_reference_mismatch"))
            self.assertTrue(r["path"].endswith("/:part/:part"))
            self.assertEqual((route["outcome"], route["request_number"], route["http_status"]), ("not_sent", None, None))
        for value in ("fixture-row-0", "fixture-file-0", "fixture-private-query", "fixture-private-body", "stamp",
                      "item0123456789", "%66ixtureName"):
            self.assertNotIn(value, json.dumps(result))

        async def unavailable_guard(popup, url):
            await popup.reject_target(popup.target, popup.session)

        await page.evaluate("() => sessionStorage.setItem('fixture_attachment_mode', 'popupDetail')")
        wire.clear()
        with patch.object(AttachmentPopup, "guard", unavailable_guard):
            result = await inspect("popup-guard-unavailable", attachment_rows=[0], attachment_click=0)
        evidence = result["items"][0]["attachment_file"]
        self.assertEqual((evidence["popup"]["outcome"], evidence["reason"]),
                         ("opened_unattached", FILE_REASON + "opened_unattached"))
        self.assertTrue(evidence["popup"]["start"]["target_created"])
        self.assertFalse(evidence["popup"]["start"]["guard_ready"])
        self.assertTrue(evidence["popup"]["closed"])
        self.assertIsNone(result["block"])
        self.assertFalse(any(path.startswith(POPUP_PATH) for path in wire))
        self.assertEqual(page.context.pages, [page])

        await page.evaluate("() => sessionStorage.setItem('fixture_attachment_mode', 'direct')")
        mutate_row = """() => {
          document.querySelector('#report').__vue__.$children.find(child =>
            child.$options.name === 'ElTable').store.states.data[0].guid = 'different-row';
        }"""
        mutate_control = """() => {
          const control = document.querySelector('.attachment-control');
          const replacement = document.createElement('button');
          replacement.className = control.className;
          replacement.innerText = control.innerText;
          control.replaceWith(replacement);
        }"""
        cases = (("changed-parent", {"change_before_file": mutate_row}, FILE_REASON + "wire_row_unconfirmed"),
                 ("changed-control", {"change_before_file": mutate_control}, FILE_REASON + "control_changed"),
                 ("changed-after-coordinates", {"change_after_file": mutate_row}, FILE_REASON + "control_hit_unconfirmed"),
                 ("wire-cap", {"max_requests": 6}, LIMIT))
        for name, flags, reason in cases:
            wire.clear()
            result = await inspect(name, attachment_rows=[0], attachment_click=0, **flags)
            self.assertEqual(result["items"][0]["attachment_file"]["reason"], reason, result)
            self.assertFalse(any(path.startswith("/fixture-files/") for path in wire))
            self.assertEqual(await page.evaluate("attachmentClicks"), 0)

        wire.clear()
        file_prepaid.clear()
        await page.evaluate("() => sessionStorage.setItem('fixture_attachment_mode', 'popupParentProtected')")
        result = await inspect("popup-parent-protected", attachment_rows=[0], attachment_click=0)
        evidence = result["items"][0]["attachment_file"]
        business, = evidence["requests"]
        self.assertEqual((business["http_status"], result["reason"], result["block"]["reason"]),
                         (429, "observation_http_429", "observation_http_429"))
        self.assertEqual(file_prepaid, [[(business["request_number"],)]])
        self.assertEqual(wire.count("/fixture-files/preopen"), 1)
        self.assertFalse(any(path.startswith(POPUP_PATH) for path in wire))
        self.assertIsNone(evidence["original"])
        self.assertEqual(formal_counts(), before)

    async def test_hl236_preopen_writes_are_exact_prepaid_and_separate_from_the_file(self):
        async with self.hl236_fixture(request_timeout=3) as fixture:
            page, engine = fixture.page, fixture.engine
            await page.goto(fixture.origin + "/fixture", timeout=5000)

            def formal_counts():
                return [engine.ledger.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                        for table in ("tasks", "attempts", "attempt_identities", "production_requests")]

            async def run(mode, *, approval=WRITE_APPROVAL, max_requests=120, change_after_file=None):
                fixture.wire.clear()
                fixture.write_prepaid.clear()
                fixture.parent_auth_prepaid.clear()
                await page.evaluate("""mode => {
                  sessionStorage.setItem('fixture_attachment_mode', 'popupDetail');
                  sessionStorage.setItem('fixture_preopen_writes', mode);
                }""", mode)
                suffix = "approved" if approval == WRITE_APPROVAL else "unapproved"
                result = await fixture.inspect(f"write-{mode}-{suffix}-{max_requests}", attachment_rows=[0], attachment_click=0,
                                               max_requests=max_requests, approval=approval, change_after_file=change_after_file)
                self.assertEqual(page.context.pages, [page])
                self.assertEqual(result["targets_sent"], 1)
                self.assertEqual(formal_counts(), before)
                self.assertEqual(result["requests_reserved"], sum(row["request_number"] is not None for row in result["requests"]))
                return result, result["items"][0]["attachment_file"]

            before = formal_counts()
            result, evidence = await run("success")
            self.assertIsNone(result["block"], result)
            self.assertTrue(evidence["action"]["trusted_click"])
            chain = evidence["preopen_writes"]
            self.assertEqual((chain["outcome"], chain["writes_finished"], chain["delivery"]), ("original_saved", 2, "xhr_response"), result)
            self.assertEqual([row["exact_path"] for row in chain["requests"]], list(WRITE_PATHS))
            for index, item in enumerate(chain["requests"]):
                path, body, prepaid = fixture.write_prepaid[index]
                self.assertEqual(body, b'{"guid":"fixture-row-0","mode":"success"}')
                self.assertEqual((path, prepaid), (WRITE_PATHS[index], [(item["sequence"], item["request_number"])]))
                self.assertEqual((item["http_status"], item["business_status"], item["approval_ref"]), (200, "0", "/approval"))
                self.assertEqual(item["response_shape"]["fields"]["data"],
                                 {"type": "object", "fields": {"success": {"type": "boolean"}}, "other_fields": 1})
            self.assertEqual(len(fixture.write_prepaid), 2)
            self.assertEqual([path for path in fixture.wire if "ipMemberBrowseHistory" in path or "ipSearchApply" in path], list(WRITE_PATHS))
            refused = [row for row in result["requests"] if row["reason"] and row["stage"] == FILE_STAGE]
            self.assertTrue(all(row["request_number"] is None for row in refused))
            for reason in ("preopen_write_route_refused", "preopen_write_scope_refused", "preopen_write_limit",
                           "preopen_write_outside_click", "popup_scope_refused"):
                self.assertIn(FILE_REASON + reason, [row["reason"] for row in refused])
            business, = evidence["requests"]
            original = evidence["original"]
            self.assertEqual(original["sequence"], chain["file_sequence"])
            self.assertEqual((business["sequence"], business["role"]), (chain["file_sequence"], "business"))
            self.assertLess(chain["requests"][-1]["request_number"], business["request_number"])
            self.assertEqual((original["sha256"], original["bytes"], original["container_head"], evidence["mechanism"]),
                             (sha256(fixture.file_body).hexdigest(), len(fixture.file_body), "%PDF", "window_open_response"))
            path = engine.instance / original["path"]
            self.assertEqual(path.read_bytes(), fixture.file_body)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(fixture.wire.count("/fixture-popup/file"), 1)
            self.assertNotIn("/fixture-popup/second", fixture.wire)
            for secret in ("fixture-private-response", "fixture-private-key", "fixture-private-query", "fixture-row-0", "fixture-file-0"):
                self.assertNotIn(secret, json.dumps(result))
            receipt = json.loads(engine.ledger.db.execute("SELECT receipt_json FROM production_candidate_runs WHERE run=?",
                                                          ("write-success-approved-120",)).fetchone()[0])
            self.assertEqual(receipt["approval"], "可以，放行这两个请求")
            self.assertEqual(receipt["targets"][0]["attachment_file"]["preopen_writes"], {
                "approval_ref": "/approval", "routes": [{"method": "POST", "path": path, "limit": 1} for path in WRITE_PATHS]})

            result, evidence = await run("authSuccess")
            auth, = evidence["parent_auth"]
            self.assertEqual((auth["role"], auth["auth_path"], auth["path"], auth["http_status"], auth["outcome"]),
                             ("parent_auth", fixture.parent_auth, fixture.parent_auth, 200, "finished"))
            self.assertEqual(evidence["popup"]["parent_auth"], [auth])
            self.assertEqual(fixture.parent_auth_prepaid, [[(auth["sequence"], auth["request_number"])]])
            self.assertGreaterEqual(fixture.wire.count(fixture.parent_auth), 2)
            self.assertEqual(evidence["preopen_writes"]["outcome"], "original_saved")
            refused = [row for row in result["requests"] if row["path"] == fixture.parent_auth
                       and row["reason"] == FILE_REASON + "parent_auth_limit"]
            self.assertEqual(len(refused), 1)
            self.assertIsNone(refused[0]["request_number"])

            result, evidence = await run("authUnknown")
            auth, = evidence["parent_auth"]
            self.assertEqual((auth["path"], auth["http_status"]), (fixture.parent_auth, 200))
            self.assertGreaterEqual(fixture.wire.count(fixture.parent_auth), 2)
            self.assertFalse(any(path == "/px-common-authcenter/auth/unregistered" for path in fixture.wire))
            self.assertTrue(any(row["path"] == "/px-common-authcenter/auth/unregistered"
                                and row["reason"] == FILE_REASON + "parent_auth_route_unregistered"
                                and row["request_number"] is None for row in result["requests"]))
            self.assertEqual(evidence["preopen_writes"]["outcome"], "original_saved")

            result, evidence = await run("authProtected")
            auth, = evidence["parent_auth"]
            self.assertEqual((auth["path"], auth["http_status"], result["block"]["reason"]),
                             (fixture.parent_auth, 401, "observation_http_401"))
            self.assertFalse(any(path.startswith(POPUP_PATH) for path in fixture.wire))
            engine.state.clear_block("observation_http_401")

            result, evidence = await run("noOpen", approval="仅批准附件核查")
            self.assertNotIn("preopen_writes", evidence)
            self.assertIn(FILE_REASON + "preopen_write_approval_missing", [row["reason"] for row in result["requests"]])
            self.assertEqual(fixture.write_prepaid, [])

            for mode, outcome in (("noOpen", "open_not_called"), ("noFile", "opened_no_file")):
                with self.subTest(mode=mode):
                    result, evidence = await run(mode)
                    self.assertEqual((evidence["preopen_writes"]["outcome"], evidence["preopen_writes"]["writes_finished"],
                                      evidence["original"], result["block"]), (outcome, 2, None, None), result)
                    self.assertEqual(evidence["action"]["open_called"], mode == "noFile")
                    self.assertEqual([path for path, _, _ in fixture.write_prepaid], list(WRITE_PATHS))

            result, evidence = await run("redirect")
            first, = evidence["preopen_writes"]["requests"]
            self.assertEqual((first["http_status"], first["outcome"], first["reason"]),
                             (307, "stopped", FILE_REASON + "preopen_write_redirect_refused"))
            self.assertEqual([path for path, _, _ in fixture.write_prepaid], [WRITE_PATHS[0]])
            self.assertIs(evidence["action"]["open_called"], False)
            self.assertIsNone(evidence["original"])

            # Delay handling an already paused pre-click request until the page
            # really reports a trusted click. It must still be refused.
            early_path = WRITE_PATHS[1]
            original_write_request = AttachmentFileInspection.write_request

            async def delay_preclick(inspection, event, parsed, category, receipt):
                if "preclick" in event["request"].get("postData", ""):
                    async with asyncio.timeout(2):
                        while not ((await inspection.evaluate("attachment_action_status", 1)) or {}).get("trusted_click"):
                            await asyncio.sleep(.01)
                return await original_write_request(inspection, event, parsed, category, receipt)

            with patch.object(AttachmentFileInspection, "write_request", delay_preclick):
                early = f"async () => {{ fetch({json.dumps(early_path)}, {{method:'POST', body:'preclick'}}).catch(() => {{}}); " \
                        "await new Promise(resolve => setTimeout(resolve, 50)); }"
                result, evidence = await run("firstOnly", change_after_file=early)
            self.assertTrue(any(row["path"] == early_path and row["reason"] == FILE_REASON + "preopen_write_outside_click"
                                and row["request_number"] is None for row in result["requests"]), result)
            self.assertEqual([path for path, _, _ in fixture.write_prepaid], [WRITE_PATHS[0]])
            self.assertEqual(evidence["preopen_writes"]["writes_finished"], 1)

            result, evidence = await run("noOpen", max_requests=7)
            self.assertEqual((result["requests_reserved"], result["reason"], evidence["preopen_writes"]["writes_finished"]), (7, LIMIT, 1))
            self.assertEqual([path for path, _, _ in fixture.write_prepaid], [WRITE_PATHS[0]])

            for mode, status, code, reason in (("protected", 429, "429", "observation_http_429"),
                                                ("challenge", 200, None, "observation_captcha"),
                                                ("frequent", 200, "0", "observation_rate_limited")):
                with self.subTest(mode=mode):
                    result, evidence = await run(mode)
                    self.assertEqual(len(evidence["preopen_writes"]["requests"]), 1, result)
                    first, = evidence["preopen_writes"]["requests"]
                    self.assertEqual((first["http_status"], first["business_status"], first["reason"], result["block"]["reason"]),
                                     (status, code, reason, reason))
                    self.assertEqual([path for path, _, _ in fixture.write_prepaid], [WRITE_PATHS[0]])
                    self.assertFalse(evidence["action"]["open_called"])
                    self.assertIsNone(evidence["original"])
                    self.assertNotIn("fixture-private-response", json.dumps(result))
                    engine.state.clear_block(reason)  # Only the isolated case fixture; sequence the next response.

    async def check_page_reads(self, page, origin):
        await page.evaluate("""() => {
          const el = document.getElementById('report');
          el.__vue__ = {$el: el, $options: {name: 'Fixture'}, $data: {menuId: 'private-fixture-value'}};
        }""")
        wrapper = inspection_expression("""() => async () => ({generation: 'b'.repeat(32), menu_matches: true, fields: [
          {path: '$data.menuId', type: 'string', sha256: 'a'.repeat(64)}]})""")
        args = {"phase": "before", "run": "test", "component": "Fixture", "origin": origin,
                "documentPath": "/fixture", "route": "", "menuSha256": "a" * 64, "previous": []}
        mount, = await page.evaluate(wrapper, args)
        args.update(phase="first", previous=[mount])
        read = await page.evaluate(wrapper, args)
        self.assertEqual((read["mount_generation"], read["menu_matches"]), (mount, True))
        args["previous"] = []
        self.assertEqual((await page.evaluate(wrapper, args))["mount_generation"], mount)
        invalid_menu_match = inspection_expression("""() => async () => ({generation: 'b'.repeat(32), menu_matches: 'yes', fields: [
          {path: '$data.menuId', type: 'string', sha256: 'a'.repeat(64)}]})""")
        self.assertEqual(await page.evaluate(invalid_menu_match, {**args, "run": "invalid-menu-match"}), "read_invalid")
        bad = inspection_expression("""() => async () => ({generation: 'b'.repeat(32), fields: [
          {path: '$data.menuId', type: 'string', sha256: 'a'.repeat(64), value: 'private-fixture-value'}]})""")
        self.assertEqual(await page.evaluate(bad, {**args, "run": "another"}), "read_invalid")

    async def check_wire(self, page, origin, instance, wire):
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            ledger.db.executescript(ACCOUNTING + SCHEMA)
            ledger._write("INSERT INTO production_candidate_runs(run,receipt_json,receipt_sha256) VALUES(?,?,?)",
                          ("test", "{}", "fixture"))
            province = SimpleNamespace(id="heilongjiang", origin=origin, browser={})
            engine = SimpleNamespace(province=province, policy=Policy(response_interval_seconds=.2, request_timeout_seconds=5),
                instance=instance, state=StateStore(instance / "state"), ledger=ledger, clock=ledger.clock)
            gate = InspectionGate(page, engine, ProductionLog(ledger, "test"), asyncio.Event(), max_requests=2,
                                  dataset_paths=frozenset({"/target"}), background_paths=[], telemetry_paths=[])
            async with gate.armed():
                outcomes = await page.evaluate('''async () => {
                  const read = path => fetch(path).then(response => response.status, () => 0);
                  return [await read('/target'), await read('/from'), await read('/over')];
                }''')
                await gate.wait_idle()
            self.assertEqual(wire, ["/fixture", "/from", "/to"])
            self.assertEqual(outcomes, [0, 200, 0])
            self.assertEqual(gate.reason, LIMIT)
            self.assertEqual([(row["path"], row["request_number"], row["redirected"]) for row in gate.requests()],
                             [("/target", None, 0), ("/from", 1, 0), ("/to", 2, 1), ("/over", None, 0)])
