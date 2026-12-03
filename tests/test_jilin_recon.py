"""Jilin portal tree and snapshot regressions, using synthetic browser objects only."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import recon
from observation_helpers import Clock, Page, Request, Response
from pmos.browser.transport import ObserveGate


class JilinRecon(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "province.json").write_text('{"policy":{"response_interval_seconds":0.2}}')
        self.province = SimpleNamespace(id="jilin", origin="https://example.invalid", directory=self.root,
                                        browser={}, policy=SimpleNamespace(request_timeout_seconds=1),
                                        instance=lambda: self.root / "instance")
        self.page, self.clock = Page(), Clock()

    def factory(self, *args, **kwargs):
        return ObserveGate(*args, **kwargs, clock=self.clock, sleep=self.clock.sleep)

    async def test_element_tree_locator_metadata_survives_cached_projection(self):
        self.page.tree["menus"] = [{"id": "element-tree:0:synthetic-menu", "route": "/loaded-report",
                                    "path": ["信息披露", "合成指标"], "source": "loaded_element_tree",
                                    "tree_index": 0, "route_requires_click": True}]
        with patch.object(recon, "_settle", AsyncMock()):
            result = await recon.menu_tree(self.page, self.province, gate_factory=self.factory)
        self.assertTrue(result["ok"])
        entry = json.loads((self.province.instance() / "evidence/menu_tree.json").read_text())["menus"][0]
        self.assertEqual((entry["source"], entry["tree_index"], entry["route_requires_click"]),
                         ("loaded_element_tree", 0, True))
        self.assertEqual(result["requests"]["business"], 0)

    async def test_visible_data_snapshot_is_hashed_and_retained_in_instance(self):
        self.page.survey["tables"] = [{"headers": ["合成列"], "rows": [["合成值"]], "displayed_rows": 1}]
        with patch.object(recon, "_settle", AsyncMock()), patch.object(recon, "_jilin_ready", AsyncMock(return_value=True)):
            self.assertTrue((await recon.menu_tree(self.page, self.province, gate_factory=self.factory))["ok"])
            result = await recon.menu_observe(self.page, self.province, ["m1"], 10, gate_factory=self.factory)
        self.assertTrue(result["ok"])
        log = [json.loads(line) for line in (self.province.instance() / "evidence/observe.jsonl").read_text().splitlines()]
        record = next(row for row in log if row["event"] == "data_snapshot")
        raw = (self.province.instance() / record["file"]).read_bytes()
        import hashlib
        self.assertEqual(hashlib.sha256(raw).hexdigest(), record["sha256"])
        self.assertEqual(json.loads(raw)["tables"][0]["rows"], [["合成值"]])
        self.assertTrue(record["settled"])

    async def test_received_business_bytes_are_archived_without_sending_or_auth_snapshots(self):
        gate = self.factory(self.page, self.province.origin, self.province.instance(), max_business_requests=10)
        async with gate:
            listener, tasks = recon._jilin_response_snapshots(self.page, self.province, gate)
            try:
                response = Response(payload={"status": 500, "data": None})
                Request(response=response)
                response.url = "https://example.invalid/configuration"
                listener(response)
                import asyncio
                await asyncio.gather(*tasks)
            finally:
                self.page.context.remove_listener("response", listener)
        rows = [json.loads(line) for line in (self.province.instance() / "evidence/observe.jsonl").read_text().splitlines()]
        record = next(row for row in rows if row["event"] == "business_snapshot")
        self.assertEqual(record["business_status"], "500")
        self.assertEqual((self.province.instance() / record["file"]).read_bytes(), response.payload)
        self.assertEqual(gate.counts["business"], 0)

    async def test_unsettled_shell_is_not_saved_as_a_result_screenshot(self):
        with patch.object(recon, "_settle", AsyncMock()), patch.object(recon, "_jilin_ready", AsyncMock(return_value=False)):
            self.assertTrue((await recon.menu_tree(self.page, self.province, gate_factory=self.factory))["ok"])
            result = await recon.menu_observe(self.page, self.province, ["m1"], 10, gate_factory=self.factory)
        self.assertEqual(result["menus"][0]["status"], "结果未就绪")
        self.assertEqual(result["menus"][0]["screenshots"], [])
        self.assertEqual(self.page.screenshots, [])

    async def test_stable_shell_waits_for_delayed_result_and_ignores_hidden_frames(self):
        ticks = 0
        states = []
        async def advance(delay):
            nonlocal ticks
            ticks += 1
        original_evaluate = self.page.evaluate
        async def evaluate(script, argument=None):
            if "PMOS_OBSERVE_READY" in script:
                present = ticks >= 6
                states.append(present)
                return {"ready": True, "busy": False, "result_present": present, "result_rows": int(present)}
            return await original_evaluate(script, argument)
        self.page.evaluate = evaluate
        hidden = SimpleNamespace(url=self.province.origin + "/hidden", frame_element=AsyncMock(
            return_value=SimpleNamespace(is_visible=AsyncMock(return_value=False))), evaluate=AsyncMock())
        self.page.frames.append(hidden)
        gate = SimpleNamespace(timeout=20, closed=False)
        with patch.object(recon, "_settle", AsyncMock()), patch.object(recon, "_alarm", AsyncMock()), \
                patch.object(recon.asyncio, "sleep", advance), patch.object(recon.time, "monotonic", side_effect=lambda: ticks * .5):
            self.assertTrue(await recon._jilin_ready(self.page, self.province, gate))
        self.assertGreaterEqual(ticks, 9)
        self.assertEqual(states[:5], [False] * 5)
        hidden.evaluate.assert_not_awaited()

    async def test_removed_iframe_is_ignored_but_live_frame_read_failure_still_raises(self):
        removed = SimpleNamespace(url=self.province.origin + "/old", frame_element=AsyncMock(
            side_effect=RuntimeError("synthetic frame disappeared")), is_detached=lambda: True)
        self.page.frames.append(removed)
        self.assertEqual(await recon._visible_frames(self.page, self.province.origin), [self.page])
        await recon._alarm(self.page, self.province, SimpleNamespace(stop=lambda reason: self.fail(reason)))
        removed.is_detached = lambda: False
        with self.assertRaisesRegex(RuntimeError, "synthetic frame disappeared"):
            await recon._visible_frames(self.page, self.province.origin)
