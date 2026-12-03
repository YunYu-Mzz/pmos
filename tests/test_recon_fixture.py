"""Real DOM/PNG with all responses fulfilled from local files; no server/network."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from pmos import recon
from pmos.browser.transport import ObserveGate


class LocalFileGate(ObserveGate):
    """Only replace the network destination: admission/abort/response handling stay real.

    Chromium's file:// requests bypass Playwright routes, so use a reserved
    origin and fulfill admitted requests from disk. Offline context is mandatory.
    """

    def __init__(self, *args, fulfill_local, **kwargs):
        super().__init__(*args, **kwargs)
        self.fulfill_local = fulfill_local

    async def handle(self, route):
        async def continue_from_disk():
            await self.fulfill_local(route)
        local_route = SimpleNamespace(request=route.request, continue_=continue_from_disk, abort=route.abort)
        await super().handle(local_route)


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local reconnaissance browser fixture is opt-in")
class ReconFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("playwright not installed in the requested Python environment")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.driver = await async_playwright().start()
        self.addAsyncCleanup(self.driver.stop)
        channels = [os.environ["PMOS_LOCAL_UI_CHANNEL"]] if os.environ.get("PMOS_LOCAL_UI_CHANNEL") else [None, "msedge"]
        for channel in channels:
            try:
                self.browser = await self.driver.chromium.launch(headless=True, channel=channel)
                self.channel = channel or "bundled Chromium"
                break
            except Exception:
                if channel == channels[-1]:
                    self.fail("requested local fixture browser unavailable (Chromium, then msedge; or PMOS_LOCAL_UI_CHANNEL)")
        self.addAsyncCleanup(self.browser.close)
        self.addAsyncCleanup(self.cancel_finished_waiters)
        print(f"local fixture browser: {self.channel}; responses from local files; context offline=True")
        self.origin = "https://recon-fixture.invalid"
        self.context = await self.browser.new_context(viewport={"width": 1024, "height": 768}, offline=True,
                                                      service_workers="block")
        self.unexpected_requests = []
        self.fulfilled = []
        (self.root / "recon_menu.html").write_text((Path(__file__).parent / "fixtures/recon_menu.html").read_text())
        self.files = {"/recon_menu.html": self.root / "recon_menu.html"}
        for name in ("data", "mount", "lazy"):
            (self.root / f"{name}.json").write_text('{"status":0,"data":[{"value":1}]}')
            self.files[f"/{name}.json"] = self.root / f"{name}.json"
        self.background = []
        for background, code in (("/px-common-authority/framework/login/refreshExpireTime", 4000),
                                 ("/px-common-authority/framework/login/forAWhile", 40302),
                                 ("/additional/clock", 4000)):
            path = self.root / f"background-{code}.json"
            path.write_text(json.dumps({"status": code}))
            self.files[background] = path
            self.background.append(background)
        await self.context.route("**/*", self.fulfill_local)
        self.page = await self.context.new_page()
        await self.page.goto(self.origin + "/recon_menu.html")
        (self.root / "province.json").write_text(json.dumps({"policy": {"response_interval_seconds": 0.2},
                                                            "observe": {"background_paths": ["/additional/clock"]}}))
        self.province = SimpleNamespace(id="heilongjiang", origin=self.origin, directory=self.root, browser={},
                                        policy=SimpleNamespace(request_timeout_seconds=3), instance=lambda: self.root / "instance")

    async def asyncTearDown(self):
        await self.page.evaluate("clearInterval(window.fixtureBackgroundTimer)")
        self.assertEqual(self.unexpected_requests, [], "fixtures may only read declared local files")

    async def cancel_finished_waiters(self):
        # Playwright 1.64.1 leaves this helper pending after finished() returns.
        # Cancel only these fixture-browser close waiters before closing it;
        # otherwise the SDK emits unhandled "Target closed" errors at teardown.
        pending = [task for task in asyncio.all_tasks()
                   if getattr(task.get_coro(), "__qualname__", "") == "Response.finished.<locals>.on_finished"
                   and task.get_coro().cr_code.co_filename.endswith("/playwright/_impl/_network.py")]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def fulfill_local(self, route):
        parsed = urlsplit(route.request.url)
        path = self.files.get(parsed.path)
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin or path is None or parsed.query:
            self.unexpected_requests.append(parsed.path)
            return await route.abort("blockedbyclient")
        self.fulfilled.append(parsed.path)
        await route.fulfill(status=200, content_type="text/html; charset=utf-8" if path.suffix == ".html" else "application/json",
                            body=path.read_bytes())

    def gate_factory(self, *args, **kwargs):
        return LocalFileGate(*args, **kwargs, fulfill_local=self.fulfill_local)

    async def tree(self):
        return await recon.menu_tree(self.page, self.province, gate_factory=self.gate_factory)

    async def observe(self, menus, budget):
        return await recon.menu_observe(self.page, self.province, menus, budget, gate_factory=self.gate_factory)

    def records(self):
        return [json.loads(line) for line in (self.province.instance() / "evidence/observe.jsonl").read_text().splitlines()]

    async def test_loaded_tree_and_two_menu_screenshots_without_dropdown_clicks(self):
        tree = await self.tree()
        self.assertTrue(tree["ok"])
        self.assertEqual(tree["requests"]["business_seen"], 0)
        cached = json.loads((self.province.instance() / "evidence/menu_tree.json").read_text())
        self.assertTrue({"m1", "m2"}.issubset({menu["id"] for menu in cached["menus"]}))
        result = await self.observe(["m1", "m2"], 2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["requests"]["business"], 2)
        self.assertEqual(result["requests"]["max_inflight"], 1)
        for menu in result["menus"]:
            self.assertEqual(menu["page_type"], "表格查询")
            self.assertIn("日", menu["period_clues"])
            self.assertTrue(menu["pagination"])
            self.assertTrue(menu["export_button"])
            self.assertTrue(any(item["option_state"] == "需交互加载" for item in menu["filters"]))
            self.assertIn({"label": "日期", "value": "2020-01-02"}, menu["displayed_dates"])
        self.assertEqual(await self.page.evaluate("window.dropdownClicks"), 0)
        self.assertEqual(len(list((self.province.instance() / "evidence/screenshots").rglob("*.png"))), 4)
        records = [json.loads(line) for line in (self.province.instance() / "evidence/screenshots.jsonl").read_text().splitlines()]
        import hashlib
        import struct
        for row in records:
            payload = (self.province.instance() / row["file"]).read_bytes()
            self.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"))
            width, height = struct.unpack(">II", payload[16:24])
            self.assertGreater(min(width, height), 0)
            if row["kind"] == "full":
                self.assertEqual(width, 1024)
                self.assertGreaterEqual(height, 768)
            else:
                self.assertLess(width, 1024)
                self.assertLess(height, 768)
            self.assertEqual(hashlib.sha256(payload).hexdigest(), row["sha256"])

    async def test_component_mount_attempt_is_aborted_and_tree_read_fails_without_persistent_block(self):
        await self.page.evaluate("window.fixtureMountOnRead = true")
        result = await self.tree()
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["business"], 0)
        self.assertGreaterEqual(result["requests"]["business_seen"], 1)
        self.assertEqual(result["requests"]["reason"], "observation_tree_business_attempt")
        self.assertFalse(result["requests"]["needs_review"])
        self.assertFalse((self.province.instance() / "state/block.json").exists())
        self.assertFalse((self.province.instance() / "evidence/menu_tree.json").exists())
        self.assertTrue(any(row["event"] == "business_aborted" and row["outcome"] == "not_sent" for row in self.records()))
        self.assertNotIn("/mount.json", self.fulfilled)

    async def test_background_polling_with_4000_and_40302_keeps_passive_tree_successful(self):
        await self.page.evaluate("paths => window.startFixtureBackground(paths)", self.background)
        result = await self.tree()
        self.assertTrue(result["ok"])
        self.assertEqual((result["requests"]["business"], result["requests"]["business_seen"]), (0, 0))
        self.assertEqual(result["requests"]["background"], 6)
        responses = [row for row in self.records() if row["event"] == "response" and row["category"] == "background"]
        self.assertEqual(len(responses), 6)
        self.assertEqual({row["business_status"] for row in responses}, {"4000", "40302"})
        self.assertFalse((self.province.instance() / "state/block.json").exists())

    async def test_observe_passive_verification_failure_never_opens_a_menu_or_reports_success(self):
        self.assertTrue((await self.tree())["ok"])
        await self.page.evaluate("window.fixtureMountOnRead = true")
        result = await self.observe(["m1"], 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["reason"], "observation_tree_business_attempt")
        self.assertEqual(result["menus"], [])
        self.assertEqual(result["requests"]["business"], 0)
        self.assertFalse(result["requests"]["needs_review"])
        self.assertFalse(any(row["event"] == "menu_open_intent" for row in self.records()))
        self.assertFalse((self.province.instance() / "evidence/screenshots").exists())
        self.assertFalse((self.province.instance() / "state/block.json").exists())
        self.assertNotIn("/mount.json", self.fulfilled)

    async def test_page_abort_while_queued_is_not_sent_and_telemetry_does_not_stop_the_next_request(self):
        spacing = asyncio.Event()
        async def sleep(delay):
            spacing.set()
            await asyncio.sleep(delay)
        gate = self.gate_factory(self.page, self.origin, self.province.instance(), max_business_requests=4,
                                 interval=0.5, request_timeout=3, sleep=sleep)
        async with gate:
            await self.page.evaluate("async () => {await (await fetch('./data.json',{method:'POST',body:'{}'})).text();}")
            await gate.wait_idle()
            await self.page.evaluate("window.startFixtureCancelledRequest()")
            await asyncio.wait_for(spacing.wait(), 3)
            self.assertEqual(gate.counts["business"], 1)
            await self.page.evaluate("window.fixtureController.abort()")
            await self.page.wait_for_function("window.fixtureCancelName === 'AbortError'")
            await self.page.evaluate("window.fixtureCancelledResult")
            await recon._settle(gate, quiet=0.1)
            self.assertEqual(gate.business_seen, 2)
            self.assertEqual((gate.counts["business"], gate.counts["telemetry"]), (1, 2))
            self.assertFalse(gate.closed)
            self.assertFalse(gate.blocked)
            self.assertFalse(gate._serial.locked())
            await self.page.evaluate("async () => {await (await fetch('./data.json',{method:'POST',body:'{}'})).text();}")
            await gate.wait_idle()
            self.assertEqual((gate.business_seen, gate.counts["business"]), (3, 2))
            self.assertFalse(gate.closed)
        aborted = next(row for row in self.records() if row.get("sequence") == 2)
        self.assertEqual((aborted["event"], aborted["outcome"], aborted["reason"]),
                         ("business_aborted", "not_sent", "page_cancelled_before_send"))
        self.assertFalse(any(row["event"] == "business_response" and row.get("outcome") == "unknown" for row in self.records()))
        self.assertNotIn("/cancelled.json", self.fulfilled)
        self.assertNotIn("/px-gateway/exception/sendError", self.fulfilled)
        self.assertEqual(self.fulfilled.count("/data.json"), 2)
        self.assertFalse((self.province.instance() / "state/block.json").exists())

    async def test_guid_tree_identity_opens_the_matching_loaded_node(self):
        from pmos.browser.inspection import OPEN_JS, TREE_JS
        await self.page.evaluate("""() => {
          const tree=document.createElement('div');tree.className='el-tree';
          tree.innerHTML='<div class="el-tree-node"><div class="el-tree-node__content">合成GUID栏目</div></div>';
          document.body.append(tree);
          const data={guid:'synthetic-guid',label:'合成GUID栏目'},node={level:1,parent:null};
          tree.__vue__={props:{label:'label',children:'children'},data:[data],getNode:value=>value===data?node:null,
            $nextTick:callback=>callback()};
          tree.querySelector('.el-tree-node').__vue__={node};
          tree.querySelector('.el-tree-node__content').onclick=()=>{window.guidClicked=true};
        }""")
        tree = await self.page.evaluate(TREE_JS)
        menu = next(menu for menu in tree["menus"] if menu["id"] == "element-tree:0:synthetic-guid")
        self.assertEqual(menu["path"], ["合成GUID栏目"])
        self.assertTrue((await self.page.evaluate(OPEN_JS, menu))["opened"])
        self.assertTrue(await self.page.evaluate("window.guidClicked"))
