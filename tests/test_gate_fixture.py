"""Owned-frame request gate and Blob capture in a throwaway headless browser (local page only)."""
import functools
import http.server
import json
import os
import threading
import unittest
from pathlib import Path

from pmos.browser.transport import PageTransport, Templates
from pmos.faults import Fault
from pmos.spec import load_all

FIXTURES = Path(__file__).parent / "fixtures"
EXPORT = bytes([0xD0, 0xCF, 0x11, 0xE0, 0xFF, 0x00, 0x80, 0x0A])  # binary that a charset decode would corrupt
FILE_PATH = "/px-settlement-infpubmeex/fileService/download"
PDF = b"%PDF-1.4\n" + bytes([0xFF, 0xFE, 0x00, 0x80])
OWN_RESPONSE_HTML = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>own response fixture</title></head>
<body><div id="app"></div>
<script>
document.getElementById('app').__vue__ = {
  $options: {name: 'echoReport'},
  $children: [],
  payload: {},
  async query() {
    const r = await fetch('/q', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(this.payload),
    });
    this.result = await r.json();
  }
};
</script></body></html>
"""


class Site(http.server.SimpleHTTPRequestHandler):
    received: list = []
    q_requests: list = []
    slow_gates: dict = {}
    release_on_fast: dict = {}

    def log_message(self, *args):
        pass

    def do_POST(self):
        Site.received.append(self.path)
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/q":
            req_json = json.loads(raw.decode("utf-8"))
            Site.q_requests.append(req_json)
            seq = req_json.get("seq")
            if req_json.get("slow"):
                gate = Site.slow_gates.get(seq)
                if gate is not None:
                    gate.wait(timeout=10.0)
            else:
                release_seq = Site.release_on_fast.get(seq)
                if release_seq is not None and release_seq in Site.slow_gates:
                    Site.slow_gates[release_seq].set()
                    threading.Event().wait(0.08)
            body = json.dumps({"echo": req_json}).encode("utf-8")
            self.reply(body, "application/json")
            return
        if self.path == "/px-x/export":
            body, kind = EXPORT, "application/vnd.ms-excel;charset=UTF-8"
        elif self.path == "/px-x/deniedExport":
            body, kind = json.dumps({"status": 40302, "message": "无权限"}).encode(), "application/json;charset=UTF-8"
        else:
            body, kind = json.dumps({"status": 0, "data": {"list": [1]}}).encode(), "application/json"
        self.reply(body, kind)

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/own_response.html":
            self.reply(OWN_RESPONSE_HTML, "text/html;charset=utf-8")
            return
        if not self.path.startswith(FILE_PATH):
            return super().do_GET()
        Site.received.append(self.path)
        self.reply(PDF, "application/octet-stream;charset=UTF-8")

    def reply(self, body, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local UI browser test is opt-in")
class GateFixtureTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Site, directory=FIXTURES))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        self.playwright = await async_playwright().start()
        self.browser = None
        for options in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
            try:
                self.browser = await self.playwright.chromium.launch(headless=True, **options)
                break
            except Exception:
                continue
        if self.browser is None:
            await self.playwright.stop()
            self.skipTest("no Chromium-family browser available")
        self.page = await (await self.browser.new_context()).new_page()
        await self.page.goto(self.origin + "/component_page.html")
        templates = Templates(self.origin)
        import asyncio
        templates.observe(self.page.context, asyncio.ensure_future)
        self.transport = PageTransport(self.page, self.origin, templates, 5, gate=True)
        Site.received.clear()
        Site.q_requests.clear()
        Site.slow_gates.clear()
        Site.release_on_fast.clear()

    async def asyncTearDown(self):
        for ev in Site.slow_gates.values():
            ev.set()
        await self.browser.close()
        await self.playwright.stop()

    async def test_gate_lets_one_business_request_and_auth_through_and_blocks_the_rest(self):
        request = {"transport": "component", "frame": "/component_page.html", "component": "/pxf-x/report",
                   "path": "/px-x/query", "method": "POST", "set": {"date": "2026-10-20"}, "call": "queryPage"}
        await self.transport.preflight(request)
        response = await self.transport.send({**request, "_preflighted": True})
        self.assertEqual(json.loads(response.body)["status"], 0)
        self.assertEqual({k: response.operation[k] for k in ("business", "auth", "blocked")},
                         {"business": 1, "auth": 1, "blocked": 1})
        self.assertEqual(response.operation["blocked_paths"], ["POST /px-x/extra"])
        self.assertNotIn("/px-x/extra", Site.received, "the blocked request never reached the server")
        self.assertEqual(sorted(Site.received), ["/px-common-authcenter/sso/token", "/px-x/query"])

    async def test_a_failed_page_call_is_unsent_only_if_no_business_request_got_out(self):
        base = {"transport": "component", "frame": "/component_page.html", "component": "/pxf-x/report",
                "path": "/px-x/query", "method": "POST", "_preflighted": True}
        with self.assertRaises(Fault) as caught:
            await self.transport.send({**base, "call": "failBeforeQuery"})
        self.assertEqual((caught.exception.code, caught.exception.unsent), ("page_method_failed", True))
        with self.assertRaises(Fault) as caught:
            await self.transport.send({**base, "call": "failAfterQuery"})
        await self.page.wait_for_timeout(300)
        self.assertEqual(caught.exception.unsent, "/px-x/query" not in Site.received,
                         "unsent exactly when the query never reached the server")

    async def test_repeated_operations_leave_no_protocol_callbacks_or_handles_behind(self):
        connection = self.page._impl_obj._connection
        request = {"transport": "component", "frame": "/component_page.html", "component": "/pxf-x/report",
                   "path": "/px-x/query", "method": "POST", "set": {"date": "2026-10-20"}, "call": "queryPage"}
        for _ in range(8):
            await self.transport.preflight(request)
            await self.transport.send({**request, "_preflighted": True})
        await self.page.wait_for_timeout(300)
        self.assertEqual(len(connection._callbacks), 0, "Playwright's Waiter left __waitInfo__ callbacks")
        handles = [o for o in connection._objects.values() if type(o).__name__ == "JSHandle"]
        self.assertEqual(handles, [], "wait_for_function handles are disposed")

    async def test_reset_removes_only_pmos_frames_and_the_next_call_reopens_a_fresh_one(self):
        from pmos.browser import ui
        await self.page.evaluate("() => { const f = document.createElement('iframe'); f.id = 'site-own'; document.body.append(f); }")
        request = {"frame": "/publication_page.html", "open_url": "/publication_page.html#/x"}
        first = await ui.ensure_frame(self.page, request, 5)
        self.assertEqual(await self.transport.reset_frames(), 1)
        self.assertTrue(first.is_detached())
        self.assertEqual(await self.page.locator("iframe#site-own").count(), 1, "the site's own frames stay")
        again = await ui.ensure_frame(self.page, request, 5)
        self.assertIsNot(again, first)

    async def test_a_page_that_sends_nothing_times_out_as_unsent_not_unknown(self):
        self.transport.timeout = 2
        request = {"transport": "component", "frame": "/component_page.html", "component": "/pxf-x/report",
                   "path": "/px-x/query", "method": "POST", "call": "refuseBlank", "_preflighted": True}
        with self.assertRaises(Fault) as caught:
            await self.transport.send(request)
        self.assertEqual((caught.exception.code, caught.exception.category, caught.exception.unsent),
                         ("page_sent_nothing", "local", True))
        self.assertEqual(Site.received, [])

    async def test_export_bytes_come_from_the_page_blob_exactly(self):
        request = {"transport": "component", "frame": "/component_page.html", "component": "*",
                   "match": {"exportUrl": "/px-x/export"}, "path": "/px-x/export", "method": "POST",
                   "set": {"queryConfig.data": {"beginDate": "2026-10-30"}}, "call": "exportData", "capture": "blob"}
        response = await self.transport.send(request)
        self.assertEqual(response.body, EXPORT)
        self.assertEqual(response.name, "export.xls")
        self.assertEqual(await self.page.locator("a[download]").count(), 0)

    async def test_a_json_reply_to_an_export_is_returned_at_once_not_awaited_as_a_file(self):
        request = {"transport": "component", "frame": "/component_page.html", "component": "*",
                   "match": {"exportUrl": "/px-x/export"}, "path": "/px-x/deniedExport", "method": "POST",
                   "set": {"exportUrl": "/px-x/deniedExport", "queryConfig.data": {"tdate": "2026-10-14"}},
                   "call": "exportData", "capture": "blob"}
        response = await self.transport.send(request)
        self.assertEqual(json.loads(response.body)["status"], 40302)
        self.assertEqual(Site.received, ["/px-x/deniedExport"])
        self.assertEqual(response.operation["business"], 1)

    async def test_portal_reentry_opens_the_route_from_the_menu_tree_and_closes_pmos_frames(self):
        from pmos.browser.ui import route_of
        await self.page.goto(self.origin + "/portal_page.html")
        await self.page.wait_for_function("() => document.getElementById('pmos-x').contentDocument.readyState === 'complete'")
        from unittest.mock import patch
        settle = patch("pmos.browser.transport.PORTAL_REENTRY_SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)
        result = await self.transport.portal_reentry("/pxf-phbsx-infomation/#/pxf-x/report")
        self.assertEqual(result, {"menu": ["信息披露", "现货日前信息", "日前备用总量"], "reloaded": True, "frames_closed": 1})
        shown = [f for f in self.page.frames if f.parent_frame is not None and route_of(f.url) == "/pxf-x/report"]
        self.assertEqual(await shown[0].evaluate("() => performance.getEntriesByType('navigation')[0].type"), "reload",
                         "the app document loaded anew, as after a person's entry")
        self.assertEqual([await (await f.frame_element()).get_attribute("id") for f in shown], ["pxf-x"],
                         "only the portal's own frame shows it; PMOS's old frame is gone")
        await self.transport.portal_reentry("/pxf-x/report")
        self.assertEqual(await self.page.evaluate("window.clicks"), 2, "the current leaf is clicked again")
        with self.assertRaises(Fault) as caught:
            await self.transport.portal_reentry("/pxf-x/nowhere")
        self.assertEqual(caught.exception.code, "portal_menu_route_missing")
        self.assertEqual(Site.received, [])

    async def test_a_liaoning_report_opens_from_the_column_pages_own_menu(self):
        from pmos.browser import ui
        await self.page.goto(self.origin + "/column_page.html")
        request = {"frame": "/pdbln/report/PdblnReport043",
                   "site_menu": {"source": "lnsnxh_rqpjsbdj", "route": "/pxf-dif-settlement-outnetpub/pdbln/report/PdblnReport043"}}
        frame = await ui.ensure_frame(self.page, request, 5)
        self.assertTrue(frame.url.endswith("/pdbln/report/PdblnReport043"))
        self.assertEqual(await self.page.evaluate("window.opened"), [["g-043", "g-043"]])
        self.assertIs(await ui.ensure_frame(self.page, request, 5), frame, "an open report frame is reused")
        with self.assertRaises(Fault) as caught:
            await ui.ensure_frame(self.page, {"frame": "/pdbln/report/PdblnReport999",
                                              "site_menu": {"source": "nope", "route": "/x/pdbln/report/PdblnReport999"}}, 5)
        self.assertEqual(caught.exception.code, "site_menu_entry_missing")
        self.assertEqual(Site.received, [])

    async def test_the_work_page_opens_once_from_the_portal_and_is_found_by_its_name_after(self):
        from pmos.browser.attach import work_page
        await self.page.goto(self.origin + "/portal_page.html")
        config = {"name": "pmos-work", "open_from": "/portal_page.html", "url": "/column_page.html"}
        first = await work_page(self.browser, self.origin, config, timeout=10)
        self.assertTrue(first.url.endswith("/column_page.html"))
        self.assertEqual(await first.evaluate("() => window.name"), "pmos-work")
        again = await work_page(self.browser, self.origin, config, timeout=10)
        self.assertIs(again, first)
        self.assertEqual(len(self.page.context.pages), 2)

    async def test_an_announcement_file_downloads_through_its_detail_dialog_with_the_shanxi_spec(self):
        await self.page.goto(self.origin + "/publication_page.html")
        bare = {"transport": "native", "frame": "/publication_page.html", "module": "63a1", "export": "a",
                "args": ["f-1", None], "path": FILE_PATH, "method": "GET", "capture": "blob"}
        with self.assertRaises(Fault) as caught:
            await self.transport.preflight(bare)
        self.assertEqual((caught.exception.code, caught.exception.category), ("native_module_missing", "local"),
                         "the bare helper is not loaded yet: deferred in preflight, nothing consumed")
        spec = load_all(Path(__file__).parents[1] / "provinces/shanxi/datasets")["pub_DDJG_DLBWYXGLKHHFHMX"]
        attachment = {"id": "f-1", "name": "2026-04考核补偿报表.pdf"}
        request = spec.build_download({"record": {}, "attachment": attachment, "title": attachment["name"],
                                       "record_id": "legacy:x", "published": None, "period": "undated"})
        request = {k: v for k, v in request.items() if k != "open_url"} | {"frame": "/publication_page.html"}
        await self.transport.preflight(request)
        self.assertEqual(Site.received, [], "mounting the view and opening the dialog sends nothing")
        response = await self.transport.send({**request, "_preflighted": True})
        self.assertEqual(response.body, PDF)
        self.assertEqual(response.name, "f-1.pdf")
        self.assertEqual(Site.received, [FILE_PATH + "?fileId=f-1"])
        self.assertEqual(response.operation["business"], 1)

    async def test_slow_stale_response_never_mixes_and_request_object_identity_holds(self):
        from pmos.browser.transport import RequestGate

        await self.page.goto(self.origin + "/own_response.html")

        def build_req(payload: dict, *, timeout: float) -> dict:
            return {
                "transport": "component",
                "frame": "/own_response.html",
                "component": "echoReport",
                "path": "/q",
                "method": "POST",
                "set": {"payload": payload},
                "call": "query",
                "timeout": timeout,
                "_preflighted": True,
            }

        # Slow request 1 stays in flight past short timeout (0.4 s) -> Fault(network_error, unsent=False).
        Site.slow_gates[1] = threading.Event()
        Site.release_on_fast[2] = 1
        with self.assertRaises(Fault) as timed_out:
            await self.transport.send(build_req({"slow": True, "seq": 1}, timeout=0.4))
        self.assertEqual((timed_out.exception.code, timed_out.exception.category, timed_out.exception.unsent),
                         ("network_error", "network", False))

        # Fast request 2 runs while slow response 1 arrives BEFORE fast response 2,
        # and also verifies Playwright Request object identity across event/route/response.
        event_q_reqs = []
        resp_q_reqs = []
        routed_q_reqs = []
        self.page.on("request", lambda r: r.url.endswith("/q") and event_q_reqs.append(r))
        self.page.on("response", lambda r: r.url.endswith("/q") and resp_q_reqs.append(r.request))
        orig_gate = self.transport._gate

        def spy_gate(frame, expected):
            gate = orig_gate(frame, expected)
            if isinstance(gate, RequestGate):
                orig_summary = gate.summary

                def capture_summary():
                    if gate.business_request is not None:
                        routed_q_reqs.append(gate.business_request)
                    return orig_summary()

                gate.summary = capture_summary
            return gate

        self.transport._gate = spy_gate
        try:
            resp2 = await self.transport.send(build_req({"slow": False, "seq": 2}, timeout=5.0))
        finally:
            self.transport._gate = orig_gate

        self.assertEqual(json.loads(resp2.body), {"echo": {"slow": False, "seq": 2}})
        self.assertEqual(resp2.operation["business"], 1)
        self.assertEqual(resp2.operation["stale_ignored"], 1)
        self.assertEqual(len(event_q_reqs), 1)
        self.assertEqual(len(routed_q_reqs), 1)
        self.assertEqual(len(resp_q_reqs), 2)  # slow seq=1 late response + fast seq=2 response
        self.assertIs(event_q_reqs[0], routed_q_reqs[0])
        self.assertIs(routed_q_reqs[0], resp_q_reqs[1])

        # Slow request 3 times out; fast request 4 finishes BEFORE slow 3 arrives;
        # after slow 3 arrives, fast request 5 still gets seq=5 with stale_ignored=0.
        Site.slow_gates[3] = threading.Event()
        with self.assertRaises(Fault) as timed_out3:
            await self.transport.send(build_req({"slow": True, "seq": 3}, timeout=0.4))
        self.assertEqual((timed_out3.exception.code, timed_out3.exception.unsent), ("network_error", False))

        resp4 = await self.transport.send(build_req({"slow": False, "seq": 4}, timeout=5.0))
        self.assertEqual(json.loads(resp4.body), {"echo": {"slow": False, "seq": 4}})
        self.assertEqual(resp4.operation["stale_ignored"], 0)

        Site.slow_gates[3].set()
        await self.page.wait_for_timeout(150)

        resp5 = await self.transport.send(build_req({"slow": False, "seq": 5}, timeout=5.0))
        self.assertEqual(json.loads(resp5.body), {"echo": {"slow": False, "seq": 5}})
        self.assertEqual(resp5.operation["stale_ignored"], 0)

        await self.page.wait_for_timeout(200)
        connection = self.page._impl_obj._connection
        self.assertEqual(len(connection._callbacks), 0)
        handles = [o for o in connection._objects.values() if type(o).__name__ == "JSHandle"]
        self.assertEqual(handles, [])


if __name__ == "__main__":
    unittest.main()
