"""Synthetic CDP events for Jilin's production guard diagnostics."""
import asyncio
from types import SimpleNamespace
import unittest

from observation_helpers import Context
from pmos.browser.sampling import guard_browser


class Session(Context):
    async def send(self, method, params=None):
        if method == "Fetch.continueRequest":
            raise RuntimeError("synthetic private diagnostic")

    async def detach(self):
        pass


class JilinGuardDiagnostics(unittest.IsolatedAsyncioTestCase):
    async def paused_response(self, province, event, *, watch=False):
        page, context, session = Context(), Context(), Session()
        page.context, page.main_frame = context, object()
        context.service_workers = []

        async def attach(target):
            self.assertIs(target, page)
            return session

        context.new_cdp_session = attach
        stops, events = [], []
        gate = SimpleNamespace(engine=SimpleNamespace(province=SimpleNamespace(id=province)), stage="leaf",
                               dataset_paths={"/synthetic/report.js"}, operation_path="/synthetic/operation.js",
                               stop=stops.append, log=SimpleNamespace(append=events.append))
        async with guard_browser(page, gate):
            if watch:
                for _ in range(20):
                    page.emit("frameattached", object())
                context.emit("page", object())
                page.emit("popup", object())
                page.emit("framenavigated", page.main_frame)
            session.emit("Fetch.requestPaused", {"requestId": "synthetic private ID", **event})
            await asyncio.sleep(0)
        self.assertFalse(any(page.listeners.values()) or any(context.listeners.values()))
        return stops, events

    async def test_response_failure_reports_phase_and_bounded_passive_events(self):
        for province in ("jilin", "other"):
            with self.subTest(province=province):
                stops, events = await self.paused_response(province, {"responseStatusCode": 200, "resourceType": "Font",
                    "request": {"method": "GET", "url": "https://fixture.invalid/assets/font.woff2?synthetic=private"}}, watch=True)
                if province != "jilin":
                    self.assertEqual(stops, ["sampling_browser_guard_failed"])
                    self.assertEqual(events, [])
                    continue
                self.assertEqual(stops, [])
                diagnostic, = events
                recent = diagnostic.pop("recent_events")
                self.assertEqual(diagnostic, {"event": "jilin_browser_guard_static_continue_failed", "guard_phase": "response",
                                              "cdp_method": "Fetch.continueRequest", "navigation_stage": "leaf",
                                              "http_status": 200, "resource_type": "Font", "error_type": "RuntimeError"})
                self.assertEqual(len(recent), 16)
                self.assertEqual([(event["event"], event["frame_role"]) for event in recent[-4:]],
                                 [("frameattached", "subframe"), ("page", None), ("popup", None),
                                  ("framenavigated", "main")])
                self.assertTrue(all(event["age_ms"] >= 0 for event in recent))

    async def test_jilin_response_continue_failures_preserve_business_and_document_protection(self):
        for resource, method, path, status, ignored in (
            ("Script", "GET", "/pxf-newSpottrade-out/js/ui.js", 200, True),
            ("Stylesheet", "GET", "/pxf-newSpottrade-out/css/ui.css", 304, True),
            ("Image", "HEAD", "/assets/picture.webp", 200, True),
            ("Manifest", "GET", "/assets/manifest", 200, True),
            ("Media", "GET", "/assets/video", 206, True),
            ("Other", "GET", "/assets/icon.svg", 200, True),
            ("Other", "GET", "/assets/unknown", 200, False),
            ("Script", "GET", "/synthetic/report.js", 200, False),
            ("Script", "GET", "/synthetic/operation.js", 200, False),
            ("Stylesheet", "GET", "/px-settlement-infpubquery/synthetic.css", 200, False),
            ("Image", "POST", "/assets/picture.webp", 200, False),
            ("Script", "GET", "/assets/ui.js", 429, False),
            ("Script", "GET", "/assets/ui.js", None, False),
            ("Document", "GET", "/assets/frame.html", 200, False),
            ("XHR", "GET", "/assets/ui.js", 200, False),
            ("Fetch", "GET", "/assets/ui.js", 200, False),
        ):
            with self.subTest(resource=resource, method=method, path=path, status=status):
                event = {"resourceType": resource, "request": {"url": "https://fixture.invalid" + path, "method": method}}
                if status is not None:
                    event["responseStatusCode"] = status
                stops, events = await self.paused_response("jilin", event)
                self.assertEqual(stops, [] if ignored else ["sampling_browser_guard_failed"])
                diagnostic, = events
                self.assertEqual(diagnostic["event"], "jilin_browser_guard_static_continue_failed" if ignored
                                 else "jilin_browser_guard_failure")
                self.assertEqual(diagnostic["guard_phase"], "request" if status is None else "response")

    async def test_jilin_guard_records_crash_and_frame_detachment_without_details(self):
        page, context, session = Context(), Context(), Session()
        page.context, page.main_frame = context, object()
        context.service_workers = []

        async def attach(target):
            return session

        context.new_cdp_session = attach
        events = []
        gate = SimpleNamespace(engine=SimpleNamespace(province=SimpleNamespace(id="jilin")),
                               log=SimpleNamespace(append=events.append))
        async with guard_browser(page, gate):
            page.emit("crash", page)
            page.emit("framedetached", page.main_frame)
        self.assertEqual(events, [{"event": "jilin_browser_guard_lifecycle", "kind": "crash", "frame_role": None},
                                  {"event": "jilin_browser_guard_lifecycle", "kind": "framedetached", "frame_role": "main"}])
