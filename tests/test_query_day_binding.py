"""A work-page 查询 is bound to the day it asked for (Anhui, 2026-11-27 12:07 probe).

About a second after 省系统负荷预测 or 可再生能源富余程度 opens, the page queries its default day itself, on the
same path as our 查询. Sent after our click, that answer was taken for ours (the watch kept 11-27's curve for
11-25), and an export could carry the default day's rows (申报总调频容量及均价: 11-28 files with 11-27's row).
"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from pmos.faults import Fault


class Request:
    def __init__(self, frame, body=None, path="/px/q"):
        self.frame, self.url, self.resource_type = frame, "https://h" + path, "xhr"
        self.post_data = json.dumps(body) if body is not None else None
        self.post_data_json = body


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

    def answer(self, req, body):
        self.emit("response", Answer(req, body))
        self.emit("requestfinished", req)


class DayBinding(unittest.IsolatedAsyncioTestCase):
    async def run_ui(self, page, on_open, on_query, *, action="query", day="2026-11-25", on_export=None, **extra):
        from pmos.browser import transport as transport_module, ui
        from pmos.browser.transport import PageTransport
        from pmos.validate import Response
        frame = page.main_frame
        clicks = []

        async def open_menu(*args, **kwargs):
            on_open(frame)

        class Button:
            def __init__(self, name):
                self.name = name

            async def click(self):
                clicks.append((self.name, asyncio.get_running_loop().time()))
                if self.name == "查询":
                    on_query(frame)
                elif on_export:
                    on_export()

        async def button(_frame, name):
            return Button(name)

        transport = PageTransport.__new__(PageTransport)
        transport.page, transport.timeout = page, 2
        transport._downloaded = AsyncMock(return_value=Response(200, "application/vnd.ms-excel", b"PK"))
        request = {"transport": "ui", "action": action, "frame": "x", "menu": ["现货市场", "省间现货市场", "省系统负荷预测"],
                   "path": "/px/q", "fields": [{"kind": "date", "placeholder": "选择日期", "value": day}], **extra}
        with patch.object(ui, "bring_forward", AsyncMock()), patch.object(ui, "ensure_frame", AsyncMock(return_value=frame)), \
                patch.object(ui, "select_menu", open_menu), patch.object(ui, "confirm_main_page_report", AsyncMock()), \
                patch.object(ui, "settled", AsyncMock()), patch.object(ui, "fill", AsyncMock()), \
                patch.object(ui, "button", button), patch.object(transport_module, "_settle_answers", AsyncMock()), \
                patch.object(transport_module, "PRE_QUERY_QUIET_SECONDS", 0.05), \
                patch.object(transport_module, "PRE_QUERY_QUIET_LIMIT", 2):
            try:
                return await transport._ui(request), clicks
            finally:
                for event in ("request", "response", "requestfinished", "requestfailed"):
                    self.assertEqual(page.listeners.get(event, []), [], event)

    async def test_the_pages_own_query_for_its_default_day_after_ours_is_not_taken(self):
        page = Page()

        def on_query(frame):
            ours = Request(frame, {"dateTime": "2026-11-25", "infoCode": "sn_xhpl_dqxtfhyc_7_2"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": "11-25"}')
            default = Request(frame, {"dateTime": "2026-11-27", "infoCode": "sn_xhpl_dqxtfhyc_7_2"})
            page.emit("request", default)
            page.answer(default, b'{"status": 0, "data": "11-27"}')
        response, _clicks = await self.run_ui(page, lambda frame: None, on_query)
        self.assertEqual(response.body, b'{"status": 0, "data": "11-25"}')

    async def test_an_encrypted_body_names_no_day_and_is_not_refused_for_it(self):
        page = Page()

        def on_query(frame):
            ours = Request(frame, {"authKey": "a", "publicKey": "b"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": {"objectList": [1]}}')
        response, _clicks = await self.run_ui(page, lambda frame: None, on_query)
        self.assertEqual(response.body, b'{"status": 0, "data": {"objectList": [1]}}')

    async def test_query_is_clicked_once_the_pages_own_request_is_answered(self):
        page = Page()
        finished = []

        def on_open(frame):
            default = Request(frame, {"dateTime": "2026-11-27"})
            page.emit("request", default)

            async def later():
                await asyncio.sleep(0.3)
                finished.append(asyncio.get_running_loop().time())
                page.answer(default, b'{"status": 0, "data": "11-27"}')
            asyncio.get_running_loop().create_task(later())

        def on_query(frame):
            ours = Request(frame, {"dateTime": "2026-11-25"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": "11-25"}')
        response, clicks = await self.run_ui(page, on_open, on_query)
        self.assertEqual(response.body, b'{"status": 0, "data": "11-25"}')
        self.assertTrue(finished and clicks[0][1] >= finished[0] + 0.05, (finished, clicks))

    async def test_an_answer_naming_the_day_asked_for_is_preferred(self):
        page = Page()

        def on_query(frame):
            ours = Request(frame, {"authKey": "a"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": {"day": "2026-11-25", "rows": [1]}}')
            other = Request(frame, {"authKey": "b"})
            page.emit("request", other)
            page.answer(other, b'{"status": 0, "data": {"day": "2026-11-27", "rows": [1]}}')
        response, _clicks = await self.run_ui(page, lambda frame: None, on_query, answer_has_date=True)
        self.assertIn(b"2026-11-25", response.body)

    async def test_no_answer_naming_the_day_is_a_failure_unless_it_holds_no_data(self):
        page = Page()

        def stale(frame):
            ours = Request(frame, {"authKey": "a"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": {"day": "2026-11-27", "rows": [1]}}')
        with self.assertRaises(Fault) as caught:
            await self.run_ui(page, lambda frame: None, stale, answer_has_date=True)
        self.assertEqual((caught.exception.code, caught.exception.category), ("answer_date_missing", "site_data"))

        page = Page()

        def empty(frame):
            ours = Request(frame, {"authKey": "a"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": null}')
        response, _clicks = await self.run_ui(page, lambda frame: None, empty, answer_has_date=True)
        self.assertEqual(response.body, b'{"status": 0, "data": null}')

    async def test_an_export_after_another_days_answer_replaced_ours_is_refused(self):
        page = Page()

        def on_query(frame):
            ours = Request(frame, {"date": "2026-11-28", "taskId": "t"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": [{"price": 2}]}')
            default = Request(frame, {"date": "2026-11-27", "taskId": "t"})
            page.emit("request", default)
            page.answer(default, b'{"status": 0, "data": [{"price": 1}]}')
        with self.assertRaises(Fault) as caught:
            await self.run_ui(page, lambda frame: None, on_query, action="export", day="2026-11-28")
        self.assertEqual((caught.exception.code, caught.exception.category), ("query_answer_superseded", "site_data"))

    async def test_our_empty_answer_is_empty_whatever_the_page_shows_after_it(self):
        """c2cf 12:10: asked for 11-28 the page answered an empty list; its own 11-27 row must not make it a file."""
        from pmos.validate import EMPTY_QUERY_TYPE
        page = Page()

        def on_query(frame):
            ours = Request(frame, {"date": "2026-11-28", "taskId": "t"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": []}')
            default = Request(frame, {"date": "2026-11-27", "taskId": "t"})
            page.emit("request", default)
            page.answer(default, b'{"status": 0, "data": [{"price": 1}]}')
        response, clicks = await self.run_ui(page, lambda frame: None, on_query, action="export", day="2026-11-28",
                                             on_export=lambda: page.emit("download", "file"))
        self.assertEqual(response.media_type, EMPTY_QUERY_TYPE)
        self.assertEqual([name for name, _at in clicks], ["查询"])

    async def test_an_export_whose_answer_came_last_still_exports(self):
        page = Page()

        def on_query(frame):
            default = Request(frame, {"date": "2026-11-27", "taskId": "t"})
            page.emit("request", default)
            page.answer(default, b'{"status": 0, "data": [{"price": 1}]}')
            ours = Request(frame, {"date": "2026-11-28", "taskId": "t"})
            page.emit("request", ours)
            page.answer(ours, b'{"status": 0, "data": [{"price": 2}]}')
        response, clicks = await self.run_ui(page, lambda frame: None, on_query, action="export", day="2026-11-28",
                                             on_export=lambda: page.emit("download", "file"))
        self.assertEqual(response.body, b"PK")
        self.assertEqual([name for name, _at in clicks], ["查询", "导出"])


class DayBoundSpecs(unittest.TestCase):
    def test_the_two_encrypted_work_page_tables_want_their_day_in_the_answer(self):
        from pmos.province import Province
        specs = Province.load("anhui").datasets()
        for name in ("province_power_balance", "renewable_surplus"):
            self.assertIs(specs[name].build("2026-11-25").get("answer_has_date"), True, name)
        self.assertNotIn("answer_has_date", specs["transmission_maintenance_plan"].build("2026-11-25"))
