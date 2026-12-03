"""A query or export report the Anhui work page shows itself (no iframe) chooses its menu leaf before its form.

2026-11-27 probe: 省系统负荷预测, 分省可再生能源发电能力预测, 省内电力平衡裕度, 可再生能源富余程度 and the
inter-provincial 输变电设备检修计划 render in the 综合查询 page's main frame. ensure_frame finds that frame at once
and clicks no menu, so PageTransport._ui chooses the leaf (and waits for its banner) before filling the date.
"""
import unittest

from pmos.faults import Fault


class MainPageQuery(unittest.IsolatedAsyncioTestCase):
    """A query or export report shown by the work page itself chooses its leaf before the form is used."""

    def transport(self, frame, page):
        from pmos.browser.transport import PageTransport
        transport = PageTransport.__new__(PageTransport)
        transport.page, transport.timeout = page, 1
        return transport

    async def run_ui(self, main_frame_report):
        from unittest.mock import AsyncMock, patch
        from pmos.browser import ui

        class Page:
            def on(self, event, fn):
                pass

            def remove_listener(self, event, fn):
                pass
        page = Page()
        page.main_frame = object()
        frame = page.main_frame if main_frame_report else object()
        calls = []

        async def select_menu(*args, **kwargs):
            calls.append("menu")

        async def confirm(*args):
            calls.append("title")

        async def fill(*args):
            calls.append("fill")
            raise Fault("stop_here", "local")
        request = {"transport": "ui", "action": "query", "frame": "x", "menu": ["现货市场", "省间现货市场", "省系统负荷预测"],
                   "fields": [{"kind": "date", "placeholder": "选择日期", "value": "2026-11-26"}]}
        with patch.object(ui, "bring_forward", AsyncMock()), patch.object(ui, "ensure_frame", AsyncMock(return_value=frame)), \
                patch.object(ui, "select_menu", select_menu), patch.object(ui, "confirm_main_page_report", confirm), \
                patch.object(ui, "settled", AsyncMock()), patch.object(ui, "fill", fill):
            with self.assertRaises(Fault):
                await self.transport(frame, page)._ui(request)
        return calls

    async def test_the_work_page_report_opens_its_leaf_first(self):
        self.assertEqual(await self.run_ui(True), ["menu", "title", "fill"])

    async def test_an_iframe_report_is_opened_by_ensure_frame_only(self):
        self.assertEqual(await self.run_ui(False), ["fill"])


class NewSpecs(unittest.TestCase):
    """The specs written from the 11-27 probe build the request the page itself sends."""

    def test_query_pages(self):
        from pmos.province import Province
        specs = Province.load("anhui").datasets()
        expected = {
            "province_system_load_forecast": ("#/pxf-settlement-outnetpub/columnHomeLeftMenuNew", "选择日期",
                                              "/px-settlement-infpubquery/tableCurve/queryBranchDispatchCurveData", "data"),
            "provincial_renewable_forecast": ("#/pxf-settlement-outnetpub/columnHomeLeftMenuNew", "选择日期",
                                              "/px-settlement-infpubquery/tableCurve/queryBranchDispatchCurveData", "data"),
            "province_power_balance": ("#/pxf-settlement-outnetpub/columnHomeLeftMenuNew", "请选择日期",
                                       "/px-settlement-infpubquery/dynamicTable/dynamicTableQueryData", "data.objectList.list"),
            "renewable_surplus": ("#/pxf-settlement-outnetpub/columnHomeLeftMenuNew", "请选择日期",
                                  "/px-settlement-infpubquery/dynamicTable/dynamicTableQueryData", "data.objectList.list"),
            "transmission_maintenance_plan": ("#/pxf-settlement-outnetpub/columnHomeLeftMenuNew", "请选择日期",
                                              "/px-settlement-infpubquery/dynamicTable/dynamicTableQueryData",
                                              "data.objectList.list"),
            "renewables_output_forecast_weekly": ("infoCode=XNYZCLYCZ", "选择日期",
                                                  "/px-contract-extranet-daypart/queryPlatform/execute", "data"),
        }
        for name, (frame, placeholder, path, field) in expected.items():
            spec = specs[name]
            request = spec.build("2026-11-26")
            self.assertEqual((request["transport"], request["action"], request["frame"], request["path"]),
                             ("ui", "query", frame, path), name)
            self.assertEqual(request["fields"], [{"kind": "date", "placeholder": placeholder, "value": "2026-11-26"}], name)
            self.assertEqual(spec.response, {"kind": "json", "data_field": field}, name)
            self.assertEqual(spec.status, "candidate", name)

    def test_annual_generation_maintenance_plan_is_a_work_page_list(self):
        from pmos.province import Province
        spec = Province.load("anhui").datasets()["publication_238143e14e491826"]
        self.assertEqual(spec.request["menu"][-1], "年度发电设备检修计划")
        self.assertEqual(spec.request["frame"], "#/pxf-settlement-outnetpub/columnHomeLeftMenuNew")
        self.assertEqual(spec.documents["download"]["menu"], spec.request["menu"])


