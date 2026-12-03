"""Synthetic browser and gate fixtures for retaining an exact Jilin query view."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from pmos.browser.jilin_navigation import COMPREHENSIVE, JilinNavigation, LOAD_CATEGORIES_JS, PORTAL, SNAPSHOT_RESIZE_JS
from pmos.faults import Fault


class JilinNavigationPaginationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.origin = "https://fixture.example"
        self.report = "/fixture/#/report"
        self.frame = SimpleNamespace(url=self.origin + self.report, evaluate=AsyncMock(return_value=True))
        self.page = SimpleNamespace(url=self.origin + PORTAL,
                                    evaluate=AsyncMock(return_value={"count": 1, "selected": True}))
        state = SimpleNamespace(control=Mock(return_value={}))
        self.gate = SimpleNamespace(user_stop=asyncio.Event(), closed=False, refusal=None,
                                    engine=SimpleNamespace(state=state), record=Mock(),
                                    business_seen=0, inflight=0, target=None, target_sent=False, operation=None)
        self.gate.expect = Mock(side_effect=lambda frame, request: setattr(self.gate, "operation", (frame, request)))
        province = SimpleNamespace(origin=self.origin, policy=SimpleNamespace(request_timeout_seconds=2))
        self.navigation = JilinNavigation(self.page, province, self.gate)
        self.navigation._frame = AsyncMock(return_value=self.frame)
        alarm = patch("pmos.browser.jilin_navigation._alarm", new_callable=AsyncMock)
        self.alarm = alarm.start()
        self.addCleanup(alarm.stop)

        async def invoke(request):
            self.navigation._prepared_frame = self.frame
            self.gate.expect(self.frame, request)

        self.native = SimpleNamespace(invoke=AsyncMock(side_effect=invoke), scripts={"jilin_bind_query": "fixture"})

    def request(self, page, *, period="2026-01-01", size=200, identity=b"scope-a"):
        args = {"periodKind": "day", "dateInputCount": 1, "preparePeriod": period, "preparePageSize": size}
        return {"_jilin_page_identity": identity, "_pmos_attempt": 100 + page, "transport": "component",
                "call": "__pmosJilinQuery", "args": [period, page, size], "frame": self.report,
                "_jilin_navigation": {"binding": args, "paginated": True, "entry": PORTAL,
                                      "dataset": "JL-FIXTURE", "path": ["Fixture report"]},
                "prepare": [{"script": "jilin_bind_query", "args": args}]}

    async def confirm(self, request):
        self.gate.operation = None
        await self.navigation.invoke(self.native, request)
        self.navigation.page_verified(request)

    async def test_inventory_selection_timeout_reads_menu_diagnostics_without_retry(self):
        request = {**self.request(1), "_jilin_filter_inventory": True}
        plan = request["_jilin_navigation"]
        self.navigation._selected = AsyncMock(return_value=False)
        self.navigation._diagnose_menu = AsyncMock()

        async def wait(probe, reason):
            self.assertIsNone(await probe())
            raise Fault(reason, "local", unsent=True)

        self.navigation._wait = wait
        with self.assertRaisesRegex(Fault, "jilin_report_view_not_ready"):
            await self.navigation._ready_frame(request, plan)
        self.navigation._diagnose_menu.assert_awaited_once_with(plan)
        self.navigation._selected.assert_awaited_once()

    async def test_inventory_reuses_only_an_exact_unselected_publication_leaf(self):
        for target, force_cold in (({"count": 1, "selected": False}, False),
                                   ({"count": 1, "selected": True}, True),
                                   ({"count": 0}, True)):
            with self.subTest(target=target):
                request = {**self.request(1), "_jilin_filter_inventory": True, "_jilin_cold_menu_retry": True}
                plan = request["_jilin_navigation"]
                plan["entry"] = COMPREHENSIVE
                plan["binding"]["component"] = "operationOrganizationQuery"
                self.page.url = self.origin + COMPREHENSIVE
                self.page.is_closed = Mock(return_value=False)
                self.navigation._menu = AsyncMock(return_value=target)
                self.navigation._enter = AsyncMock()
                self.navigation._section = AsyncMock()
                self.navigation._selected = AsyncMock(side_effect=[False, True])
                self.navigation._leaf = AsyncMock()
                self.navigation._ready_frame = AsyncMock(return_value=(self.frame, {}))
                self.gate.navigation = Mock(return_value=nullcontext())
                self.assertIs(await self.navigation.ensure_frame(request), self.frame)
                if force_cold:
                    self.navigation._enter.assert_awaited_once_with(request, plan, cold=True)
                    self.navigation._section.assert_awaited_once_with(request, plan, force=True)
                else:
                    self.navigation._enter.assert_not_awaited()
                    self.navigation._section.assert_awaited_once_with(request, plan)
                self.navigation._leaf.assert_awaited_once_with(plan)
                self.navigation._ready_frame.assert_awaited_once()

    async def test_cold_directory_waits_for_header_and_invokes_native_load_once(self):
        self.navigation._menu = AsyncMock(return_value={"count": 1})
        self.navigation._menu.side_effect = [{"count": 0}, *[{"count": 1}] * 4]
        self.gate.navigation = Mock(return_value=nullcontext())
        self.gate.wait_idle = AsyncMock()
        locator = SimpleNamespace(count=AsyncMock(side_effect=[0, 0, 0, 0, 1, 1]),
                                  is_visible=AsyncMock(return_value=True), click=AsyncMock())
        self.page.get_by_role = Mock(return_value=locator)
        self.page.evaluate.side_effect = [False, True]
        plan = {"dataset": "JL-FIXTURE", "section": "市场运营", "path": ["市场运营", "结算信息", "合成日表"]}

        with patch("pmos.browser.jilin_navigation.asyncio.sleep", new_callable=AsyncMock):
            await self.navigation._section({}, plan)

        self.assertEqual(self.page.evaluate.await_args_list, [call(LOAD_CATEGORIES_JS)] * 2)
        locator.click.assert_awaited_once()
        self.assertEqual([entry.args[0] for entry in self.gate.record.call_args_list], [
            "jilin_comprehensive_directory_prepare", "jilin_comprehensive_directory_load_started",
            "jilin_comprehensive_section_click", "jilin_comprehensive_section_tree_ready",
        ])

    async def test_category_waits_for_startup_and_ignores_a_transient_root(self):
        steps = []
        self.gate.navigation = Mock(return_value=nullcontext())

        async def wait_idle():
            steps.append("idle")

        async def click(**_kwargs):
            self.assertEqual(steps, ["idle"])
            steps.append("click")

        self.gate.wait_idle = AsyncMock(side_effect=wait_idle)
        locator = SimpleNamespace(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True),
                                  click=AsyncMock(side_effect=click))
        self.page.get_by_role = Mock(return_value=locator)
        transient = {"count": 1, "id": "transient"}
        settled = {"count": 1, "id": "settled"}
        self.navigation._menu = AsyncMock(side_effect=[transient, {"count": 0}, *[settled] * 4])
        self.navigation._diagnose_menu = AsyncMock(return_value={"section_selected": True})
        plan = {"dataset": "JL594", "section": "成员信息", "path": ["成员信息", "合成成员表"]}

        with patch("pmos.browser.jilin_navigation.asyncio.sleep", new_callable=AsyncMock):
            await self.navigation._section({}, plan, force=True)

        locator.click.assert_awaited_once()
        self.assertEqual(self.navigation._menu.await_count, 6)
        self.gate.record.assert_called_with("jilin_comprehensive_section_tree_ready", category="成员信息",
                                          section_selected=True)

    async def test_snapshot_resize_arms_only_after_native_option_preflight(self):
        self.page.main_frame = self.frame
        self.frame.url = self.origin + COMPREHENSIVE
        self.navigation._leaf = AsyncMock()
        self.navigation._menu = AsyncMock(return_value={"count": 1, "selected": True, "id": "fixture-leaf"})
        self.gate.wait_idle = AsyncMock()
        self.gate.expect_comprehensive_leaf = Mock(return_value="fixture-click")
        self.gate.note_comprehensive_leaf_click_result = Mock()
        plan = {"path": ["Fixture report"], "binding": {"component": "operationOrganizationQuery"}}
        request = {"_jilin_snapshot_resize": 50}
        observed = []

        async def evaluate(script, args):
            self.assertEqual(script, SNAPSHOT_RESIZE_JS)
            self.assertEqual(args["size"], 50)
            observed.append(args["emit"])
            self.assertEqual(self.gate.expect_comprehensive_leaf.call_count, int(args["emit"]))
            return True

        self.frame.evaluate.side_effect = evaluate
        await self.navigation._snapshot_resize(plan, request)
        self.assertEqual(observed, [False, True])
        self.gate.expect_comprehensive_leaf.assert_called_once_with(self.frame, request, "fixture-leaf")
        self.gate.note_comprehensive_leaf_click_result.assert_called_once_with(True)

    def test_committed_multiselect_can_hide_its_placeholder_but_still_requires_one_exact_value(self):
        expected = {"position": 1, "label": "合成类型", "kind": "element", "placeholder": "请选择",
                    "pagination": False, "disabled": False, "multiple": True, "modelBound": True, "nativeValue": []}
        current = {**expected, "placeholder": "", "nativeValue": ["fixture"]}
        match = self.navigation._matching_filters
        self.assertEqual(match([current], expected), [])
        self.assertEqual(match([current], expected, committed=True), [current])
        self.assertEqual(match([{**current, "label": "其他"}], expected, committed=True), [])
        self.assertTrue(self.navigation._filter_value_matches(current, {"value": "fixture"}))
        self.assertFalse(self.navigation._filter_value_matches({**current, "nativeValue": ["fixture", "other"]},
                                                               {"value": "fixture"}))

    async def test_only_first_page_repeats_full_prepare_for_a_contiguous_query(self):
        await self.confirm(self.request(1))
        await self.confirm(self.request(2))
        await self.confirm(self.request(3))

        self.native.invoke.assert_awaited_once()
        first = self.native.invoke.call_args.args[0]["prepare"][0]["args"]["paginationSession"]
        continued = [call.args[1]["paginationNext"] for call in self.frame.evaluate.await_args_list]
        self.assertEqual([args["page"] for args in continued], [2, 3])
        self.assertEqual({args["token"] for args in continued}, {first["token"]})
        self.assertEqual([call.kwargs["page_mode"] for call in self.gate.record.call_args_list],
                         ["prepare", "next", "next"])
        self.assertEqual([call.kwargs["operation_attempt_id"] for call in self.gate.record.call_args_list], [101, 102, 103])
        self.assertEqual(self.alarm.await_count, 2)

    async def test_only_a_verified_exact_previous_page_can_continue(self):
        cases = ({"page": 3}, {"page": 2, "period": "2026-01-02"}, {"page": 2, "size": 50},
                 {"page": 2, "identity": b"scope-b"}, {"page": 2, "verify": False},
                 {"page": 2, "attempt": 91}, {"page": 2, "recheck": 9})
        for case in cases:
            with self.subTest(case=case):
                self.navigation.forget_page()
                count = self.native.invoke.await_count
                previous = self.request(1)
                await self.navigation.invoke(self.native, previous)
                if case.get("verify", True):
                    self.navigation.page_verified({**previous, "_pmos_attempt": case.get("attempt", 101)})
                current = self.request(case["page"], **{k: v for k, v in case.items() if k in ("period", "size", "identity")})
                if "recheck" in case:
                    current["_pmos_sampling_recheck"] = case["recheck"]
                await self.navigation.invoke(self.native, current)
                self.assertEqual(self.native.invoke.await_count - count, 2)
        self.frame.evaluate.assert_not_awaited()

    async def test_quiet_context_miss_reprepares_once_but_a_request_precludes_fallback(self):
        await self.confirm(self.request(1))
        self.frame.evaluate.return_value = False
        await self.confirm(self.request(2))
        self.assertEqual(self.native.invoke.await_count, 2)
        first, second = [call.args[0]["prepare"][0]["args"]["paginationSession"]["token"]
                         for call in self.native.invoke.await_args_list]
        self.assertNotEqual(first, second)

        async def found_traffic(script, args):
            self.gate.business_seen += 1
            self.gate.target_sent = True
            return False

        self.frame.evaluate.side_effect = found_traffic
        with self.assertRaisesRegex(Fault, "jilin_native_page_context_unclear") as failure:
            await self.navigation.invoke(self.native, self.request(3))
        self.assertFalse(failure.exception.unsent)
        self.assertEqual(self.native.invoke.await_count, 2)

    async def test_frame_replacement_requires_full_prepare(self):
        await self.confirm(self.request(1))
        self.navigation._frame.return_value = SimpleNamespace(url=self.frame.url, evaluate=AsyncMock())
        await self.confirm(self.request(2))
        self.frame.evaluate.assert_not_awaited()
        self.assertEqual(self.native.invoke.await_count, 2)

    async def test_same_frame_and_url_cannot_continue_after_menu_selection_changed(self):
        await self.confirm(self.request(1))
        self.page.evaluate.return_value = {"count": 1, "selected": False}
        await self.confirm(self.request(2))
        self.frame.evaluate.assert_not_awaited()
        self.assertEqual(self.native.invoke.await_count, 2)

    async def test_error_after_binding_preserves_unknown_and_does_not_try_again(self):
        await self.confirm(self.request(1))
        self.frame.evaluate.side_effect = RuntimeError("Evaluation context destroyed")
        request = self.request(2)
        with self.assertRaisesRegex(Fault, "jilin_native_page_action_unclear") as failure:
            await self.navigation.invoke(self.native, request)
        self.assertEqual(failure.exception.category, "network")
        self.assertIs(self.gate.operation[1], request)
        self.native.invoke.assert_awaited_once()

    async def test_stop_is_checked_before_selecting_the_cached_pager(self):
        await self.confirm(self.request(1))
        self.gate.user_stop.set()
        with self.assertRaisesRegex(Fault, "stop_all_requested") as failure:
            await self.navigation.invoke(self.native, self.request(2))
        self.assertTrue(failure.exception.unsent)
        self.frame.evaluate.assert_not_awaited()
