"""Browser boundary with fake Playwright objects (no browser, no network)."""
import asyncio
import base64
import unittest

from pmos.browser.attach import AttachError, cdp_endpoint
from pmos.browser.transport import PageTransport, Templates
from pmos.faults import Fault

ORIGIN = "https://pmos.test.sgcc.com.cn"


class Frame:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []
        self.url = ORIGIN + "/pxf-x/#/report"

    def is_detached(self):
        return False

    async def evaluate(self, script, args):
        self.calls.append(args)
        if self.error:
            raise self.error
        return self.result


class Request:
    def __init__(self, path, frame, headers, resource_type="xhr", method="POST"):
        self.url, self.frame, self._headers = ORIGIN + path, frame, headers
        self.resource_type, self.method, self.post_data = resource_type, method, '{"date":"2026-10-01"}'

    async def all_headers(self):
        return self._headers


class TemplateTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, templates, request):
        coroutines = []
        templates._request(request, coroutines.append)
        for coroutine in coroutines:
            await coroutine

    async def test_keeps_only_gateway_headers_and_skips_background_and_own_calls(self):
        templates = Templates(ORIGIN)
        frame = Frame()
        headers = {"X-Token": "t", "CurrentRoute": "/r", "Cookie": "secret", "Content-Type": "application/json"}
        await self.capture(templates, Request("/px-x/export", frame, headers))
        self.assertEqual(templates.get("/px-x/export")["headers"],
                         {"x-token": "t", "currentroute": "/r", "content-type": "application/json"})
        await self.capture(templates, Request("/px-common-authority/framework/login/refreshExpireTime", frame, headers))
        await self.capture(templates, Request("/static/app.js", frame, headers, resource_type="script"))
        templates.sending = 1
        await self.capture(templates, Request("/px-x/other", frame, headers))
        self.assertEqual(set(templates.items), {"/px-x/export"})
        with self.assertRaisesRegex(Fault, "request_template_missing"):
            templates.get("/px-x/other")


class Context:
    def __init__(self):
        self.listeners = []

    def on(self, event, listener):
        self.listeners.append((event, listener))

    def remove_listener(self, event, listener):
        self.listeners.remove((event, listener))


class OperationScopedObservation(unittest.IsolatedAsyncioTestCase):
    async def test_requests_are_observed_only_inside_pmos_operations(self):
        templates, context, spawned = Templates(ORIGIN), Context(), []
        templates.observe(context, spawned.append)
        self.assertEqual(context.listeners, [], "no driver objects for background traffic")
        with templates.window():
            with templates.window():
                self.assertEqual(len(context.listeners), 1)
            self.assertTrue(templates.listening, "nested windows keep listening")
            context.listeners[0][1](Request("/px-x/export", Frame(), {"X-Token": "t"}))
        self.assertEqual(context.listeners, [])
        for coroutine in spawned:
            await coroutine
        self.assertEqual(templates.get("/px-x/export")["headers"], {"x-token": "t"}, "template kept for replay")

    def test_always_mode_keeps_listening_and_detach_removes_everything(self):
        templates, context = Templates(ORIGIN), Context()
        templates.observe(context, lambda c: None, always=True)
        with templates.window():
            pass
        self.assertEqual(len(context.listeners), 1)
        templates.detach()
        self.assertEqual(context.listeners, [])


class FetchTransportTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, frame):
        templates = Templates(ORIGIN)
        templates.items["/px-x/export"] = {"frame": frame, "headers": {"x-token": "t"}, "method": "POST",
                                           "body": "{}", "at": templates.clock()}
        return PageTransport(None, ORIGIN, templates, 45)

    async def test_replays_template_headers_with_new_body(self):
        frame = Frame({"status": 200, "contentType": "application/vnd.ms-excel",
                       "base64": base64.b64encode(b"PK..").decode()})
        response = await self.transport(frame).send({"transport": "fetch", "method": "POST", "path": "/px-x/export",
                                                     "template": "/px-x/export", "body": {"date": "2026-10-02"}})
        self.assertEqual((response.status, response.body), (200, b"PK.."))
        self.assertEqual(frame.calls[0]["body"], '{"date":"2026-10-02"}')
        self.assertEqual(frame.calls[0]["headers"], {"x-token": "t"})
        self.assertEqual(frame.calls[0]["url"], ORIGIN + "/px-x/export")

    async def test_ready_reports_template_presence_without_sending(self):
        frame = Frame()
        transport = self.transport(frame)
        self.assertTrue(transport.ready({"transport": "fetch", "path": "/px-x/export"}))
        self.assertFalse(transport.ready({"transport": "fetch", "path": "/px-x/missing"}))
        self.assertTrue(transport.ready({"transport": "ui", "frame": "x"}))
        self.assertEqual(frame.calls, [])

    async def test_ready_agrees_with_send_on_an_expired_template(self):
        frame = Frame()
        transport = self.transport(frame)
        transport.templates.items["/px-x/export"]["at"] -= transport.templates.ttl + 1
        self.assertFalse(transport.ready({"transport": "fetch", "path": "/px-x/export"}))
        self.assertEqual(frame.calls, [])

    async def test_browser_side_failure_is_a_network_fault(self):
        transport = self.transport(Frame(error=RuntimeError("AbortError with token xyz")))
        with self.assertRaises(Fault) as caught:
            await transport.send({"transport": "fetch", "method": "POST", "path": "/px-x/export",
                                  "template": "/px-x/export", "body": {}})
        self.assertEqual((caught.exception.code, caught.exception.category), ("network_error", "network"))
        self.assertNotIn("xyz", str(caught.exception))


