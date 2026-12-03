"""Bind one existing component call to the response admitted by ObserveGate."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from .. import platform
from ..faults import Fault
from ..validate import Response
from . import ui
from .transport import SITE_SERVICE_UNAVAILABLE, ObserveGate, PageTransport, _COMPONENT_JS, _bound_component_body


class SampleGate(ObserveGate):
    def __init__(self, *args, dataset_paths, **kwargs):
        super().__init__(*args, **kwargs)
        self.dataset_paths = dataset_paths
        self.operation = None
        self.target = None
        self.target_sent = False
        self.reply = None
        self.failed_request = None
        self.main_timeout = None
        self.main_json = False
        self.ready = asyncio.Event()
        self._target_started = asyncio.Event()

    def begin_operation(self, request=None):
        self.operation = self.target = self.reply = None
        self.failed_request = None
        self.main_timeout = request.get("_pmos_main_timeout") if request else None
        self.main_json = bool(request and request.get("_pmos_main_json"))
        self.target_sent = False
        self.ready.clear()
        self._target_started.clear()
        self.passive = False

    async def wait_operation(self, operation, *stops, preparation_stages):
        started = asyncio.create_task(self._target_started.wait())
        ready = asyncio.create_task(self.ready.wait())
        try:
            phase = (operation, ready, *stops)
            done, _ = await asyncio.wait((*phase, started), timeout=self.timeout * preparation_stages + self.interval,
                                         return_when=asyncio.FIRST_COMPLETED)
            if (started in done or self.target_sent) and not any(task in done for task in phase):
                done, _ = await asyncio.wait(phase, return_when=asyncio.FIRST_COMPLETED)
            return done
        finally:
            started.cancel()
            ready.cancel()

    def expect(self, frame, request):
        self.operation = (frame, request)

    def native_call_returned(self, request):
        """An optional diagnostic after evaluating the component action."""

    async def _business(self, route, menu, sequence):
        if not self.passive and not self.closed:
            request = route.request
            frame = request.frame
            path = urlsplit(request.url).path
            origin = urlsplit(frame.url)
            if frame.page != self.page or f"{origin.scheme}://{origin.netloc}" != self.origin:
                self.stop("sampling_other_page_request", block=False)
            elif path in self.dataset_paths:
                if self.operation is None:
                    self.stop("sampling_data_before_call", block=False)
                else:
                    bound_frame, bound_request = self.operation
                    if self.target is not None or not _matches(request, frame, bound_frame, bound_request):
                        self.stop("sampling_request_outside_scope", block=False)
                    else:
                        self.target = request
        await super()._business(route, menu, sequence)

    async def _abort(self, route, menu, sequence, *, reason=None):
        await super()._abort(route, menu, sequence, reason=reason)
        if route.request is self.target:
            self.ready.set()

    def _business_request_recorded(self, request):
        if request is self.target:
            self.target_sent = True
            self._target_started.set()

    def _request_timeout(self, request):
        return self.main_timeout if request is self.target and self.main_timeout is not None else super()._request_timeout(request)

    def _requires_business_json(self, request, response):
        return (request is self.target and self.main_json) or super()._requires_business_json(request, response)

    def _business_response_recorded(self, request, response, payload):
        if request is self.target:
            self.reply = Response(response.status, response.headers.get("content-type", ""), payload)
            self.ready.set()

    def _business_finished(self, request, outcome, observed):
        if outcome in ("unknown", "stopped", "failed") and self.failed_request is None:
            self.failed_request = (outcome, observed)
            self.ready.set()

    def result_fault(self, fallback):
        if self.failed_request is None:
            return Fault(self.reason or fallback, "unknown", unsent=not self.target_sent)
        outcome, observed = self.failed_request
        category = "network" if outcome == "unknown" else "site_data" if observed.response_complete and not self.blocked else "unknown"
        reason = self.reason or observed.reason or fallback
        return Fault(reason, category, unsent=not self.target_sent,
                     http_status=observed.http_status, business_status=observed.business_status,
                     body=self.reply.body if reason == SITE_SERVICE_UNAVAILABLE and self.target_sent and self.reply is not None else None,
                     detail={"message": observed.message} if observed.message is not None else None)

    def interrupt(self):
        self.stop("sampling_interrupted", block=False)
        for task in tuple(self._handlers):
            task.cancel()


def _matches(request, frame, bound_frame, expected):
    parsed = urlsplit(request.url)
    if frame != bound_frame or parsed.path != expected["path"] or request.method != expected["method"]:
        return False
    body = expected.get("match_request_body") or expected.get("required_native_body")
    if body and not _bound_component_body(request, body):
        return False
    if month := expected.get("_jilin_native_report_month"):
        if not any(_bound_component_body(request, {"month": value}) for value in (month, month.replace("-", ""))):
            return False
    absent = expected.get("_jilin_filter_default_absent", ())
    if absent:
        try:
            payload = request.post_data_json
        except Exception:
            return False
        for field in absent:
            *parents, leaf = field.split(".")
            container = payload
            for parent in parents:
                if not isinstance(container, dict) or parent not in container:
                    return False
                container = container[parent]
            if not isinstance(container, dict) or leaf in container:
                return False
    query = parse_qs(parsed.query, keep_blank_values=True)
    return all(query.get(key) == [value] for key, value in expected.get("required_native_query", {}).items())


class ComponentSampler(PageTransport):
    """Use the existing component preparation and call, with an audited response."""
    def __init__(self, page, province, gate):
        super().__init__(page, province.origin, None, province.policy.request_timeout_seconds, province.scripts())
        self.sample_gate = gate
        self.select_frame = None
        self.before_call = None

    async def invoke(self, request):
        frame = (await self.select_frame(request) if self.select_frame
                 else await ui.ensure_frame(self.page, request, self.timeout))
        parsed = urlsplit(frame.url)
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin:
            raise Fault("sampling_frame_not_same_origin", "local", unsent=True)
        if request.get("prepare"):
            await self._prepare(frame, request["prepare"])
        for condition in request.get("preflight", []):
            await self._wait_for(frame, condition, "preflight_condition_unmet")
        target = {"component": request["component"], "match": request.get("match")}
        await self._wait_for(frame, target, "component_missing")
        if self.before_call is not None:
            await self.before_call(frame, request)
        if self.sample_gate.closed:
            return
        self.sample_gate.expect(frame, request)
        await frame.evaluate(_COMPONENT_JS, {**target, "set": request.get("set", {}), "call": request["call"],
                                            "args": request.get("args", [])})
        self.sample_gate.native_call_returned(request)


@asynccontextmanager
async def guard_browser(page, gate):
    """Refuse redirects that would evade a budget slot and expose requests to routing."""
    jilin_production = getattr(getattr(getattr(gate, "engine", None), "province", None), "id", None) == "jilin"
    recent = deque(maxlen=16)
    clock = asyncio.get_running_loop().time
    listeners = []

    def watch(emitter, name, frame_event=False):
        def observed(item):
            role = ("main" if item == page.main_frame else "subframe") if frame_event else None
            recent.append((clock(), name, role))
            if name in ("framedetached", "crash"):
                with suppress(Exception):
                    gate.log.append({"event": "jilin_browser_guard_lifecycle", "kind": name, "frame_role": role})

        with suppress(Exception):
            emitter.on(name, observed)
            listeners.append((emitter, name, observed))

    def report(phase, method, error, event=None, stage=None, *, static_continue_failure=False):
        if not jilin_production:
            return
        details = event or {}
        status = details.get("responseStatusCode")
        resource = details.get("resourceType")
        error_type = type(error).__name__
        if error_type not in {"Error", "TargetClosedError", "TimeoutError", "RuntimeError", "ValueError",
                              "TypeError", "KeyError", "AttributeError", "OSError"}:
            error_type = "OtherError"
        now = clock()
        with suppress(Exception):
            gate.log.append({
                "event": ("jilin_browser_guard_static_continue_failed" if static_continue_failure
                          else "jilin_browser_guard_failure"), "guard_phase": phase, "cdp_method": method,
                "navigation_stage": stage, "http_status": status if type(status) is int and 100 <= status <= 599 else None,
                "resource_type": resource if isinstance(resource, str) and resource in {
                    "Document", "Stylesheet", "Image", "Media", "Font", "Script", "TextTrack", "XHR", "Fetch",
                    "Prefetch", "EventSource", "WebSocket", "Manifest", "SignedExchange", "Ping", "CSPViolationReport",
                    "Preflight", "FedCM", "Other",
                } else None,
                "error_type": error_type,
                "recent_events": [{"event": name, "frame_role": role, "age_ms": round((now - when) * 1000)}
                                  for when, name, role in recent if now - when <= 10],
            })

    def owns_worker(worker):
        parsed = urlsplit(worker.url)
        return f"{parsed.scheme}://{parsed.netloc}" == gate.origin

    if any(owns_worker(worker) for worker in page.context.service_workers):
        raise ValueError("sampling_active_service_worker")
    try:
        session = await page.context.new_cdp_session(page)
    except Exception as error:
        report("attach", "new_cdp_session", error)
        raise ValueError("sampling_browser_guard_unavailable") from None
    tasks = set()

    async def handle(event):
        stage, method = getattr(gate, "stage", None), "Fetch.requestPaused"
        try:
            request_id = event["requestId"]
            if _business_redirect(event, gate):
                # Playwright automatically continues redirect hops without a route callback.
                gate.stop("sampling_redirect_refused")
                method = "Fetch.failRequest"
                await session.send(method, {"requestId": request_id, "errorReason": "BlockedByClient"})
            else:
                method = "Fetch.continueRequest"
                await session.send(method, {"requestId": request_id})
        except Exception as error:
            response_stage = "responseStatusCode" in event or "responseErrorReason" in event
            static_continue_failure = (jilin_production and response_stage
                                       and method in ("Fetch.continueRequest", "Fetch.continueResponse")
                                       and _jilin_static_response(event, gate))
            if not static_continue_failure:
                gate.stop("sampling_browser_guard_failed")
            report("response" if response_stage else "request", method, error, event, stage,
                   static_continue_failure=static_continue_failure)

    def paused(event):
        task = asyncio.create_task(handle(event))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def started_worker(worker):
        if owns_worker(worker):
            gate.stop("sampling_active_service_worker")

    session.on("Fetch.requestPaused", paused)
    page.context.on("serviceworker", started_worker)
    if jilin_production:
        watch(page.context, "page")
        watch(page, "popup")
        watch(page, "crash")
        for name in ("frameattached", "framenavigated", "framedetached"):
            watch(page, name, frame_event=True)
    try:
        try:
            method = "Network.setBypassServiceWorker"
            await session.send(method, {"bypass": True})
            method = "Fetch.enable"
            await session.send(method, {"patterns": [{"urlPattern": "*", "requestStage": "Response"}]})
        except Exception as error:
            report("setup", method, error)
            raise ValueError("sampling_browser_guard_unavailable") from None
        yield
    finally:
        page.context.remove_listener("serviceworker", started_worker)
        try:
            method = "Fetch.disable"
            await session.send(method)
            method = "Network.setBypassServiceWorker"
            await session.send(method, {"bypass": False})
            method = None
            await asyncio.gather(*tuple(tasks))
        except Exception as error:
            gate.stop("sampling_browser_guard_failed")
            report("teardown", method, error)
        finally:
            try:
                await session.detach()
            except Exception as error:
                gate.stop("sampling_browser_guard_failed")
                report("teardown", "detach", error)
            finally:
                for emitter, name, callback in listeners:
                    with suppress(Exception):
                        emitter.remove_listener(name, callback)


_JILIN_STATIC_TYPES = (platform.GATE_STATIC_TYPES - {"document"}) | {"manifest"}
_JILIN_STATIC_SUFFIXES = (".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico",
                         ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".webm", ".webmanifest")


def _jilin_static_response(event, gate):
    request = event.get("request")
    resource = event.get("resourceType")
    if not isinstance(request, dict) or not isinstance(resource, str) or not isinstance(request.get("url"), str):
        return False
    resource = resource.lower()
    status = event.get("responseStatusCode")
    if (request.get("method") not in ("GET", "HEAD") or resource not in _JILIN_STATIC_TYPES | {"other"}
            or status in (301, 302, 303, 307, 308, 401, 403, 412, 429)):
        return False
    try:
        parsed = urlsplit(request["url"])
    except ValueError:
        return False
    path = unquote(parsed.path)
    return (parsed.scheme in ("http", "https") and bool(parsed.netloc) and bool(path)
            and not path.lower().startswith("/px-") and path not in gate.dataset_paths and parsed.path not in gate.dataset_paths
            and path != getattr(gate, "operation_path", None)
            and (resource in _JILIN_STATIC_TYPES or path.lower().endswith(_JILIN_STATIC_SUFFIXES)))


def _business_redirect(event, gate):
    status = event.get("responseStatusCode")
    if status not in (301, 302, 303, 307, 308):
        return False
    request = event["request"]
    source, method = request["url"], request["method"]
    resource = event["resourceType"].lower()
    excluded = (platform.GATE_AUTH_PATHS | platform.NATIVE_BACKGROUND_PATHS | gate.background_paths
                | gate.TELEMETRY_PATHS | gate.telemetry_paths)

    def business(url, method):
        parsed = urlsplit(url)
        return (f"{parsed.scheme}://{parsed.netloc}" == gate.origin and parsed.path not in excluded
                and (method not in ("GET", "HEAD") or resource in ("xhr", "fetch")))

    if business(source, method):
        return True
    location = next((header["value"] for header in event.get("responseHeaders", [])
                     if header["name"].lower() == "location"), None)
    if (status == 303 and method != "HEAD") or (status in (301, 302) and method == "POST"):
        method = "GET"
    return bool(location) and business(urljoin(source, location), method)