class IntradayChannelCapacity(unittest.TestCase):
    def test_both_dates_then_the_first_option_of_each_dropdown(self):
        from pmos.province import Province
        spec = Province.load("anhui").datasets()["publication_16755ddfdcd3ca05"]
        request = spec.build("2026-11-25")
        self.assertEqual((request["transport"], request["action"], request["frame"], request["path"]),
                         ("ui", "query", "spotGoods/RNTDKYRL", "/px-contract-extranet-daypart/queryPlatform/execute"))
        self.assertEqual([(f["placeholder"], f["value"]) for f in request["fields"][:2]],
                         [("请选择日期", "2026-11-25"), ("请选择交易日期", "2026-11-25")])
        self.assertEqual([f["placeholder"] for f in request["fields"][2:]], ["请选择方案号", "请选择通道名称", "请选择数据类型"])
        self.assertTrue(all(f["kind"] == "select" and f["any_listed"] for f in request["fields"][2:]))


class OnlyAnswersToOurQuery(unittest.IsolatedAsyncioTestCase):
    """2026-11-27 first watch round: 平衡裕度 for 11-28 kept 11-26's day and 输变电设备检修计划 another report's table.

    Opening a work-page report (or setting its date) makes the page query by itself; three reports share the
    encrypted dynamicTable path. A late answer to such an earlier request must not be taken for our 查询's.
    """

    async def _query(self, **extra):
        """One 查询 on a fake work page: the report's opening request answers late, after ours was sent."""
        from unittest.mock import AsyncMock, patch
        from pmos.browser import transport as transport_module, ui
        from pmos.browser.transport import PageTransport

        class Request:
            def __init__(self, frame):
                self.frame, self.url, self.resource_type, self.post_data_json = frame, "https://h/px/q", "xhr", None

        class Answer:
            def __init__(self, req, body):
                self.request, self._body, self.status, self.headers = req, body, 200, {"content-type": "application/json"}

            async def body(self):
                return self._body

        class Page:
            def __init__(self):
                self.listeners, self.main_frame = {}, object()

            def on(self, event, fn):
                self.listeners.setdefault(event, []).append(fn)

            def remove_listener(self, event, fn):
                self.listeners[event].remove(fn)

            def emit(self, event, value):
                for fn in list(self.listeners.get(event, [])):
                    fn(value)

        page = Page()
        frame = page.main_frame
        stale = Request(frame)

        async def open_menu(*args, **kwargs):
            page.emit("request", stale)          # the page's own query when the report opens

        class Button:
            async def click(self):
                page.emit("response", Answer(stale, b'{"status": 0, "data": "old day"}'))
                ours = Request(frame)
                page.emit("request", ours)
                page.emit("response", Answer(ours, b'{"status": 0, "data": "our day"}'))

        waits = []
        real_expect = transport_module._Expect

        def expect(page_, event, *args, timeout, **kwargs):
            waits.append((event, timeout))
            return real_expect(page_, event, *args, timeout=timeout, **kwargs)

        transport = PageTransport.__new__(PageTransport)
        transport.page, transport.timeout = page, 5
        request = {"transport": "ui", "action": "query", "frame": "x", "menu": ["现货市场", "省间现货市场", "省内电力平衡裕度"],
                   "path": "/px/q", "fields": [], **extra}
        with patch.object(ui, "bring_forward", AsyncMock()), patch.object(ui, "ensure_frame", AsyncMock(return_value=frame)), \
                patch.object(ui, "select_menu", open_menu), patch.object(ui, "confirm_main_page_report", AsyncMock()), \
                patch.object(ui, "settled", AsyncMock()), patch.object(ui, "button", AsyncMock(return_value=Button())), \
                patch.object(transport_module, "_Expect", expect), \
                patch.object(transport_module, "PRE_QUERY_QUIET_SECONDS", 0.01), \
                patch.object(transport_module, "PRE_QUERY_QUIET_LIMIT", 0.2):
            response = await transport._ui(request)
        self.assertEqual(page.listeners.get("request"), [])
        self.assertEqual(page.listeners.get("response"), [])
        return response, waits

    async def test_a_late_answer_to_an_earlier_request_is_ignored(self):
        response, waits = await self._query()
        self.assertEqual(response.body, b'{"status": 0, "data": "our day"}')
        self.assertEqual(waits, [("response", 5000)])

    async def test_a_slow_report_waits_as_long_as_its_spec_says(self):
        """1日前通道可用容量 answered its 查询 after 32 s on 2026-11-27; its spec asks for 90."""
        response, waits = await self._query(timeout=90)
        self.assertEqual(response.body, b'{"status": 0, "data": "our day"}')
        self.assertEqual(waits, [("response", 90000)])
        _response, waits = await self._query(timeout=1)     # never shorter than the policy's
        self.assertEqual(waits, [("response", 5000)])