class AttachTests(unittest.TestCase):
    def test_only_loopback_cdp(self):
        self.assertEqual(cdp_endpoint({"cdp_url": "http://127.0.0.1:9222"}), "http://127.0.0.1:9222")
        for bad in ("http://0.0.0.0:9222", "http://10.0.0.2:9222", "ws://example.com:9222"):
            with self.assertRaises(AttachError):
                cdp_endpoint({"cdp_url": bad})
        with self.assertRaisesRegex(AttachError, "missing"):
            cdp_endpoint({"profile_dir": "/nonexistent/profile"})


if __name__ == "__main__":
    unittest.main()


class ExpectWithoutWaiter(unittest.IsolatedAsyncioTestCase):
    """transport._Expect: page.expect_* semantics with a plain listener that is always removed."""

    class Page:
        def __init__(self):
            self.listeners = {}

        def on(self, event, handler):
            self.listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event, handler):
            self.listeners[event].remove(handler)

        def emit(self, event, value):
            for handler in list(self.listeners.get(event, [])):
                handler(value)

    async def test_the_first_matching_event_resolves_and_the_listener_goes(self):
        from pmos.browser.transport import _Expect
        page = self.Page()
        async with _Expect(page, "response", lambda r: r == "wanted", timeout=1000) as captured:
            page.emit("response", "other")
            page.emit("response", "wanted")
        self.assertEqual(await captured.value, "wanted")
        self.assertEqual(page.listeners["response"], [])

    async def test_timeout_and_an_exception_in_the_block_both_remove_the_listener(self):
        from pmos.browser.transport import _Expect
        page = self.Page()
        async with _Expect(page, "download", timeout=50) as event:
            pass
        with self.assertRaises(asyncio.TimeoutError):
            await event.value
        self.assertEqual(page.listeners["download"], [])
        with self.assertRaises(RuntimeError):
            async with _Expect(page, "response", timeout=1000):
                raise RuntimeError("page call failed")
        self.assertEqual(page.listeners["response"], [])


