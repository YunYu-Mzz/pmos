"""Synthetic page/network objects; no browser, website or production state."""
import asyncio
import json
from types import SimpleNamespace

PNG = b"\x89PNG\r\n\x1a\nsynthetic-fixture-png"


class Context:
    def __init__(self):
        self.listeners = {}
        self.handler = None

    async def route(self, pattern, handler):
        self.handler = handler

    async def unroute(self, pattern, handler):
        self.handler = None

    def on(self, name, callback):
        self.listeners.setdefault(name, []).append(callback)

    def remove_listener(self, name, callback):
        self.listeners[name].remove(callback)

    def emit(self, name, value):
        for callback in list(self.listeners.get(name, [])):
            callback(value)


class CDPSession(Context):
    def __init__(self, page, *failing_commands):
        super().__init__()
        self.failing_commands = set(failing_commands)
        self.calls = []
        page.context.service_workers = []
        page.context.new_cdp_session = self.attach

    async def attach(self, page):
        return self

    async def send(self, method, params=None):
        self.calls.append((method, params))
        if method in self.failing_commands:
            await asyncio.sleep(0)
            raise RuntimeError("synthetic: request no longer exists")

    async def detach(self):
        await self.send("detach")


class Response:
    def __init__(self, status=200, payload=None, hold=False, error=None):
        self.status = status
        self.payload = json.dumps({"status": 0, "data": [{"value": 1}]} if payload is None else payload).encode()
        self.ended = asyncio.Event()
        self.error = error
        if not hold:
            self.ended.set()

    async def finished(self):
        await self.ended.wait()
        return self.error

    async def body(self):
        return self.payload


class Request:
    def __init__(self, url="https://example.invalid/data", method="POST", resource_type="xhr", body=None,
                 response=None, worker=False):
        self.url, self.method, self.resource_type = url, method, resource_type
        self.post_data = json.dumps(body, ensure_ascii=False) if body is not None else None
        self.frame = None if worker else object()
        self.service_worker = object() if worker else None
        self.answer = response or Response()
        self.answer.request = self
        self.response_calls = 0

    async def response(self):
        self.response_calls += 1
        return self.answer


class Route:
    def __init__(self, request=None, before=None):
        self.request = request or Request()
        self.before = before
        self.continued = asyncio.Event()
        self.aborted = asyncio.Event()
        self.continue_calls = self.abort_calls = 0

    async def continue_(self):
        if self.before:
            self.before()
        self.continue_calls += 1
        self.continued.set()

    async def abort(self, reason):
        self.abort_calls += 1
        self.aborted.set()


class Clock:
    def __init__(self):
        self.now = 100.0
        self.waits = []

    def __call__(self):
        return self.now

    async def sleep(self, delay):
        self.waits.append(delay)
        self.now += delay
        await asyncio.sleep(0)


class Page:
    def __init__(self):
        self.url = "https://example.invalid/#/home"
        self.context = Context()
        self.frames = [self]
        self.viewport_size = {"width": 1024, "height": 768}
        self.tree = {"menus": [{"id": "m1", "route": "#/first", "path": ["合成目录", "合成报表"], "depth": 1},
                               {"id": "m2", "route": "#/second", "path": ["合成目录", "合成公告"], "depth": 1}], "truncated": False}
        self.flags = {}
        self.survey = {"page_type": "表格查询", "period_clues": ["日"],
                       "filters": [{"label": "日期", "value": "2026-11-19", "options": []}],
                       "displayed_dates": ["2026-11-19"], "pagination": True, "export_button": True,
                       "data_selector": "[data-observe-data]", "viewport": self.viewport_size}
        self.clicked = []
        self.before_click = None
        self.on_read = None
        self.on_open = None
        self.screenshots = []
        self.armed = False

    async def evaluate(self, script, argument=None):
        if "PMOS_DISCLOSURE_TREE" in script:
            return {"menus": []}
        if "PMOS_OBSERVE_TREE" in script:
            if self.on_read:
                await self.on_read()
            return self.tree
        if "PMOS_OBSERVE_SIGNALS" in script:
            return dict(self.flags)
        if "PMOS_OBSERVE_SURVEY" in script:
            return dict(self.survey)
        if "PMOS_OBSERVE_DISARM" in script:
            self.armed = False
            return None
        if "PMOS_OBSERVE_ARM" in script:
            self.armed = True
            return None
        if "PMOS_OBSERVE_OPEN" in script:
            if self.before_click:
                self.before_click(argument)
            self.clicked.append(argument["id"])
            if self.on_open:
                await self.on_open(argument)
            return {"opened": True}
        raise AssertionError("unrecognized inspection script")

    async def screenshot(self, **kwargs):
        self.screenshots.append(kwargs)
        return PNG

    def locator(self, selector):
        return SimpleNamespace(first=self)

    async def is_visible(self):
        return bool(self.survey["data_selector"])