class ExportOnlyWithData(unittest.IsolatedAsyncioTestCase):
    """2.75 (Anhui 申报总调频容量及均价, 2026-11-27): asked for 11-28 the page answered an empty list and cleared the
    row of its own default day 11-27 within 0.6 s; exporting meanwhile (2.72) gave 11-27's row under the date 11-28.
    With no answer carrying data nothing is exported and the look is empty."""

    async def _export(self, answer_body: bytes, file: bool):
        from unittest.mock import AsyncMock, patch
        from pmos.browser import transport as transport_module, ui
        from pmos.browser.transport import PageTransport
        from pmos.validate import Response

        class Request:
            def __init__(self, frame):
                self.frame, self.url, self.resource_type, self.post_data_json = frame, "https://h/px/e", "xhr", None

        class Answer:
            def __init__(self, req, body):
                self.request, self._body, self.status, self.headers = req, body, 200, {"content-type": "application/json"}

            async def body(self):
                return self._body

        class Page:
            def __init__(self):
                self.listeners, self.main_frame = {}, object()

            def on(self, event, fn):
                self.listeners.setdefault(event, []).append(fn)

            def remove_listener(self, event, fn):
                self.listeners[event].remove(fn)

            def emit(self, event, value):
                for fn in list(self.listeners.get(event, [])):
                    fn(value)

        page, frame = Page(), object()

        class Query:
            async def click(self):
                ours = Request(frame)
                page.emit("request", ours)
                page.emit("response", Answer(ours, answer_body))

        class Export:
            async def click(self):
                if file:
                    page.emit("download", "the file")

        async def button(_frame, name):
            return Query() if name == "查询" else Export()

        waits = []
        real_expect = transport_module._Expect

        def expect(page_, event, *args, timeout, **kwargs):
            waits.append((event, timeout))
            return real_expect(page_, event, *args, timeout=timeout, **kwargs)

        transport = PageTransport.__new__(PageTransport)
        transport.page, transport.timeout = page, 5
        transport._downloaded = AsyncMock(return_value=Response(200, "application/vnd.ms-excel", b"PK"))
        request = {"transport": "ui", "action": "export", "frame": "infoCode=x", "fields": []}
        with patch.object(ui, "bring_forward", AsyncMock()), patch.object(ui, "ensure_frame", AsyncMock(return_value=frame)), \
                patch.object(ui, "settled", AsyncMock()), patch.object(ui, "button", button), \
                patch.object(transport_module, "_settle_answers", AsyncMock()), \
                patch.object(transport_module, "_Expect", expect), \
                patch.object(transport_module, "PRE_QUERY_QUIET_SECONDS", 0.01), \
                patch.object(transport_module, "PRE_QUERY_QUIET_LIMIT", 0.2):
            try:
                return await transport._ui(request), waits
            finally:
                self.assertEqual(page.listeners.get("request"), [])
                self.assertEqual(page.listeners.get("response"), [])

    async def test_no_data_is_empty_and_nothing_is_exported(self):
        from pmos.validate import EMPTY_QUERY_TYPE
        response, waits = await self._export(b'{"status": 0, "data": null}', file=True)
        self.assertEqual(response.media_type, EMPTY_QUERY_TYPE)       # the page's leftover file is not taken
        self.assertNotIn("download", [event for event, _ in waits])

    async def test_data_gives_the_file(self):
        response, waits = await self._export(b'{"status": 0, "data": [{"v": 1}]}', file=True)
        self.assertEqual(response.body, b"PK")
        self.assertEqual(waits[-1], ("download", 5000))

    async def test_data_but_no_file_is_still_a_failure(self):
        from pmos.faults import Fault
        with self.assertRaises(Fault) as caught:
            await self._export(b'{"status": 0, "data": [{"v": 1}]}', file=False)
        self.assertEqual(caught.exception.code, "network_error")