class OwnResponseTests(unittest.IsolatedAsyncioTestCase):
    """``PageTransport`` only accepts responses belonging to requests emitted during the call."""

    class FakeContext:
        def __init__(self):
            self.listeners = []
            self.routes = []

        def on(self, event, handler):
            self.listeners.append((event, handler))

        def remove_listener(self, event, handler):
            self.listeners.remove((event, handler))

        async def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        async def unroute(self, pattern, handler):
            self.routes.remove((pattern, handler))

    class FakePage:
        def __init__(self, frame):
            self.context = OwnResponseTests.FakeContext()
            self.frames = [frame]
            self.listeners = {}

        def on(self, event, handler):
            self.listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event, handler):
            self.listeners[event].remove(handler)

        def emit(self, event, value):
            for handler in list(self.listeners.get(event, [])):
                handler(value)

    class FakeFrame:
        def __init__(self, on_eval=None):
            self.url = ORIGIN + "/pxf-x/#/report"
            self.parent_frame = None
            self.on_eval = on_eval

        def is_detached(self):
            return False

        async def evaluate(self, script, args):
            if self.on_eval is not None:
                res = self.on_eval(script, args)
                if asyncio.iscoroutine(res):
                    return await res
                return res
            return True

    class FakeRequest:
        """Implements ``__eq__`` returning True across equal URLs to prove matching uses ``is``."""

        def __init__(self, url: str, frame, method: str = "POST", resource_type: str = "xhr"):
            self.url = url
            self.frame = frame
            self.method = method
            self.resource_type = resource_type

        def __eq__(self, other):
            return isinstance(other, OwnResponseTests.FakeRequest) and self.url == other.url

    class FakeResponse:
        def __init__(self, request, payload: bytes, status: int = 200, content_type: str = "application/json"):
            self.request = request
            self.url = request.url
            self.status = status
            self.headers = {"content-type": content_type}
            self._payload = payload

        async def body(self) -> bytes:
            return self._payload

    class FakeRoute:
        def __init__(self, request):
            self.request = request
            self.continued = False
            self.aborted = False

        async def continue_(self):
            self.continued = True

        async def abort(self, _reason=None):
            self.aborted = True

    def _transport(self, *, gate: bool = True, timeout: float = 1.0):
        frame = self.FakeFrame()
        page = self.FakePage(frame)
        transport = PageTransport(page, ORIGIN, Templates(ORIGIN), timeout, gate=gate)
        return frame, page, transport

    def _component_req(self, path: str = "/px-x/query") -> dict:
        return {
            "transport": "component",
            "frame": "/pxf-x/#/report",
            "component": "report",
            "path": path,
            "method": "POST",
            "call": "queryPage",
            "_preflighted": True,
        }

    async def test_stale_response_before_window_is_ignored_and_counted(self):
        frame, page, transport = self._transport(gate=True)
        req_a = self.FakeRequest(ORIGIN + "/px-x/query", frame)
        req_b = self.FakeRequest(ORIGIN + "/px-x/query", frame)

        async def drive_call(script, _args):
            if "args.call" not in str(script):
                return True
            page.emit("response", self.FakeResponse(req_a, b'{"rows":["old_A"]}'))
            page.emit("request", req_b)
            _, handler = page.context.routes[-1]
            await handler(self.FakeRoute(req_b))
            page.emit("response", self.FakeResponse(req_b, b'{"rows":["new_B"]}'))
            return True

        frame.on_eval = drive_call
        response = await transport.send(self._component_req())
        self.assertEqual(response.body, b'{"rows":["new_B"]}')
        self.assertEqual(response.operation["stale_ignored"], 1)
        self.assertEqual(response.operation["business"], 1)
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])
        self.assertEqual(page.context.routes, [])

    async def test_no_gate_ignores_prewindow_stale_without_creating_operation(self):
        frame, page, transport = self._transport(gate=False)
        req_a = self.FakeRequest(ORIGIN + "/px-x/query", frame)
        req_b = self.FakeRequest(ORIGIN + "/px-x/query", frame)

        def drive_call(script, _args):
            if "args.call" not in str(script):
                return True
            page.emit("response", self.FakeResponse(req_a, b'{"rows":["old_A"]}'))
            page.emit("request", req_b)
            page.emit("response", self.FakeResponse(req_b, b'{"rows":["new_B"]}'))
            return True

        frame.on_eval = drive_call
        response = await transport.send(self._component_req())
        self.assertEqual(response.body, b'{"rows":["new_B"]}')
        self.assertIsNone(response.operation)
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])

    async def test_only_stale_response_and_no_own_response_times_out(self):
        frame, page, transport = self._transport(gate=True, timeout=0.05)
        req_a = self.FakeRequest(ORIGIN + "/px-x/query", frame)
        req_b = self.FakeRequest(ORIGIN + "/px-x/query", frame)
        seen_gates = []
        orig_gate_factory = transport._gate

        def tracked_gate(f, expected):
            g = orig_gate_factory(f, expected)
            seen_gates.append(g)
            return g

        transport._gate = tracked_gate

        async def drive_call(script, _args):
            if "args.call" not in str(script):
                return True
            page.emit("request", req_b)
            _, handler = page.context.routes[-1]
            await handler(self.FakeRoute(req_b))
            page.emit("response", self.FakeResponse(req_a, b'{"rows":["old_A"]}'))
            return True

        frame.on_eval = drive_call
        with self.assertRaises(Fault) as caught:
            await transport.send(self._component_req())
        self.assertEqual((caught.exception.code, caught.exception.category, caught.exception.unsent),
                         ("network_error", "network", False))
        self.assertEqual(seen_gates[0].counts["stale_ignored"], 1)
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])
        self.assertEqual(page.context.routes, [])

    async def test_gated_rejects_inwindow_request_not_passed_by_gate(self):
        frame, page, transport = self._transport(gate=True)
        other_frame = self.FakeFrame()
        req_b = self.FakeRequest(ORIGIN + "/px-x/query", frame)
        req_other = self.FakeRequest(ORIGIN + "/px-x/query", other_frame)

        async def drive_call(script, _args):
            if "args.call" not in str(script):
                return True
            page.emit("request", req_other)
            page.emit("request", req_b)
            _, handler = page.context.routes[-1]
            await handler(self.FakeRoute(req_other))  # other_frame bypasses gate
            await handler(self.FakeRoute(req_b))      # gate allows req_b and sets business_request
            page.emit("response", self.FakeResponse(req_other, b'{"rows":["hijack"]}'))
            page.emit("response", self.FakeResponse(req_b, b'{"rows":["gated_B"]}'))
            return True

        frame.on_eval = drive_call
        response = await transport.send(self._component_req())
        self.assertEqual(response.body, b'{"rows":["gated_B"]}')
        self.assertEqual(response.operation["stale_ignored"], 1)
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])
        self.assertEqual(page.context.routes, [])

    async def test_gated_rejects_other_frame_reply_before_the_gate_passes_anything(self):
        # Review fix: with the gate on, a same-path reply is refused even while
        # business_request is still None (another frame answered first).
        frame, page, transport = self._transport(gate=True)
        other_frame = self.FakeFrame()
        req_b = self.FakeRequest(ORIGIN + "/px-x/query", frame)
        req_other = self.FakeRequest(ORIGIN + "/px-x/query", other_frame)

        async def drive_call(script, _args):
            if "args.call" not in str(script):
                return True
            _, handler = page.context.routes[-1]
            page.emit("request", req_other)
            await handler(self.FakeRoute(req_other))  # other frame: not ours, continues, not counted
            page.emit("response", self.FakeResponse(req_other, b'{"rows":["other_frame"]}'))
            page.emit("request", req_b)
            await handler(self.FakeRoute(req_b))
            page.emit("response", self.FakeResponse(req_b, b'{"rows":["gated_B"]}'))
            return True

        frame.on_eval = drive_call
        response = await transport.send(self._component_req())
        self.assertEqual(response.body, b'{"rows":["gated_B"]}')
        self.assertEqual(response.operation["business"], 1)
        self.assertEqual(response.operation["stale_ignored"], 1)
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])
        self.assertEqual(page.context.routes, [])

    async def test_ui_from_report_rejects_prewindow_request_from_same_frame(self):
        from unittest.mock import patch
        from pmos.browser import ui

        frame, page, transport = self._transport(gate=False)
        req_a = self.FakeRequest(ORIGIN + "/px-x/query", frame, method="POST", resource_type="xhr")
        req_b = self.FakeRequest(ORIGIN + "/px-x/query", frame, method="POST", resource_type="xhr")

        class FakeButton:
            async def click(self):
                page.emit("response", OwnResponseTests.FakeResponse(req_a, b'{"rows":["old_ui_A"]}'))
                page.emit("request", req_b)
                page.emit("response", OwnResponseTests.FakeResponse(req_b, b'{"rows":["new_ui_B"]}'))

        async def fake_button(_frame, _label):
            return FakeButton()

        async def fake_settled(_frame, _timeout):
            return None

        with patch.object(ui, "button", side_effect=fake_button), patch.object(ui, "settled", side_effect=fake_settled):
            response = await transport.send({
                "transport": "ui",
                "action": "query",
                "frame": "/pxf-x/#/report",
                "path": "/px-x/query",
            })

        self.assertEqual(response.body, b'{"rows":["new_ui_B"]}')
        self.assertIsNone(response.operation)
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])

    async def test_listeners_removed_after_call_failure_and_timeout(self):
        frame, page, transport = self._transport(gate=True, timeout=0.05)

        def failing_eval(script, _args):
            if "args.call" in str(script):
                raise RuntimeError("Error: page_boom")
            return True

        frame.on_eval = failing_eval
        with self.assertRaises(Fault) as caught:
            await transport.send(self._component_req())
        self.assertEqual((caught.exception.code, caught.exception.unsent), ("page_boom", True))
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])
        self.assertEqual(page.context.routes, [])

        frame.on_eval = lambda _s, _a: True
        with self.assertRaises(Fault) as timed_out:
            await transport.send(self._component_req())
        self.assertEqual((timed_out.exception.code, timed_out.exception.unsent), ("page_sent_nothing", True))
        self.assertEqual(page.listeners.get("request", []), [])
        self.assertEqual(page.listeners.get("response", []), [])
        self.assertEqual(page.context.routes, [])
