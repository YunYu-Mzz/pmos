"""Menu evidence uses a synthetic local fixture model and fake browser objects."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import cli, recon
from pmos.browser.transport import ObserveGate
from observation_helpers import Clock, PNG, Page, Request, Response, Route

FIXTURE = Path(__file__).parent / "fixtures/recon_menu.html"


class MenuRecon(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        directory = self.root / "province"
        directory.mkdir()
        (directory / "province.json").write_text('{"policy":{"response_interval_seconds":5}}')
        self.instance = self.root / "instance"
        self.province = SimpleNamespace(id="heilongjiang", origin="https://example.invalid", directory=directory,
                                        browser={}, policy=SimpleNamespace(request_timeout_seconds=1), instance=lambda: self.instance)
        self.page, self.clock = Page(), Clock()
        loaded = json.loads(re.search(r'<script type="application/json" id="fixture-menus">(.*?)</script>', FIXTURE.read_text(), re.S).group(1))
        menus = []

        def walk(nodes, parents):
            for node in nodes:
                path = [*parents, node["title"]]
                menus.append({"id": node["id"], "route": node.get("path"), "path": path, "depth": len(path)-1})
                walk(node.get("children", []), path)
        walk(loaded, [])
        self.page.tree = {"menus": menus, "truncated": False}

        async def settle(gate):
            await asyncio.sleep(0)
            await gate.wait_idle()
        patcher = patch.object(recon, "_settle", settle)
        patcher.start()
        self.addCleanup(patcher.stop)

    def factory(self, *args, **kwargs):
        return ObserveGate(*args, **kwargs, clock=self.clock, sleep=self.clock.sleep)

    async def tree(self):
        return await recon.menu_tree(self.page, self.province, gate_factory=self.factory)

    async def observe(self, menus=("m1", "m2"), budget=10):
        return await recon.menu_observe(self.page, self.province, list(menus), budget, gate_factory=self.factory)

    def records(self, name="observe"):
        path = self.instance / f"evidence/{name}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    async def test_tree_from_loaded_fixture_has_correct_paths_depths_and_zero_business_requests(self):
        result = await self.tree()
        self.assertTrue(result["ok"])
        tree = json.loads((self.instance / "evidence/menu_tree.json").read_text())
        self.assertEqual([(menu["id"], menu["path"], menu["depth"]) for menu in tree["menus"]],
                         [("root", ["合成目录"], 0), ("m1", ["合成目录", "合成报表"], 1), ("m2", ["合成目录", "合成公告"], 1)])
        self.assertEqual((result["requests"]["business"], result["requests"]["business_seen"]), (0, 0))
        self.assertEqual(self.page.clicked, [])

    async def test_heilongjiang_flat_native_directory_uses_the_loaded_permission_hierarchy(self):
        self.page.tree["menus"].extend([
            {"id": "synthetic-permission", "path": [" 合成目录 ", " 子目录 ", "合成报表"],
             "source": "loaded_component_or_router", "loaded_fields": ["menuId", "nextNode"]},
            {"id": "synthetic-native", "path": ["子目录"], "source": "loaded_navigation_dom"},
        ])
        result = await recon._tree(self.page, self.province.origin, province_id="heilongjiang")
        native = next(menu for menu in result["menus"] if menu["id"] == "synthetic-native")
        self.assertTrue(native["is_directory"])
        other = await recon._tree(self.page, self.province.origin, province_id="jilin")
        self.assertFalse(next(menu for menu in other["menus"] if menu["id"] == "synthetic-native")["is_directory"])

    async def test_mount_time_business_attempt_is_counted_aborted_and_tree_command_fails(self):
        route = Route()

        async def mounting():
            await self.page.context.handler(route)
        self.page.on_read = mounting
        result = await self.tree()
        self.assertFalse(result["ok"])
        self.assertEqual((result["requests"]["business"], result["requests"]["business_seen"]), (0, 1))
        self.assertEqual(route.continue_calls, 0)
        self.assertTrue(route.aborted.is_set())
        self.assertFalse((self.instance / "evidence/menu_tree.json").exists())
        self.assertFalse((self.instance / "state/block.json").exists())
        self.assertEqual(result["requests"]["reason"], "observation_tree_business_attempt")
        self.assertFalse(result["requests"]["needs_review"])

    async def test_passive_dom_error_after_known_abort_does_not_become_an_unknown_block(self):
        async def mounting():
            await self.page.context.handler(Route())
            raise RuntimeError("synthetic DOM read interrupted by the known abort")
        self.page.on_read = mounting
        result = await self.tree()
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["reason"], "observation_tree_business_attempt")
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_observe_initial_passive_check_fails_without_clicks_screenshots_or_block(self):
        await self.tree()
        async def mounting():
            await self.page.context.handler(Route())
        self.page.on_read = mounting
        result = await self.observe(menus=("m1",))
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["reason"], "observation_tree_business_attempt")
        self.assertFalse(result["requests"]["needs_review"])
        self.assertEqual(result["menus"], [])
        self.assertEqual(self.page.clicked, [])
        self.assertFalse(self.page.armed)
        self.assertFalse((self.instance / "evidence/screenshots").exists())
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_cli_reports_known_passive_failure_without_requiring_block_clearance(self):
        async def mounting():
            await self.page.context.handler(Route())
        self.page.on_read = mounting
        driver = SimpleNamespace(stop=AsyncMock())
        with patch.object(cli, "_observation_page", AsyncMock(return_value=(driver, self.page))), patch.object(cli, "_print"):
            with self.assertRaisesRegex(ValueError, "^observation_tree_business_attempt$"):
                await cli._menu_recon(self.province, SimpleNamespace(command="menu-tree"))
        driver.stop.assert_awaited_once()
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_menu_open_intent_is_fsynced_before_click_and_png_hashes_match_manifest(self):
        self.page.tree["menus"][1]["route_requires_click"] = True
        await self.tree()
        synced_menus = set()
        real_fsync = os.fsync
        def fsync(descriptor):
            real_fsync(descriptor)
            row = self.records()[-1]
            if row["event"] == "menu_open_intent":
                synced_menus.add(row["menu_id"])
        def before(menu):
            row = self.records()[-1]
            self.assertEqual((row["event"], row["menu_id"], row["intent"]), ("menu_open_intent", menu["id"], "即将打开"))
            self.assertTrue(self.page.armed)
            self.assertIn(menu["id"], synced_menus)
            if menu["id"] == "m1":
                self.assertTrue(menu["route_requires_click"])
        self.page.before_click = before
        with patch("os.fsync", side_effect=fsync):
            result = await self.observe()
        self.assertTrue(result["ok"])
        self.assertEqual(self.page.clicked, ["m1", "m2"])
        screenshots = self.records("screenshots")
        self.assertEqual(len(screenshots), 4)
        for record in screenshots:
            payload = (self.instance / record["file"]).read_bytes()
            self.assertEqual(payload, PNG)
            self.assertEqual(record["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(record["viewport"], self.page.viewport_size)
            self.assertEqual(record["displayed_dates"], ["2026-11-19"])
            self.assertEqual(record["filters"][0]["label"], "日期")
        self.assertFalse(self.page.armed)

    async def test_budget_exhaustion_stops_before_the_next_menu(self):
        await self.tree()
        async def opened(menu):
            await self.page.context.handler(Route(Request(body={"station": "某某电厂合成请求值"})))
        self.page.on_open = opened
        result = await self.observe(budget=1)
        self.assertEqual(self.page.clicked, ["m1"])
        self.assertEqual(result["requests"]["business"], 1)
        self.assertEqual(result["menus"][0]["status"], "预算用完")
        self.assertNotIn("某某电厂合成请求值", (self.instance / "evidence/observe.jsonl").read_text())
        self.assertEqual(len(self.records("screenshots")), 2)

    async def test_missing_data_region_records_not_found_without_a_fake_area_screenshot(self):
        await self.tree()
        self.page.survey["data_selector"] = None
        result = await self.observe(menus=("m1",))
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.records("screenshots")), 1)
        self.assertFalse((self.instance / "evidence/screenshots/m1/landing_area.png").exists())
        self.assertTrue(any(row.get("reason") == "未找到数据区" for row in self.records()))

    async def test_lazy_data_region_is_waited_for_without_opening_the_menu_again(self):
        await self.tree()
        original = self.page.evaluate
        reads = 0

        async def evaluate(script, arg=None):
            nonlocal reads
            if "PMOS_OBSERVE_SURVEY" in script:
                reads += 1
                if reads == 1:
                    return {**self.page.survey, "data_selector": None, "tables": []}
            return await original(script, arg)

        self.page.evaluate = evaluate
        result = await self.observe(menus=("m1",))
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(reads, 2)
        self.assertEqual(self.page.clicked, ["m1"])
        self.assertEqual(result["requests"]["business"], 0)
        self.assertEqual(len(self.records("screenshots")), 2)

    async def test_replaced_screenshot_keeps_prior_bytes_at_their_original_sha(self):
        await self.tree()
        first, second = PNG + b"synthetic-first", PNG + b"synthetic-second"
        self.page.screenshot = AsyncMock(return_value=first)
        self.assertTrue((await self.observe(menus=("m1",)))["ok"])
        self.page.screenshot = AsyncMock(return_value=second)
        self.assertTrue((await self.observe(menus=("m1",)))["ok"])
        previous_sha = hashlib.sha256(first).hexdigest()
        version = self.instance / f"evidence/screenshots/versions/{previous_sha}.png"
        self.assertEqual(version.read_bytes(), first)
        records = self.records("screenshots")
        self.assertEqual(len(records), 4)
        for record in records[-2:]:
            self.assertEqual((self.instance / record["file"]).read_bytes(), second)
            self.assertEqual(record["archived_previous_file"], f"evidence/screenshots/versions/{previous_sha}.png")

    async def test_survey_ignores_data_in_a_hidden_iframe(self):
        self.page.survey["data_selector"] = None
        hidden = SimpleNamespace(url=self.page.url, parent_frame=self.page,
                                 frame_element=AsyncMock(return_value=SimpleNamespace(is_visible=AsyncMock(return_value=False))),
                                 evaluate=AsyncMock(return_value={"data_selector": ".stale-table"}))
        self.page.frames.append(hidden)
        gate = SimpleNamespace(closed=True)
        frame, survey = await recon._survey(self.page, self.province.origin, gate=gate, wait_for_lazy=True)
        self.assertIs(frame, self.page)
        self.assertIsNone(survey["data_selector"])
        hidden.evaluate.assert_not_awaited()

    async def test_loading_frame_can_finish_after_the_short_empty_page_wait(self):
        original = self.page.evaluate
        reads = 0

        async def evaluate(script, arg=None):
            nonlocal reads
            if "PMOS_OBSERVE_SURVEY" in script:
                reads += 1
                if reads < 6:
                    return {**self.page.survey, "data_selector": None, "tables": [],
                            "render_state": {"ready_state": "loading"}}
            return await original(script, arg)

        self.page.evaluate = evaluate
        with patch.object(recon.asyncio, "sleep", AsyncMock()):
            frame, survey = await recon._survey(self.page, self.province.origin, wait_for_lazy=True)
        self.assertIs(frame, self.page)
        self.assertEqual(reads, 6)
        self.assertEqual(survey["data_selector"], self.page.survey["data_selector"])
        self.assertEqual(self.page.clicked, [])

    async def test_loading_table_mask_is_waited_for_before_reading_the_row_count(self):
        original = self.page.evaluate
        reads = 0

        async def evaluate(script, arg=None):
            nonlocal reads
            if "PMOS_OBSERVE_SURVEY" in script:
                reads += 1
                if reads < 3:
                    return {**self.page.survey, "tables": [{"loaded_rows": 0}],
                            "render_state": {"ready_state": "interactive", "loading_mask": True}}
            return await original(script, arg)

        self.page.evaluate = evaluate
        with patch.object(recon.asyncio, "sleep", AsyncMock()):
            _, survey = await recon._survey(self.page, self.province.origin, wait_for_lazy=True)
        self.assertEqual(reads, 3)
        self.assertFalse(survey.get("render_state", {}).get("loading_mask", False))

    async def test_heilongjiang_menu_limit_stops_the_batch_without_reopening_or_clearing_a_gate(self):
        await self.tree()
        routes = []

        async def opened(menu):
            for _ in range(11):
                route = Route()
                routes.append(route)
                await self.page.context.handler(route)

        self.page.on_open = opened
        result = await self.observe(budget=20)
        self.assertEqual(self.page.clicked, ["m1"])
        self.assertEqual(result["requests"]["business"], 10)
        self.assertEqual(result["requests"]["blocked"], 1)
        self.assertEqual(result["requests"]["reason"], "observation_budget_exhausted")
        self.assertFalse(result["requests"]["needs_review"])
        self.assertEqual([route.continue_calls for route in routes], [1] * 10 + [0])
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_heilongjiang_menu_limit_does_not_change_other_province_budgets(self):
        self.province.id = "jilin"
        await self.tree()

        async def opened(menu):
            for _ in range(11):
                await self.page.context.handler(Route())

        self.page.on_open = opened
        result = await self.observe(menus=("m1",), budget=20)
        self.assertTrue(result["ok"])
        self.assertEqual(result["requests"]["business"], 11)
        self.assertEqual(result["requests"]["blocked"], 0)

    async def test_login_route_form_captcha_and_rate_text_stop_without_clicking(self):
        cases = [("https://example.invalid/#/outNet", {}, "observation_login_route"),
                 (self.page.url, {"login_form": True}, "observation_login_form"),
                 (self.page.url, {"captcha": True}, "observation_captcha"),
                 (self.page.url, {"frequent": True}, "observation_rate_limited")]
        for index, (url, flags, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                self.instance = self.root / f"instance-{index}"
                self.page.url, self.page.flags = url, flags
                result = await self.tree()
                self.assertFalse(result["ok"])
                self.assertEqual(result["requests"]["reason"], reason)
                self.assertEqual(self.page.clicked, [])
                self.assertEqual(json.loads((self.instance / "state/block.json").read_text())["reason"], reason)

    async def test_menu_resolution_rejects_duplicates_unknown_and_other_origin_routes(self):
        await self.tree()
        for menus in (("m1", "m1"), ("missing",)):
            with self.subTest(menus=menus), self.assertRaises(ValueError):
                await self.observe(menus=menus)
        self.page.tree["menus"][1]["route"] = "https://other.invalid/path"
        result = await self.observe(menus=("m1",))
        self.assertFalse(result["ok"])
        self.assertEqual(self.page.clicked, [])

    async def test_interval_missing_in_province_json_defaults_to_five_seconds(self):
        (self.province.directory / "province.json").write_text('{}')
        self.assertEqual(recon._interval(self.province), 5)
        await self.tree()
        armed = next(row for row in self.records() if row["event"] == "observe_armed")
        self.assertEqual(armed["interval"], 5)
        self.assertEqual(armed["background_paths"], [])
        self.assertEqual(armed["telemetry_paths"], [])

    async def test_extra_background_config_is_effective_and_audited_for_all_three_adapting_provinces(self):
        for province_id in sorted(cli.ADAPTING_PROVINCES | cli.SAMPLING_PROVINCES):
            with self.subTest(province_id=province_id):
                self.province.id = province_id
                self.instance = self.root / province_id
                (self.province.directory / "province.json").write_text(json.dumps({"observe": {
                    "background_paths": ["/additional/background", "/additional/clock"]}}))
                gate = recon._gate(self.page, self.province, 0, passive=True, gate_factory=self.factory)
                async with gate:
                    request = Request("https://example.invalid/additional/background", resource_type="document",
                                      response=Response(payload={"code": 40302}))
                    route = Route(request)
                    await gate.handle(route)
                    self.page.context.emit("response", request.answer)
                    await gate.wait_idle()
                    self.assertEqual((gate.counts["background"], gate.business_seen), (1, 0))
                    self.assertFalse(gate.closed)
                armed = next(row for row in self.records() if row["event"] == "observe_armed")
                self.assertEqual(armed["background_paths"], ["/additional/background", "/additional/clock"])
                self.assertIn("/px-gateway/systemTime/getSystemTime", armed["native_background_paths"])

    async def test_invalid_background_configuration_is_rejected_before_arming(self):
        invalid = [None, [], "bad", {"background_paths": None}, {"background_paths": "/clock"},
                   {"background_paths": {}}, {"background_paths": [None]}, {"background_paths": [True]},
                   {"background_paths": [""]}, {"background_paths": ["clock"]},
                   {"background_paths": ["https://example.invalid/clock"]}, {"background_paths": ["//host/clock"]},
                   {"background_paths": ["/clock?token=synthetic-private"]}, {"background_paths": ["/clock#value"]},
                   {"background_paths": ["/clock\n"]}]
        for observe in invalid:
            with self.subTest(observe=observe):
                (self.province.directory / "province.json").write_text(json.dumps({"observe": observe}))
                with self.assertRaisesRegex(ValueError, "observation_background_paths_invalid"):
                    recon._gate(self.page, self.province, 0, passive=True, gate_factory=self.factory)
                self.assertIsNone(self.page.context.handler)
                self.assertFalse(self.instance.exists())

    async def test_five_existing_provinces_do_not_read_background_configuration(self):
        for province_id in ("anhui", "jibei", "liaoning", "shaanxi", "shanxi"):
            with self.subTest(province_id=province_id):
                self.province.id = province_id
                with patch.object(Path, "read_text", side_effect=AssertionError("old provinces must not read this config")):
                    self.assertEqual(recon._background_paths(self.province), [])
                    self.assertEqual(recon._telemetry_paths(self.province), [])

    async def test_telemetry_configuration_is_effective_and_audited_for_three_adapting_provinces(self):
        for province_id in sorted(cli.ADAPTING_PROVINCES | cli.SAMPLING_PROVINCES):
            with self.subTest(province_id=province_id):
                self.province.id = province_id
                self.instance = self.root / province_id
                (self.province.directory / "province.json").write_text(json.dumps({"observe": {
                    "telemetry_paths": ["/additional/telemetry"]}}))
                gate = recon._gate(self.page, self.province, 0, passive=True, gate_factory=self.factory)
                async with gate:
                    request = Request("https://example.invalid/additional/telemetry", resource_type="document")
                    route = Route(request)
                    await gate.handle(route)
                    self.assertEqual((gate.counts["telemetry"], gate.business_seen, route.continue_calls), (1, 0, 0))
                    self.assertTrue(route.aborted.is_set())
                    self.assertFalse(gate.closed)
                armed = next(row for row in self.records() if row["event"] == "observe_armed")
                self.assertEqual(armed["telemetry_paths"], ["/additional/telemetry"])
                self.assertEqual(armed["native_telemetry_paths"], ["/px-gateway/exception/sendError"])

    async def test_invalid_telemetry_configuration_is_rejected_before_arming(self):
        invalid = [None, "/report", {}, [None], [True], [""], ["report"], ["https://example.invalid/report"],
                   ["//host/report"], ["/report?token=synthetic-private"], ["/report#detail"], ["/report\n"], ["/report\\part"]]
        for paths in invalid:
            with self.subTest(paths=paths):
                (self.province.directory / "province.json").write_text(json.dumps({"observe": {"telemetry_paths": paths}}))
                with self.assertRaisesRegex(ValueError, "observation_telemetry_paths_invalid"):
                    recon._gate(self.page, self.province, 0, passive=True, gate_factory=self.factory)
                self.assertIsNone(self.page.context.handler)
                self.assertFalse(self.instance.exists())

    async def test_dropdown_inspection_never_clicks_options_or_constructs_a_data_request(self):
        from pmos.browser.inspection import SURVEY_JS, TREE_JS
        for script in (SURVEY_JS, TREE_JS):
            self.assertNotIn("fetch(", script)
            self.assertNotIn(".click(", script)
            self.assertNotIn("XMLHttpRequest", script)
        await self.tree()
        self.page.survey["filters"] = [{"label": "合成主体", "option_state": "需交互加载", "options": []}]
        result = await self.observe(menus=("m1",))
        self.assertEqual(result["requests"]["business"], 0)
        self.assertEqual(result["menus"][0]["filters"][0]["option_state"], "需交互加载")
