"""Real DOM/PNG with all responses fulfilled from local files; no server/network."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import quote, urlsplit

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
                                                      service_workers="block", accept_downloads=True)
        self.unexpected_requests = []
        self.fulfilled = []
        self.response_headers = {}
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
                            headers=self.response_headers.get(parsed.path, {}), body=path.read_bytes())

    def gate_factory(self, *args, **kwargs):
        return LocalFileGate(*args, **kwargs, fulfill_local=self.fulfill_local)

    async def tree(self):
        return await recon.menu_tree(self.page, self.province, gate_factory=self.gate_factory)

    async def observe(self, menus, budget):
        return await recon.menu_observe(self.page, self.province, menus, budget, gate_factory=self.gate_factory)

    def records(self):
        return [json.loads(line) for line in (self.province.instance() / "evidence/observe.jsonl").read_text().splitlines()]

    async def prepare_query(self, *, empty=False, sends=True, attempt="synthetic-query"):
        if empty:
            (self.root / "data.json").write_text('{"status":0,"data":[]}')
        await self.page.evaluate("""({empty,sends}) => {
          const button=document.createElement('button');button.textContent='查询';
          window.fixtureQueryClicks=0;
          button.onclick=async()=>{window.fixtureQueryClicks++;
            if(sends)await (await fetch('./data.json',{method:'POST',body:JSON.stringify({date:document.querySelector('input[type=date]').value})})).json();
            document.querySelector('[data-observe-data]').innerHTML=empty?'<div class="el-table"><div class="el-table__empty-block">暂无数据</div></div>':'<table><thead><tr><th>字段</th><th>数值</th></tr></thead><tbody><tr><td>夹具查询结果</td><td>0</td></tr><tr><td>夹具负数</td><td>-1</td></tr></tbody></table>';
          };document.body.appendChild(button);
        }""", {"empty": empty, "sends": sends})
        self.assertTrue((await self.tree())["ok"])
        from pmos.browser.inspection import QUERY_CONTROLS_JS
        controls = await self.page.evaluate(QUERY_CONTROLS_JS)
        date = next(item for item in controls["controls"] if item["type"] == "date")
        plan = {"schema": "pmos-menu-query-plan/1", "attempt_id": attempt, "alias": "HL001",
                "menu_id": "m1", "mode": "query", "steps": [
                    {"kind": "fill", "selector": date["selector"], "value": "2020-01-01"}]}
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))
        return plan

    async def test_native_query_waits_for_data_keeps_zero_and_negative_and_retains_response_bytes(self):
        plan = await self.prepare_query()
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"])
        self.assertEqual(await self.page.evaluate("window.fixtureQueryClicks"), 1)
        item = result["menus"][0]["query_evidence"]
        self.assertEqual((item["status"], item["rows"]), ("queried_nonempty", 2))
        receipt = json.loads((self.province.instance() / item["file"]).read_text())
        self.assertEqual(receipt["query"]["query_business_requests"], 1)
        self.assertEqual(receipt["data"]["tables"][0]["rows"], [["夹具查询结果", "0"], ["夹具负数", "-1"]])
        self.assertEqual(len(receipt["screenshots"]), 2)
        self.assertTrue(all(row["attempt_id"] == plan["attempt_id"] for row in receipt["screenshots"]))
        self.assertTrue(receipt["response_snapshots"])
        import hashlib
        for row in receipt["response_snapshots"]:
            payload = (self.province.instance() / row["file"]).read_bytes()
            self.assertEqual(hashlib.sha256(payload).hexdigest(), row["sha256"])
        with self.assertRaisesRegex(ValueError, "already_completed"):
            await self.observe(["m1"], 4)

    async def test_successful_empty_query_is_distinct_from_a_page_with_no_query_request(self):
        await self.prepare_query(empty=True, attempt="synthetic-empty")
        result = await self.observe(["m1"], 4)
        self.assertEqual(result["menus"][0]["query_evidence"]["status"], "queried_empty")
        await self.prepare_query(sends=False, attempt="synthetic-unsent")
        result = await self.observe(["m1"], 4)
        self.assertEqual(result["menus"][0]["query_evidence"]["status"], "unverified")

    async def prepare_single_image_query(self, *, outcome):
        plan = await self.prepare_query(attempt="single-" + outcome)
        (self.root / "query.json").write_text({
            "nonempty": '{"status":0,"data":[{"value":0},{"value":-1}]}',
            "empty": '{"status":0,"data":[]}',
            "unsent": '{"status":0,"data":[]}',
            "stale": '{"status":0,"data":[{"value":7}]}',
            "denied": '{"status":40302,"data":null}',
        }[outcome])
        self.files["/query.json"] = self.root / "query.json"
        await self.page.evaluate("""outcome => {
          const button=[...document.querySelectorAll('button')].find(e => e.textContent==='查询');
          button.onclick=async()=>{
            const panel=document.querySelector('[data-observe-data]');
            panel.innerHTML='<div class="el-loading-mask">合成加载中</div>';
            const result=outcome==='unsent'?{data:[]}:await (await fetch('./query.json',{method:'POST',body:'{}'})).json();
            await new Promise(resolve=>setTimeout(resolve,550));
            if(outcome==='denied')return;
            const rows=outcome==='stale'?[{value:1}]:result.data;
            panel.innerHTML='<div class="el-table">'+(rows.length
                ? '<table><tbody>'+rows.map(row=>'<tr><td>'+row.value+'</td></tr>').join('')+'</tbody></table>'
                : '<div class="el-table__empty-block">暂无数据</div>')+'</div>';
            panel.firstElementChild.__vue__={data:rows};
          };
        }""", outcome)
        plan["single_result_image"] = True
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))

    async def read_single_image_query(self):
        result = await self.observe(["m1"], 4)
        self.assertEqual(len(result["menus"]), 1)
        evidence = result["menus"][0]["query_evidence"]
        return json.loads((self.province.instance() / evidence["file"]).read_text())

    def prepare_batch_plan(self):
        path = self.province.instance() / "evidence/menu_query_plan.json"
        first = json.loads(path.read_text())
        second = {**first, "menu_id": "m2", "alias": "HL002", "attempt_id": "synthetic-batch-second"}
        plans = [first, second]
        path.write_text(json.dumps({"schema": "pmos-menu-query-batch/1", "plans": plans}))
        return plans

    async def test_query_batch_binds_each_menu_to_its_own_response_and_single_png(self):
        from hashlib import sha256

        await self.prepare_single_image_query(outcome="nonempty")
        plans = self.prepare_batch_plan()
        empty = self.root / "empty.json"
        empty.write_text('{"status":0,"data":[]}')
        self.files["/empty.json"] = empty
        await self.page.evaluate("""() => {
          const button=[...document.querySelectorAll('button')].find(e=>e.textContent==='查询');
          const first=button.onclick;
          button.onclick=async()=>{
            if(location.hash==='#/first')return first();
            const panel=document.querySelector('[data-observe-data]');
            panel.innerHTML='<div class="el-loading-mask">合成加载中</div>';
            const result=await (await fetch('./empty.json',{method:'POST',body:'{}'})).json();
            panel.innerHTML='<div class="el-table"><div class="el-table__empty-block">暂无数据</div></div>';
            panel.firstElementChild.__vue__={data:result.data};
          };
        }""")
        result = await self.observe(["m1", "m2"], 20)
        self.assertTrue(result["ok"], result["requests"])
        self.assertEqual(result["requests"]["max_inflight"], 1)
        self.assertEqual(len(self.context.pages), 1)
        expected = [("queried_nonempty", 2, self.root / "query.json"), ("queried_empty", 0, empty)]
        for item, plan, (status, rows, source) in zip(result["menus"], plans, expected, strict=True):
            receipt = json.loads((self.province.instance() / item["query_evidence"]["file"]).read_bytes())
            self.assertEqual((receipt["alias"], receipt["status"]), (plan["alias"], status))
            self.assertEqual({part["menu_id"] for part in receipt["response_snapshots"]}, {plan["menu_id"]})
            image, = receipt["screenshots"]
            binding = receipt["result_assessment"]["single_result_image"]
            self.assertEqual(binding["source_rows"], rows)
            self.assertEqual(binding["response_sha256"], sha256(source.read_bytes()).hexdigest())
            self.assertEqual(image["attempt_id"], plan["attempt_id"])

    async def test_query_batch_stops_before_next_menu_on_permission_block(self):
        await self.prepare_single_image_query(outcome="denied")
        plans = self.prepare_batch_plan()
        result = await self.observe(["m1", "m2"], 20)
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["reason"], "observation_business_denied")
        first, = result["menus"]
        self.assertEqual(first["screenshots"], [])
        later_intent = self.province.instance() / "evidence/query-intents" / (plans[1]["attempt_id"] + ".json")
        self.assertFalse(later_intent.exists())
        self.assertFalse(any(event.get("menu_id") == "m2" for event in self.records()))

    async def test_single_image_keeps_one_full_png_for_settled_bound_rows_or_real_empty(self):
        from hashlib import sha256

        for outcome, count in (("nonempty", 2), ("empty", 0)):
            with self.subTest(outcome=outcome):
                # Recreate the original controls for the second scenario.
                await self.page.goto(self.origin + "/recon_menu.html")
                await self.prepare_single_image_query(outcome=outcome)
                receipt = await self.read_single_image_query()
                self.assertEqual(receipt["status"], "queried_" + outcome, receipt["result_assessment"])
                shot, = receipt["screenshots"]
                self.assertEqual((shot["kind"], shot["attempt_id"], shot["evidence_kind"]),
                                 ("full", "single-" + outcome, "query_result"))
                png = (self.province.instance() / shot["file"]).read_bytes()
                self.assertEqual(sha256(png).hexdigest(), shot["sha256"])
                binding = receipt["result_assessment"]["single_result_image"]
                self.assertEqual(binding["source_rows"], count)
                self.assertEqual(binding["response_sha256"], sha256((self.root / "query.json").read_bytes()).hexdigest())
                self.assertTrue(binding["representative_page_only"])
                self.assertFalse(receipt["result_assessment"]["dataset_completeness_verified"])

    async def test_single_image_binds_the_table_response_after_an_additional_options_request(self):
        from hashlib import sha256

        await self.prepare_single_image_query(outcome="nonempty")
        path = self.root / "options.json"
        path.write_text('{"status":0,"data":[{"label":"fixture option"}]}')
        self.files["/options.json"] = path
        await self.page.evaluate("""() => {
          const button=[...document.querySelectorAll('button')].find(e => e.textContent==='查询');
          const query=button.onclick;
          button.onclick=async()=>{
            await (await fetch('./options.json',{method:'POST',body:'{}'})).json();
            await query();
          };
        }""")
        receipt = await self.read_single_image_query()
        self.assertEqual(receipt["status"], "queried_nonempty", receipt["result_assessment"])
        self.assertEqual(len(receipt["screenshots"]), 1)
        binding = receipt["result_assessment"]["single_result_image"]
        sends = [e for e in self.records() if e["event"] == "business_request" and e.get("path") == "/query.json"]
        sent, = sends
        self.assertEqual(binding["request_sequence"], sent["sequence"])
        self.assertEqual(binding["business_requests_in_click_window"], 2)
        self.assertEqual(binding["response_sha256"], sha256((self.root / "query.json").read_bytes()).hexdigest())

    async def test_single_image_omits_unsent_stale_and_permission_denied_renderings(self):
        for outcome, reason in (("unsent", "query_request_not_observed"), ("stale", "single_result_image_not_bound"),
                                ("denied", "observation_blocked")):
            with self.subTest(outcome=outcome):
                await self.page.goto(self.origin + "/recon_menu.html")
                await self.prepare_single_image_query(outcome=outcome)
                receipt = await self.read_single_image_query()
                self.assertEqual(receipt["status"], "unverified")
                self.assertEqual(receipt["result_assessment"]["reason"], reason)
                self.assertEqual(receipt["screenshots"], [])
                self.assertFalse((self.province.instance() / "evidence/screenshots/HL001" / receipt["attempt_id"]).exists())
                if outcome == "denied":
                    self.assertEqual(receipt["requests"]["reason"], "observation_business_denied")
                    self.assertIsNone(receipt["data"])
                    self.assertEqual(receipt["response_snapshots"], [])
                    self.assertTrue((self.province.instance() / "state/block.json").is_file())

    async def test_labeled_text_date_picker_uses_the_requested_date(self):
        plan = await self.prepare_query(attempt="synthetic-text-date")
        await self.page.evaluate("""() => {
          const date=document.querySelector('input[type=date]');date.type='text';date.setAttribute('aria-label','选择日期');
          [...document.querySelectorAll('button')].find(b=>b.innerText==='查询').onclick=async()=>{
            window.fixtureQueryClicks++;window.fixtureSubmittedDate=date.value;
            await (await fetch('./data.json',{method:'POST',body:JSON.stringify({date:date.value})})).json();
            document.querySelector('[data-observe-data]').innerHTML='<table><thead><tr><th>数值</th></tr></thead><tbody><tr><td>0</td></tr></tbody></table>';
          };
        }""")
        plan.update(steps=[], sample_date="2020-02-02")
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"], result)
        self.assertEqual(await self.page.evaluate("window.fixtureSubmittedDate"), "2020-02-02")
        self.assertEqual(await self.page.evaluate("window.fixtureQueryClicks"), 1)
        self.assertEqual(result["menus"][0]["query_evidence"]["status"], "queried_nonempty")

    async def test_datetime_range_fills_both_native_inputs_before_query(self):
        plan = await self.prepare_query(attempt="synthetic-datetime-range")
        await self.page.evaluate("""() => {
          const old=document.querySelector('input[type=date]'),range=document.createElement('div');
          range.className='el-date-editor el-date-editor--datetimerange';range.__vue__={type:'datetimerange'};
          const start=document.createElement('input'),end=document.createElement('input');
          start.setAttribute('aria-label','开始日期');end.setAttribute('aria-label','结束日期');range.append(start,end);old.replaceWith(range);
          [...document.querySelectorAll('button')].find(b=>b.innerText==='查询').onclick=async()=>{
            window.fixtureSubmittedRange=[start.value,end.value];
            await (await fetch('./data.json',{method:'POST',body:JSON.stringify({start:start.value,end:end.value})})).json();
            document.querySelector('[data-observe-data]').innerHTML='<table><tbody><tr><td>1</td></tr></tbody></table>';
          };
        }""")
        plan.update(steps=[], sample_date="2020-02-02")
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"], result)
        self.assertEqual(await self.page.evaluate("window.fixtureSubmittedRange"),
                         ["2020-02-02 00:00:00", "2020-02-02 23:59:59"])
        self.assertEqual(result["requests"]["business"], 2)  # Native menu open, then query.

    async def test_opt_in_selects_only_a_visible_enabled_loaded_component_option(self):
        plan = await self.prepare_query(attempt="synthetic-loaded-default")
        await self.page.evaluate("""() => {
          document.querySelector('#lazy-select').remove();
          const select=document.createElement('div');select.className='el-select';
          select.innerHTML='<input readonly placeholder="请选择范围">';
          select.__vue__={$options:{name:'ElSelect'},value:'',cachedOptions:[]};
          const dropdown=document.createElement('div');dropdown.className='el-select-dropdown';dropdown.style.display='none';
          dropdown.innerHTML='<li class="el-select-dropdown__item is-disabled">合成禁用选项</li><li class="el-select-dropdown__item">合成可用选项</li>';
          select.onclick=()=>{dropdown.style.display='block'};
          dropdown.children[1].onclick=()=>{select.__vue__.value='synthetic-enabled';select.querySelector('input').value='合成可用选项';dropdown.style.display='none'};
          document.body.append(select,dropdown);window.fixtureDefaultSelect=select;
        }""")
        plan.update(steps=[], choose_loaded_defaults=True)
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"], result)
        self.assertEqual(await self.page.evaluate("window.fixtureDefaultSelect.__vue__.value"), "synthetic-enabled")
        self.assertEqual(await self.page.evaluate("window.fixtureQueryClicks"), 1)
        self.assertTrue(any(r["event"]=="menu_query_loaded_default_intent" for r in self.records()))

    async def test_opt_in_native_select_preserves_zero_as_a_valid_option(self):
        plan = await self.prepare_query(attempt="synthetic-native-default")
        await self.page.evaluate("""() => {
          document.querySelector('#lazy-select').remove();
          const select=document.createElement('select');select.id='synthetic-native-default';
          select.innerHTML='<option value="" disabled selected>请选择</option><option value="0">合成零选项</option>';
          document.body.append(select);
        }""")
        plan.update(steps=[], choose_loaded_defaults=True)
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"], result)
        self.assertEqual(await self.page.locator('#synthetic-native-default').input_value(), "0")
        self.assertEqual(await self.page.evaluate("window.fixtureQueryClicks"), 1)

    async def test_successful_request_without_a_result_container_is_not_an_empty_sample(self):
        await self.prepare_query(attempt="synthetic-missing-result")
        await self.page.evaluate("""() => {
          [...document.querySelectorAll('button')].find(b=>b.innerText==='查询').onclick=async()=>{
            await (await fetch('./data.json',{method:'POST',body:'{}'})).json();
            document.querySelector('[data-observe-data]').innerHTML='<p>合成页面尚未渲染结果</p>';
          };
        }""")
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"])
        item = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / item["file"]).read_text())
        self.assertEqual(item["status"], "unverified")
        self.assertEqual(receipt["result_assessment"]["reason"], "result_container_missing")
        self.assertEqual(receipt["query"]["query_business_requests"], 1)

    async def test_a_blank_table_without_explicit_empty_confirmation_stays_unverified(self):
        await self.prepare_query(attempt="synthetic-blank-result")
        await self.page.evaluate("""() => {
          [...document.querySelectorAll('button')].find(b=>b.innerText==='查询').onclick=async()=>{
            await (await fetch('./data.json',{method:'POST',body:'{}'})).json();
            document.querySelector('[data-observe-data]').innerHTML='<table><thead><tr><th>字段</th></tr></thead><tbody></tbody></table>';
          };
        }""")
        result = await self.observe(["m1"], 4)
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        self.assertEqual(receipt["status"], "unverified")
        self.assertEqual(receipt["result_assessment"]["reason"], "empty_result_not_confirmed")
        self.assertTrue(receipt["response_snapshots"])

    async def test_clipped_query_rows_and_columns_are_recorded_without_claiming_complete_data(self):
        await self.prepare_query(attempt="synthetic-clipped-result")
        await self.page.evaluate("""() => {
          [...document.querySelectorAll('button')].find(b=>b.innerText==='查询').onclick=async()=>{
            await (await fetch('./data.json',{method:'POST',body:'{}'})).json();
            document.querySelector('[data-observe-data]').innerHTML='<div class="el-table" style="width:250px;height:60px;overflow:auto"><table style="width:2000px"><thead><tr><th>合成列甲</th><th>合成列乙</th></tr></thead><tbody>'+[0,1,2,3].map(n=>'<tr><td>合成行'+n+'</td><td>'+n+'</td></tr>').join('')+'</tbody></table></div>';
            document.querySelector('.el-table').__vue__={data:[{value:0},{value:1},{value:2},{value:3}]};
          };
        }""")
        result = await self.observe(["m1"], 4)
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        self.assertEqual(receipt["status"], "queried_nonempty")
        assessment = receipt["result_assessment"]
        self.assertFalse(assessment["dataset_completeness_verified"])
        viewport = assessment["table_viewports"][0]
        self.assertEqual(viewport["rendered_rows"], 4)
        self.assertTrue(viewport["native_data_fully_rendered"])
        self.assertFalse(viewport["all_rendered_rows_and_columns_visible"])
        self.assertLess(viewport["fully_visible_data_cells"], viewport["rendered_data_cells"])

    async def test_hidden_login_frame_does_not_alarm_but_visible_login_still_stops(self):
        path = self.root / "hidden-login.html"
        path.write_text('<form><input type="password"></form>')
        self.files["/hidden-login.html"] = path
        await self.page.evaluate("""() => {const f=document.createElement('iframe');f.id='synthetic-login';f.style.display='none';f.src='./hidden-login.html';document.body.appendChild(f)}""")
        await self.page.wait_for_function("document.querySelector('#synthetic-login').contentDocument?.querySelector('input')")
        gate = self.gate_factory(self.page, self.origin, self.province.instance(), max_business_requests=1)
        async with gate:
            await recon._alarm(self.page, self.province, gate)
            self.assertFalse(gate.closed)
            await self.page.locator('#synthetic-login').evaluate("e => e.style.display='block'")
            await recon._alarm(self.page, self.province, gate)
            self.assertEqual(gate.reason, "observation_login_form")

    async def test_same_page_popup_option_only_records_native_same_origin_target(self):
        from pmos.browser.inspection import ARM_JS, DISARM_JS
        await self.page.evaluate(ARM_JS, {"same_page_popup": True})
        await self.page.evaluate("window.open('./recon_menu.html#/native')")
        value = await self.page.evaluate("() => window[Symbol.for('pmos.observe.guard')]")
        self.assertEqual(value["same_page_target"], self.origin + "/recon_menu.html#/native")
        self.assertFalse(value["refused"])
        await self.page.evaluate("window.open('https://other.invalid/')")
        self.assertTrue(await self.page.evaluate("() => window[Symbol.for('pmos.observe.guard')].refused"))
        self.assertEqual(len(self.context.pages), 1)
        await self.page.evaluate(DISARM_JS)

    async def test_native_popup_menu_is_opened_in_the_existing_page_under_the_same_gate(self):
        await self.page.evaluate("() => {document.querySelector('[data-menu-id=m1]').onclick=async()=>{await (await fetch('./data.json',{method:'POST',body:'{}'})).text();window.open('./recon_menu.html#/same-tab')}}")
        self.assertTrue((await self.tree())["ok"])
        plan = {"schema": "pmos-menu-query-plan/1", "attempt_id": "synthetic-same-tab", "alias": "HL078",
                "menu_id": "m1", "mode": "inspect", "same_page_popup": True}
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.page.url.endswith("#/same-tab"))
        self.assertEqual(len(self.context.pages), 1)
        self.assertEqual(result["requests"]["business"], 1)
        self.assertTrue(any(row["event"] == "menu_same_page_navigation_intent" for row in self.records()))

    async def test_loaded_disclosure_tree_uses_native_decoder_and_node_click_before_date_query(self):
        await self.prepare_query(attempt="synthetic-column-query")
        await self.page.evaluate("""() => {
          const leaf={guid:'synthetic-column-leaf',label:'合成披露指标',viewname:'syntheticView',infoCode:'syntheticInfo',children:[]};
          const header={$options:{name:'chHeader'},menuBoxObj:{synthetic:[{guid:'synthetic-column-group',label:'合成栏目',children:[leaf]}]}};
          const aside={$options:{name:'chAside'},decryData:data=>data,$refs:{tree:{getNode:id=>({id})}},handleNodeClick:(node)=>{
            window.fixtureNativeNode=node.guid;fetch('./mount.json',{method:'POST',body:'{}'}).catch(()=>{});
          }};
          document.querySelector('nav').__vue__={$options:{name:'SyntheticApp'},$children:[header,aside]};
        }""")
        self.assertTrue((await self.tree())["ok"])
        loaded = json.loads((self.province.instance() / "evidence/menu_tree.json").read_text())
        leaf = next(m for m in loaded["menus"] if m["id"] == "synthetic-column-leaf")
        self.assertEqual(leaf["source"], "loaded_disclosure_component")
        self.assertEqual(leaf["path"], ["disclosure", "合成栏目", "合成披露指标"])
        plan_path = self.province.instance() / "evidence/menu_query_plan.json"
        plan = json.loads(plan_path.read_text())
        plan.update(menu_id=leaf["id"], steps=[], sample_date="2020-01-01")
        plan_path.write_text(json.dumps(plan))
        result = await self.observe([leaf["id"]], 4)
        self.assertTrue(result["ok"], result)
        self.assertEqual(await self.page.evaluate("window.fixtureNativeNode"), leaf["id"])
        self.assertEqual(await self.page.locator('input[type=date]').input_value(), "2020-01-01")
        self.assertEqual(result["menus"][0]["query_evidence"]["status"], "queried_nonempty")
        self.assertEqual(result["requests"]["business"], 2)

    async def test_known_service_exception_skips_the_menu_without_query_or_data_screenshots(self):
        await self.prepare_query(attempt="synthetic-service-error")
        path = self.root / "service-error.json"
        path.write_text(json.dumps({"status": 5030, "error": "Microservice internal exception",
                                    "message": "该服务暂不可用，请稍后再试！接口【合成服务】"}, ensure_ascii=False))
        self.files["/service-error.json"] = path
        await self.page.evaluate("""() => {
          const button=document.querySelector('[data-menu-id=m1]'),original=button.onclick;
          button.onclick=()=>{original();const frame=document.createElement('iframe');frame.src='./service-error.json';document.body.appendChild(frame)};
        }""")
        result = await self.observe(["m1"], 4)
        self.assertTrue(result["ok"], result)
        self.assertFalse((self.province.instance() / "state/block.json").exists())
        item = result["menus"][0]["query_evidence"]
        self.assertEqual(item["status"], "service_unavailable")
        receipt = json.loads((self.province.instance() / item["file"]).read_text())
        self.assertEqual(receipt["screenshots"], [])
        self.assertEqual(receipt["response_snapshots"], [])
        self.assertIsNone(receipt["data"])
        self.assertEqual(await self.page.evaluate("window.fixtureQueryClicks"), 0)

    async def test_service_exception_classification_is_scoped_and_explicit_rate_text_still_stops(self):
        from pmos.browser.inspection import SIGNALS_JS
        error = {"status": 5030, "error": "Microservice internal exception", "message": "该服务暂不可用，请稍后再试！"}
        await self.page.set_content('<pre></pre>')
        await self.page.locator('pre').evaluate('(e,value)=>e.textContent=JSON.stringify(value)', error)
        hl = await self.page.evaluate(SIGNALS_JS, {"province_id": "heilongjiang"})
        other = await self.page.evaluate(SIGNALS_JS, {"province_id": "jilin"})
        self.assertTrue(hl["service_unavailable"])
        self.assertFalse(hl["frequent"])
        self.assertFalse(other["service_unavailable"])
        self.assertTrue(other["frequent"])
        error["message"] += "访问频繁"
        await self.page.locator('pre').evaluate('(e,value)=>e.textContent=JSON.stringify(value)', error)
        hl = await self.page.evaluate(SIGNALS_JS, {"province_id": "heilongjiang"})
        self.assertTrue(hl["frequent"])
        self.assertFalse(hl["service_unavailable"])
        await self.page.set_content('<div>请稍后再试</div>')
        self.assertTrue((await self.page.evaluate(SIGNALS_JS, {"province_id": "heilongjiang"}))["frequent"])

    async def test_linked_report_denial_in_visible_http200_json_document_is_not_query_evidence(self):
        from pmos.browser.inspection import SIGNALS_JS

        await self.prepare_query(attempt="synthetic-linked-denied")
        payload = {"status": 40302, "message": "当前没有该接口访问权限，请联系管理员授权后访问"}
        path = self.root / "linked-report.json"
        path.write_text(json.dumps(payload, ensure_ascii=False))
        self.files["/linked-report.json"] = path
        await self.page.evaluate("""() => {
          const menu=document.querySelector('[data-menu-id=m1]'),open=menu.onclick;
          menu.onclick=()=>{open();const frame=document.createElement('iframe');
            frame.src='./linked-report.json';frame.id='synthetic-link';
            frame.style.display='none';document.body.append(frame);
            frame.onload=()=>setTimeout(()=>{frame.style.display='block';},200);
          };
        }""")
        result = await self.observe(["m1"], 4)
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["reason"], "observation_business_denied")
        self.assertEqual(await self.page.evaluate("window.fixtureQueryClicks"), 0)
        events = self.records()
        report, = [e for e in events if e["event"] == "visible_report_permission_denied"]
        self.assertEqual((report["menu_id"], report["business_status"], report["report_content_absent"]),
                         ("m1", 40302, True))
        self.assertTrue(any(e["event"] == "response" and e.get("category") == "static"
                            and e.get("http_status") == 200 and e.get("path") == "/linked-report.json" for e in events))
        self.assertFalse((self.province.instance() / "evidence/screenshots.jsonl").exists())
        self.assertFalse((self.province.instance() / "evidence/query-data").exists())
        self.assertTrue((self.province.instance() / "state/block.json").exists())
        frame = self.page.frame_locator('#synthetic-link').locator('html')
        flags = await frame.evaluate('(element,source)=>(0,eval)(source)({province_id:"jilin"})', SIGNALS_JS)
        self.assertFalse(flags["report_permission_denied"])
        await self.page.set_content('<pre></pre>')
        await self.page.locator('pre').evaluate('(e,x)=>{e.textContent=JSON.stringify(x)}', payload)
        self.assertFalse((await self.page.evaluate(SIGNALS_JS, {"province_id": "heilongjiang"}))["report_permission_denied"])

    async def prepare_record_download(self, attempt, *, native=False):
        await self.prepare_query(attempt=attempt)
        payload = b"%PDF-1.4\nsynthetic fixture bytes only\n%%EOF\n"
        path = self.root / "attachment.bin"
        path.write_bytes(payload)
        self.files["/attachment.bin"] = path
        if native:
            self.response_headers["/attachment.bin"] = {"content-disposition": "attachment; filename*=UTF-8''" + quote("合成附件.pdf")}
        await self.page.evaluate("value => {window.fixtureNativeDownload=value}", native)
        await self.page.evaluate("""() => {
          document.querySelector('.el-pagination').remove();
          const query=[...document.querySelectorAll('button')].find(b=>b.innerText==='查询');
          query.onclick=async()=>{
            window.fixtureQueryClicks++;await (await fetch('./data.json',{method:'POST',body:'{}'})).json();
            document.querySelector('[data-observe-data]').innerHTML='<table><thead><tr><th>标题</th><th>更新时间</th></tr></thead><tbody><tr><td><span id="fixture-record">合成数据发布</span></td><td>2020-01-01</td></tr></tbody></table>';
            document.querySelector('#fixture-record').onclick=()=>{
              const box=document.createElement('div');box.className='el-dialog';box.style.cssText='position:fixed;top:50px;left:200px;width:500px;height:300px;background:white;z-index:100';
              box.innerHTML='<button class="el-dialog__headerbtn"><i class="el-dialog__close">关闭</i></button><h2>合成数据发布</h2><p>2020-01-01</p><button id="fixture-attachment">合成附件.pdf</button>';
              box.querySelector('.el-dialog__close').onclick=()=>box.remove();
              box.querySelector('#fixture-attachment').onclick=async()=>{
                if(window.fixtureNativeDownload){const f=document.createElement('iframe');f.src='./attachment.bin';document.body.appendChild(f);return;}
                if(window.fixtureXhrDownload){const xhr=new XMLHttpRequest();xhr.open('GET','./attachment.bin');xhr.responseType='arraybuffer';xhr.send();return;}
                const buffer=await (await fetch('./attachment.bin')).arrayBuffer();
                const a=document.createElement('a');a.download='合成附件.pdf';a.href=URL.createObjectURL(new Blob([buffer],{type:'application/pdf'}));a.click();
              };document.body.appendChild(box);
            };
          };
        }""")
        plan_path = self.province.instance() / "evidence/menu_query_plan.json"
        plan = json.loads(plan_path.read_text())
        plan.update(open_record_index=0, download_attachment_index=0)
        plan_path.write_text(json.dumps(plan))
        return payload

    async def test_query_record_download_keeps_native_blob_and_restores_the_single_page(self):
        payload = await self.prepare_record_download("synthetic-record-download")
        result = await self.observe(["m1"], 5)
        self.assertTrue(result["ok"], result)
        item = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / item["file"]).read_text())
        record = receipt["query"]["record_evidence"]
        self.assertEqual(record["record"], {"title": "合成数据发布", "published": "2020-01-01"})
        self.assertEqual(len(record["attachments"]), 1)
        file = record["attachments"][0]
        self.assertEqual(file["format"], ".pdf")
        self.assertEqual((self.province.instance() / file["file"]).read_bytes(), payload)
        import hashlib
        self.assertEqual(file["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(receipt["screenshots"][0]["record_publication"]["published"], "2020-01-01")
        self.assertEqual(len(self.context.pages), 1)
        self.assertEqual(await self.page.locator('.el-dialog:visible').count(), 0)
        self.assertFalse(await self.page.evaluate("() => !!window[Symbol.for('pmos.observe.download')]"))
        self.assertEqual(result["requests"]["max_inflight"], 1)

    async def test_completed_browser_download_is_saved_before_disconnect_and_keeps_unknown_block(self):
        payload = await self.prepare_record_download("synthetic-native-download", native=True)
        created = []
        def factory(*args, **kwargs):
            gate = self.gate_factory(*args, **kwargs)
            created.append(gate)
            return gate
        self.page.on("download", lambda _: created[-1].stop("observation_unknown_request"))
        result = await recon.menu_observe(self.page, self.province, ["m1"], 5, gate_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["reason"], "observation_unknown_request")
        self.assertTrue((self.province.instance() / "state/block.json").exists())
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        record = receipt["query"]["record_evidence"]
        self.assertEqual(record["native_download_count"], 1)
        self.assertFalse(record["native_download_failed"])
        self.assertEqual(len(record["attachments"]), 1)
        saved = record["attachments"][0]
        self.assertEqual(saved["source"], "native_download")
        self.assertTrue(saved["requires_gate_reconciliation"])
        self.assertEqual((self.province.instance() / saved["file"]).read_bytes(), payload)
        self.assertEqual(receipt["status"], "unverified")
        self.assertEqual(receipt["screenshots"], [])

    async def test_native_browser_file_is_kept_when_the_attached_context_has_no_sdk_download_opt_in(self):
        await self.context.close()
        self.context = await self.browser.new_context(
            viewport={"width": 1024, "height": 768}, offline=True,
            service_workers="block", accept_downloads=False)
        await self.context.route("**/*", self.fulfill_local)
        self.page = await self.context.new_page()
        await self.page.goto(self.origin + "/recon_menu.html")
        payload = await self.prepare_record_download("synthetic-cdp-native-download", native=True)
        result = await self.observe(["m1"], 5)
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        record = receipt["query"]["record_evidence"]
        self.assertEqual(record["native_browser_download_count"], 1)
        self.assertEqual(record["download_transport"], "browser_cdp_completion")
        self.assertFalse(record["native_download_failed"])
        self.assertEqual(len(record["attachments"]), 1)
        saved = record["attachments"][0]
        self.assertEqual((self.province.instance() / saved["file"]).read_bytes(), payload)
        self.assertEqual(saved["source"], "native_download")
        self.assertFalse(receipt["result_assessment"]["dataset_completeness_verified"])
        if result["requests"]["reason"] == "observation_unknown_request":
            self.assertTrue((self.province.instance() / "state/block.json").exists())

    async def test_native_xhr_arraybuffer_is_retained_without_reissuing_the_request(self):
        payload = await self.prepare_record_download("synthetic-xhr-download")
        await self.page.evaluate("""() => {
          window.fixtureXhrDownload=true;window.fixtureOriginalXhrOpen=XMLHttpRequest.prototype.open;
          const read=Blob.prototype.arrayBuffer;Blob.prototype.arrayBuffer=async function(){await new Promise(r=>setTimeout(r,100));return read.call(this);};
        }""")
        p = self.province.instance() / "evidence/menu_query_plan.json"
        plan = json.loads(p.read_text());plan["download_path"] = "/attachment.bin";p.write_text(json.dumps(plan))
        created = []
        def factory(*args, **kwargs):
            gate = self.gate_factory(*args, **kwargs);created.append(gate);return gate
        self.page.on("response", lambda response: created[-1].stop("observation_unknown_request")
                     if urlsplit(response.url).path == "/attachment.bin" else None)
        result = await recon.menu_observe(self.page, self.province, ["m1"], 5, gate_factory=factory)
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        record = receipt["query"]["record_evidence"]
        self.assertEqual(record["native_response"]["source"], "native_xhr")
        self.assertEqual(len(record["attachments"]), 1)
        saved = record["attachments"][0]
        self.assertEqual(saved["source"], "native_xhr")
        self.assertEqual((self.province.instance() / saved["file"]).read_bytes(), payload)
        self.assertEqual(self.fulfilled.count("/attachment.bin"), 1)
        self.assertTrue(await self.page.evaluate("XMLHttpRequest.prototype.open===window.fixtureOriginalXhrOpen"))
        self.assertTrue(saved["requires_gate_reconciliation"])
        self.assertTrue((self.province.instance() / "state/block.json").exists())

    async def test_http200_xhr_business_error_is_diagnostic_evidence_not_an_indicator_file(self):
        await self.prepare_record_download("synthetic-xhr-error")
        (self.root / "attachment.bin").write_text('{"status":5001,"msg":"合成附件不可用","data":null}')
        await self.page.evaluate("window.fixtureXhrDownload=true")
        p = self.province.instance() / "evidence/menu_query_plan.json"
        plan = json.loads(p.read_text());plan["download_path"] = "/attachment.bin";p.write_text(json.dumps(plan))
        result = await self.observe(["m1"], 5)
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        record = receipt["query"]["record_evidence"]
        self.assertEqual(record["error"], "record_attachment_business_error")
        self.assertEqual(str(record["native_business_status"]), "5001")
        self.assertEqual(record["attachments"], [])
        self.assertFalse((self.province.instance() / "evidence/query-files").exists())
        self.assertEqual(self.fulfilled.count("/attachment.bin"), 1)
        self.assertTrue((self.province.instance() / "state/block.json").exists())

    async def test_http200_xhr_success_envelope_is_not_archived_as_pdf(self):
        await self.prepare_record_download("synthetic-xhr-missing-file")
        (self.root / "attachment.bin").write_text('{"status":0,"data":null}')
        await self.page.evaluate("window.fixtureXhrDownload=true")
        p = self.province.instance() / "evidence/menu_query_plan.json"
        plan = json.loads(p.read_text())
        plan["download_path"] = "/attachment.bin"
        p.write_text(json.dumps(plan))
        result = await self.observe(["m1"], 5)
        item = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / item["file"]).read_text())
        record = receipt["query"]["record_evidence"]
        self.assertEqual(record["error"], "record_attachment_content_unverified")
        self.assertEqual(record["attachments"], [])
        self.assertFalse((self.province.instance() / "evidence/query-files").exists())
        self.assertEqual(self.fulfilled.count("/attachment.bin"), 1)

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

    async def test_padded_loaded_menu_label_is_found_in_the_real_native_dom(self):
        await self.page.evaluate("""() => {
          window.__MENU_DATA__ = [{id:'synthetic-padded',title:'  合成空格菜单  '}];
          const item=document.createElement('span');
          item.textContent='合成空格菜单';
          item.style.display='block';
          document.body.appendChild(item);
        }""")
        result = await self.tree()
        self.assertTrue(result["ok"])
        cached = json.loads((self.province.instance() / "evidence/menu_tree.json").read_text())
        self.assertTrue(any(menu["source"] == "loaded_navigation_dom" and menu["path"] == ["合成空格菜单"]
                            for menu in cached["menus"]))
        self.assertEqual(result["requests"]["business"], 0)

    async def test_duplicate_dashboard_caption_uses_only_the_directory_expand_arrow(self):
        await self.page.evaluate("""() => {
          window.__MENU_DATA__ = [{menuId:'synthetic-folder',name:'合成重名目录',nextNode:[
            {menuId:'synthetic-child',name:'合成子项',nextNode:[]}
          ]}];
          const directory=document.createElement('div');
          directory.style.cssText='height:40px;line-height:40px';
          directory.innerHTML='<i class="synthetic-chevron-right" style="display:inline-block;width:12px;height:12px" aria-expanded="false"></i><span>合成重名目录</span>';
          const arrow=directory.querySelector('i');
          window.syntheticExpanded=0;
          arrow.onclick=()=>{window.syntheticExpanded++;arrow.setAttribute('aria-expanded','true')};
          document.body.appendChild(directory);
          const shortcut=document.createElement('div');
          shortcut.style.cssText='height:40px;line-height:40px';
          shortcut.innerHTML='<span>合成重名目录</span>';
          window.syntheticShortcutClicks=0;
          shortcut.onclick=()=>{window.syntheticShortcutClicks++};
          document.body.appendChild(shortcut);
        }""")
        self.assertTrue((await self.tree())["ok"])
        cached = json.loads((self.province.instance() / "evidence/menu_tree.json").read_text())
        menu = next(menu for menu in cached["menus"] if menu["source"] == "loaded_navigation_dom" and menu["path"] == ["合成重名目录"])
        self.assertTrue(menu["is_directory"])
        result = await self.observe([menu["id"]], 1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["requests"]["business"], 0)
        self.assertEqual(await self.page.evaluate("window.syntheticExpanded"), 1)
        self.assertEqual(await self.page.evaluate("window.syntheticShortcutClicks"), 0)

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

    async def test_native_leaf_uses_navigation_instead_of_identical_breadcrumb(self):
        await self.page.evaluate("""() => {
          window.__MENU_DATA__=[{id:'synthetic-native-home',title:'合成同名入口'}];
          window.nativeHomeClicks=0;window.breadcrumbHomeClicks=0;
          const container=document.createElement('div');container.className='menu-container';
          document.body.appendChild(container);
          const nav=document.createElement('div');
          nav.style.cssText='position:fixed;left:0;top:0;width:200px;height:100vh;background:white;z-index:2';
          const native=document.createElement('span');native.textContent='合成同名入口';
          native.onclick=()=>window.nativeHomeClicks++;
          nav.appendChild(native);container.appendChild(nav);
          const breadcrumb=document.createElement('span');breadcrumb.textContent='合成同名入口';
          breadcrumb.onclick=()=>window.breadcrumbHomeClicks++;
          container.appendChild(breadcrumb);
        }""")
        self.assertTrue((await self.tree())["ok"])
        cached=json.loads((self.province.instance()/"evidence/menu_tree.json").read_text())
        menu=next(menu for menu in cached["menus"] if menu["source"]=="loaded_navigation_dom" and menu["path"]==["合成同名入口"])
        result=await self.observe([menu["id"]],1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["requests"]["business"],0)
        self.assertEqual(await self.page.evaluate("window.nativeHomeClicks"),1)
        self.assertEqual(await self.page.evaluate("window.breadcrumbHomeClicks"),0)

    async def test_previous_vertical_scroll_is_reset_before_the_landing_capture(self):
        await self.page.evaluate("""() => {
          const wrapper=document.createElement('div');
          wrapper.id='synthetic-scroll-wrapper';wrapper.style.cssText='height:160px;overflow:auto';
          wrapper.innerHTML='<table><tr><th>合成表头</th></tr><tr><td>合成数据</td></tr></table><div style="height:1600px"></div>';
          document.body.appendChild(wrapper);wrapper.scrollTop=800;
          document.body.style.minHeight='2600px';window.scrollTo(0,1600);
        }""")
        self.assertGreater(await self.page.evaluate("scrollY"),0)
        self.assertGreater(await self.page.evaluate("document.querySelector('#synthetic-scroll-wrapper').scrollTop"),0)
        _,survey=await recon._survey(self.page,self.province.origin,wait_for_lazy=True)
        self.assertGreaterEqual(survey["scroll_reset_count"],2)
        self.assertEqual(await self.page.evaluate("scrollY"),0)
        self.assertEqual(await self.page.evaluate("document.querySelector('#synthetic-scroll-wrapper').scrollTop"),0)
        box=await self.page.locator('input[type=date]').bounding_box()
        self.assertGreaterEqual(box["y"],0)
        self.assertLess(box["y"]+box["height"],768)

    async def test_ready_old_table_is_not_captured_before_the_delayed_menu_mount(self):
        await self.page.evaluate("""() => {
          const target=document.querySelector('[data-observe-data]');
          target.dataset.phase='old';
          setTimeout(()=>{target.dataset.phase='current';target.innerHTML='<table><thead><tr><th>新页面</th></tr></thead></table>';},700);
        }""")
        _,survey=await recon._survey(self.page,self.province.origin,wait_for_lazy=True,content_quiet_seconds=1)
        self.assertEqual(await self.page.locator('[data-observe-data]').get_attribute('data-phase'),'current')
        self.assertIn('新页面',survey['tables'][0]['headers'])

    async def test_page_size_and_page_jump_controls_are_distinct_from_business_filters(self):
        await self.page.evaluate("""() => {
          const pagination=document.querySelector('.el-pagination');
          pagination.innerHTML='<select><option value="20">20条/页</option><option value="50">50条/页</option></select><input type="number" value="1">';
        }""")
        _,survey=await recon._survey(self.page,self.province.origin)
        paging=[control for control in survey['filters'] if control['purpose']=='pagination']
        self.assertEqual(len(paging),2)
        self.assertEqual(paging[0]['option_count'],2)
        self.assertTrue(all(control['purpose']=='query_or_form' for control in survey['filters'] if control not in paging))

    async def prepare_disclosure_turn(self, *, stale_rows=False, alias="HL153", scope_drift=False, last_page=2,
                                      two_page_followup=False, paging_limit=None, through_page=None, pinned=False,
                                      tail=False):
        from test_heilongjiang_disclosure import directory

        def row(i):
            return {"guid": f"synthetic-row-{i}", "title": f"合成行{i}", "attachment": ""}

        total = last_page * 2 - 1
        for number in range(1, last_page + 1):
            rows = [row(i) for i in range(number * 2 - 1, min(number * 2, total) + 1)]
            target = self.root / f"page-{number}.json"
            reports_next = not two_page_followup and number < last_page
            target.write_bytes(directory(rows, total, page=number, size=2,
                                         reported_pages=0 if two_page_followup else last_page,
                                         nextPage=number + 1 if reports_next else 0,
                                         hasNextPage=reports_next))
            self.files[f"/page-{number}.json"] = target
        await self.page.evaluate("""({stale,plain,drift,total,lastPage,pinned,tail}) => {
          const surface=document.querySelector('[data-observe-data]');
          const pager=document.querySelector('.el-pagination');
          const next=document.createElement('button');next.className='btn-next';next.textContent='下一页';
          pager.replaceChildren(next);
          const jump=document.createElement('input');jump.type='number';jump.value='1';
          if(tail){
            const wrapper=document.createElement('span');wrapper.className='el-pagination__jump';
            wrapper.append(jump);pager.append(wrapper);
            jump.onkeyup=e=>{if(e.key==='Enter')fakeRoute(jump.valueAsNumber);};
          }
          pager.__vue__={total,currentPage:1,pageSize:2};
          window.fixtureTurnClicks=0;
          const fakeRoute=async route=>{
            const body=JSON.stringify(plain?{data:{operateTimeArr:[],customInfoName:'',sourceName:'',
                marketId:drift&&route===2?'different-fixture':'fixture',menuId:'fixture'},
                pageInfo:{pageSizes1:['2'],pageSizes:[2],pageSize:2,pageNum:route}}:{test_page:route});
            const value=await (await fetch('/directory.json',{method:'POST',body})).json();
            pager.__vue__.currentPage=route; next.disabled=route===lastPage; jump.value=String(route);
            await new Promise(resolve=>setTimeout(resolve,200));
            if(stale && route===2)return;
            const component=document.createElement('div');component.className='el-table';
            component.__vue__={data:value.data.list.map((r,i)=>({...r,index:i,attachment:[],...(pinned?{content:''}:{})}))};
            const table=document.createElement('table'),tbody=document.createElement('tbody');
            for(const [i,r] of value.data.list.entries()){
              const tr=tbody.insertRow();tr.insertCell().textContent=(pinned&&i===0?'[置顶] ':'')+r.title;
            }
            table.append(tbody);component.append(table);surface.replaceChildren(component);
          };
          const query=document.createElement('button');query.textContent='查询';query.onclick=()=>fakeRoute(1);
          next.onclick=()=>{window.fixtureTurnClicks++;fakeRoute(pager.__vue__.currentPage+1);};document.body.appendChild(query);
        }""", {"stale": stale_rows, "plain": alias == "HL236", "drift": scope_drift,
               "total": total, "lastPage": last_page, "pinned": pinned, "tail": tail})
        fulfill_local = self.fulfill_local

        async def fulfill(route):
            if urlsplit(route.request.url).path != '/directory.json':
                return await fulfill_local(route)
            request = json.loads(route.request.post_data)
            chosen = request['pageInfo']['pageNum'] if 'pageInfo' in request else request['test_page']
            self.fulfilled.append(f'directory-page-{chosen}')
            await route.fulfill(status=200, content_type='application/json',
                                body=self.files[f'/page-{chosen}.json'].read_bytes())

        self.fulfill_local = fulfill
        self.assertTrue((await self.tree())["ok"])
        contracts = self.root / "offline-replay"
        contracts.mkdir()
        profile = {"sample_shape": "nonempty_data_list", "field_sets": ["synthetic"],
                   "allow_native_two_page_followup": two_page_followup}
        if paging_limit is not None:
            profile["native_paging_limit"] = paging_limit
        if tail:
            profile["native_paging_tail"] = [9, 11]
        if pinned:
            profile["browser_adds_empty_content"] = True
        (contracts / "disclosure.json").write_text(json.dumps({"schema_version": 1, "observed_page": 1,
            "observed_page_size": 2, "scope": "reviewed_page_one_shape_only",
            "menus": {alias: profile},
            "row_field_sets": {"synthetic": ["title", "attachment", "guid"]}}))
        plan = {"schema": "pmos-menu-query-plan/1", "menu_id": "m1", "alias": alias, "attempt_id": "fixture-turn",
                "mode": "query", "disclosure_next_page": True}
        if tail:
            plan["disclosure_tail"] = True
        if through_page is not None:
            plan["disclosure_last_page"] = through_page
        elif last_page == 3:
            plan["disclosure_last_page"] = 3
        (self.province.instance() / "evidence/menu_query_plan.json").write_text(json.dumps(plan))

    async def test_native_disclosure_turn_binds_each_png_and_original_after_loading(self):
        await self.prepare_disclosure_turn()
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        self.assertEqual(await self.page.evaluate("window.fixtureTurnClicks"), 1)
        entry = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / entry["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof["status"], "ui_and_response_matched", proof.get("reason"))
        self.assertEqual([p["request"]["sequence"] for p in proof["pages"]], [2, 3])
        self.assertEqual([p["data"]["tables"][0]["rows"] for p in proof["pages"]], [[['合成行1'], ['合成行2']], [['合成行3']]])
        self.assertIn(proof["pages"][1]["response_sha256"], {r["sha256"] for r in receipt["response_snapshots"]})
        self.assertEqual([p["result_page"] for p in receipt["screenshots"]], [1, 1, 2, 2])
        self.assertEqual(proof["conditional_coverage"]["remaining_rows"], 0)
        self.assertEqual(proof["conditional_coverage"]["state"], "request_scope_unverified")
        self.assertFalse(proof["request_scope_unchanged_verified"])

    async def test_native_disclosure_turn_accepts_bound_two_page_tail_with_placeholder_counters(self):
        await self.prepare_disclosure_turn(alias="HL185", two_page_followup=True)
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        entry = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / entry["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof["status"], "ui_and_response_matched", proof.get("reason"))
        self.assertEqual([p["result_page"] for p in receipt["screenshots"]], [1, 1, 2, 2])
        self.assertEqual(proof["conditional_coverage"]["remaining_rows"], 0)
        self.assertFalse(proof["request_scope_unchanged_verified"])

    async def test_native_disclosure_turn_with_stale_rows_does_not_take_result_png(self):
        await self.prepare_disclosure_turn(stale_rows=True)
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        self.assertEqual(await self.page.evaluate("window.fixtureTurnClicks"), 1)
        entry = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / entry["file"]).read_text())
        self.assertEqual(entry["status"], "unverified")
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof.get("reason"), "observation_query_disclosure_native_rows_changed")
        self.assertEqual([p["result_page"] for p in receipt["screenshots"]], [1, 1])
        self.assertEqual(proof["unverified_later_page"]["pager"]["currentPage"], 2)

    async def test_native_disclosure_turn_rejects_plain_request_scope_drift(self):
        await self.prepare_disclosure_turn(alias="HL236", scope_drift=True)
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        entry = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / entry["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(entry["status"], "unverified")
        self.assertEqual(proof.get("reason"), "observation_query_disclosure_plain_request_scope_changed")
        request = proof["pages"][0]["request"]
        self.assertEqual(request["plain_request_scope"]["page"], 1)
        self.assertNotIn("different-fixture", json.dumps(receipt))

    async def test_native_disclosure_turn_binds_plain_scope_without_retaining_values(self):
        await self.prepare_disclosure_turn(alias="HL236")
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        entry = result["menus"][0]["query_evidence"]
        receipt = json.loads((self.province.instance() / entry["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof["status"], "ui_and_response_matched", proof.get("reason"))
        self.assertTrue(proof["request_scope_unchanged_verified"])
        first, second = [p["request"]["plain_request_scope"] for p in proof["pages"]]
        self.assertEqual((first["page"], second["page"]), (1, 2))
        self.assertEqual(first["scope_sha256"], second["scope_sha256"])
        self.assertEqual(proof["conditional_coverage"]["state"], "covered_for_current_query")

    async def test_native_disclosure_turn_finishes_the_three_page_plain_query(self):
        await self.prepare_disclosure_turn(alias="HL236", last_page=3)
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        self.assertEqual(await self.page.evaluate("window.fixtureTurnClicks"), 2)
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof["status"], "ui_and_response_matched", proof.get("reason"))
        self.assertEqual([p["page"] for p in proof["pages"]], [1, 2, 3])
        self.assertEqual([shot["result_page"] for shot in receipt["screenshots"]], [1, 1, 2, 2, 3, 3])
        self.assertTrue(proof["request_scope_unchanged_verified"])
        self.assertEqual(proof["conditional_coverage"]["state"], "covered_for_current_query")
        self.assertEqual(proof["conditional_coverage"]["rows_seen"], 5)

    async def test_native_disclosure_turn_leaves_unvisited_tail_out_of_verified_rows(self):
        await self.prepare_disclosure_turn(alias="HL080", last_page=4, paging_limit=3, through_page=3,
                                           two_page_followup=True, pinned=True)
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof["status"], "ui_and_response_matched", proof.get("reason"))
        self.assertEqual([page["page"] for page in proof["pages"]], [1, 2, 3])
        self.assertEqual(proof["conditional_coverage"]["remaining_pages"], 1)
        self.assertEqual(proof["conditional_coverage"]["remaining_rows"], 1)

    async def test_native_disclosure_jump_binds_only_first_and_tail_pages(self):
        await self.prepare_disclosure_turn(alias="HL238", last_page=11, paging_limit=9, tail=True)
        result = await self.observe(["m1"], 8)
        self.assertTrue(result["ok"], result["requests"])
        receipt = json.loads((self.province.instance() / result["menus"][0]["query_evidence"]["file"]).read_text())
        proof = receipt["query"]["disclosure_paging"]
        self.assertEqual(proof["status"], "ui_and_response_matched", proof.get("reason"))
        self.assertEqual([page["page"] for page in proof["pages"]], [1, 9, 10, 11])
        self.assertEqual(proof["conditional_coverage"]["remaining_pages"], 7)
        self.assertEqual([p for p in self.fulfilled if p.startswith('directory-page-')],
                         ['directory-page-1', 'directory-page-9', 'directory-page-10', 'directory-page-11'])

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