class DayAheadChannelCapacity(unittest.TestCase):
    def test_both_dates_the_old_collectors_channel_and_a_long_wait(self):
        from pmos.province import Province
        spec = Province.load("anhui").datasets()["publication_4b6d8abc7b87bf0e"]
        request = spec.build("2026-11-26")
        self.assertEqual((request["transport"], request["action"], request["frame"], request["path"], request["timeout"]),
                         ("ui", "query", "spotGoods/RQTDKYRL", "/px-contract-extranet-daypart/queryPlatform/execute", 90))
        self.assertEqual([(f["placeholder"], f["value"]) for f in request["fields"]],
                         [("请选择日期", "2026-11-26"), ("请选择交易日期", "2026-11-26"),
                          ("请选择通道名称", "苏沪交流"), ("请选择数据类型", "正向可用")])
        self.assertEqual(spec.status, "candidate")


class UniformSettlementPriceForms(unittest.TestCase):
    """2026-11-27 11:42: the day-ahead form has 日期 and 数据类型 only, the real-time one 日期 only (the watch's
    form_field_changed on every look since 11-16)."""

    def test_only_the_fields_the_forms_still_have(self):
        from pmos.province import Province
        specs = Province.load("anhui").datasets()
        day_ahead = specs["day_ahead_uniform_settlement_price"].build("2026-11-26")["fields"]
        self.assertEqual([(f["kind"], f.get("label") or f.get("placeholder"), f["value"]) for f in day_ahead],
                         [("date", "选择日期", "2026-11-26"), ("select", "数据类型", "电价")])
        real_time = specs["real_time_uniform_settlement_price"].build("2026-11-26")["fields"]
        self.assertEqual([(f["kind"], f.get("placeholder"), f["value"]) for f in real_time],
                         [("date", "选择日期", "2026-11-26")])
