"""Bind one existing component call to the response admitted by ObserveGate."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import re
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlsplit

from .. import platform
from ..faults import Fault, driver_gone
from ..province_registry import NAVIGATION_KEY, REQUEST_OUTSIDE_SCOPE, registration
from ..validate import Response
from . import ui
from .entry_remount import ENTRY_COMMIT_WAIT_SECONDS
from .observation import save_bytes
from .transport import ObserveGate, PageTransport, _COMPONENT_JS, _FIND, _bound_component_body

_NAVIGATION_STATUS_LIMIT = 20
GUARD_FAILED = "sampling_browser_guard_failed"
GUARD_REQUEST_GONE = "sampling_browser_guard_request_gone"
ENTRY_STATIC_INTERCEPTION_GONE = "entry_static_interception_gone"
_ENTRY_STATIC_TYPES = frozenset({"Stylesheet", "Script", "Image", "Font", "Media"})
_ENTRY_STATIC_INTERCEPTION_LIMIT = 50
_ENTRY_STATIC_TERMINAL_ERRORS = ("Aborted", "Failed")
_FETCH_RESPONSE_ERROR_CATEGORIES = {
    "Aborted": "aborted", "Failed": "failed", "TimedOut": "timed_out",
    "AccessDenied": "access_denied", "BlockedByClient": "blocked_by_client", "BlockedByResponse": "blocked_by_response",
}
_ASSET_SUFFIX = re.compile(r"\.(css|js|mjs|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|otf|mp[34]|webm|ogg)$", re.IGNORECASE)
_INTERCEPT_COMMANDS = {"Fetch.continueRequest": "allow", "Fetch.failRequest": "intercept", "Fetch.fulfillRequest": "intercept"}
_RECENT_NETWORK_IDS = 2048
_REDIRECT_STATUS = (301, 302, 303, 307, 308)
_INVALID_INTERCEPTION = re.compile(
    r"(?:CDPSession\.send:\s*)?(?:Protocol error \((Fetch\.\w+)\):\s*)?"
    r"(?:-32602\s*:\s*|-32000\s*:\s*)?Invalid Interception ?Id\.?",
    re.IGNORECASE,
)
_CDP_CLOSED = re.compile(
    r"(?:CDPSession\.send:\s*)?(?:Protocol error \([\w.]+\):\s*)?"
    r"(?:(?P<session>(?:CDP )?Session (?:is |has been )?closed(?:\. Most likely the page has been closed)?"
    r"|(?:No )?Session with given id not found)"
    r"|(?P<target>Target (?:is |has been )?closed|Target page, context or browser has been closed"
    r"|Browser has been closed))\.?",
    re.IGNORECASE,
)


def _invalid_interception(method, error):
    match = _INVALID_INTERCEPTION.fullmatch(str(error).strip())
    return (match is not None and (match[1] is None or match[1].lower() == method.lower())
            and getattr(error, "code", None) in (None, -32602, -32000))


def _cdp_error_category(method, error):
    if _invalid_interception(method, error):
        return "invalid_interception_id"
    if match := _CDP_CLOSED.fullmatch(str(error).strip()):
        return match.lastgroup + "_closed"
    return "other"


def _entry_login_route(url, gate):
    login_routes = gate.engine.province.browser.get("login_routes", ("#/outNet", "#/login", "/login", "/signin"))
    return any(value == route or value.startswith(route.rstrip("/") + "/")
               for route in map(str.lower, login_routes)
               for value in (url.path.lower(), "#" + url.fragment.split("?", 1)[0].lower()))


def _entry_static_path_pattern(url):
    # Keep only the path shape and a conventional asset suffix. Path segments
    # can contain IDs too, including matrix parameters and encoded slashes.
    parts = [part for part in url.path.split("/") if part]
    if not parts:
        return "/"
    if len(parts) > 12:
        return "/:part/..."
    pattern = "/:part" * len(parts)
    suffix = _ASSET_SUFFIX.search(unquote(parts[-1]).split(";", 1)[0])
    return pattern + "." + suffix[1].lower() if suffix else pattern


def _cdp_request_url(request):
    url, fragment = request.get("url"), request.get("urlFragment")
    if isinstance(url, str) and isinstance(fragment, str) and "#" not in url:
        return url + "#" + fragment.removeprefix("#")
    return url


def _entry_static_route(event, gate, remount, fact):
    """Prove the route from this Network hop, checking any Fetch URL too."""
    request = event.get("request") or {}
    fetch_url, fetch_method = _cdp_request_url(request), request.get("method")
    if not isinstance(fact.url, str) or not fact.url:
        return None, "network_unobserved"
    if (not fact.frame_id or event.get("frameId") not in (None, "", fact.frame_id)
            or fact.resource_type not in (None, event.get("resourceType"))):
        return None, "network_mismatch"
    if fact.method != "GET" or fetch_method not in (None, "GET"):
        return None, "method"
    try:
        # Consider the recorded URL only after joining this Fetch pause to
        # its Network hop. Either receipt may carry a separate hash route.
        parsed = urlsplit(fact.url)
        destination = parsed
        if request.get("url") not in (None, ""):
            if not isinstance(fetch_url, str) or urldefrag(fetch_url)[0] != urldefrag(fact.url)[0]:
                return None, "network_mismatch"
            destination = urlsplit(fetch_url)
        elif fragment := request.get("urlFragment"):
            if not isinstance(fragment, str):
                return None, "invalid_url"
            destination = parsed._replace(fragment=fragment.removeprefix("#"))
        if f"{parsed.scheme}://{parsed.netloc}" != gate.origin:
            return parsed, "cross_origin"
        if (not parsed.path or parsed.path == remount.path or parsed.path in remount.excluded_paths
                or _entry_login_route(parsed, gate) or _entry_login_route(destination, gate)):
            return parsed, "reserved_route"
        if event.get("responseStatusCode") in _REDIRECT_STATUS:
            for header in event.get("responseHeaders", []):
                if (header["name"].lower() == "location"
                        and _entry_login_route(urlsplit(urljoin(fact.url, header["value"])), gate)):
                    return parsed, "protection"
    except ValueError:
        return None, "invalid_url"
    return parsed, None


def _entry_auxiliary_route(event, gate):
    # Only classify positive facts from this response pause. Do not infer
    # admission from a missing URL, an unsuccessful response or a redirect.
    status = event.get("responseStatusCode")
    if (type(status) is not int or not (200 <= status < 300 or status == 304)
            or event.get("responseErrorReason") is not None):
        return None
    request = event.get("request", {})
    url, method = request.get("url"), request.get("method")
    if not isinstance(url, str) or not isinstance(method, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    path = parsed.path
    if (f"{parsed.scheme}://{parsed.netloc}" != gate.origin or path in gate.dataset_paths
            or path == gate.navigation_request["path"] or path in gate.file_paths
            or path in gate.TELEMETRY_PATHS or path in gate.telemetry_paths or _entry_login_route(parsed, gate)):
        return None
    if path in platform.NATIVE_BACKGROUND_PATHS or path in gate.background_paths:
        return "background"
    if path in platform.GATE_AUTH_PATHS:
        return "auth"
    resource = event.get("resourceType", "").lower()
    if method in ("GET", "HEAD") and resource in platform.GATE_STATIC_TYPES:
        return "document" if resource == "document" else "static"
    return None


class _GuardRequests:
    """Correlate a Fetch pause with terminal events from this CDP session only."""

    def __init__(self):
        self.requests = OrderedDict()

    def started(self, event, attempt, *, entry_assets=False):
        # Redirect hops can reuse a Network ID. Do not lend the next hop's
        # terminal event to a callback waiting on the previous Fetch ID.
        network_id = event.get("requestId")
        previous = self.requests.get(network_id)
        kind = event.get("type")
        static_type = kind in _ENTRY_STATIC_TYPES
        static_start = entry_assets and "redirectResponse" not in event and (static_type or kind is None)
        if previous is not None and (not static_start or previous.started or not (static_type or previous.start_seen)):
            self.requests.pop(network_id).superseded = True
        fact = self._fact(network_id, attempt)
        if fact is not None and entry_assets:
            fact.started = True
            if static_start:
                request = event.get("request") or {}
                fact.frame_id, fact.loader_id = event.get("frameId"), event.get("loaderId")
                fact.url, fact.method, fact.resource_type = _cdp_request_url(request), request.get("method"), kind
        if previous is not None and previous.start_seen is not None:
            previous.start_seen.set()

    def _fact(self, network_id, attempt):
        if not isinstance(network_id, str) or not network_id:
            return None
        fact = self.requests.get(network_id)
        if fact is None:
            self.requests[network_id] = fact = _GuardRequest(attempt)
        self.requests.move_to_end(network_id)
        if len(self.requests) > _RECENT_NETWORK_IDS:
            _, evicted = self.requests.popitem(last=False)
            if evicted.start_seen is not None:
                evicted.start_seen.set()
        return fact

    def paused(self, event, attempt, *, entry_assets=False):
        fact = self._fact(event.get("networkId"), attempt)
        if fact is None:
            return _GuardRequest(attempt)
        if entry_assets and not fact.started and event.get("resourceType") in _ENTRY_STATIC_TYPES and fact.start_seen is None:
            fact.start_seen = asyncio.Event()
        return fact

    def terminal(self, event, attempt, reason):
        if (fact := self._fact(event.get("requestId"), attempt)) is not None:
            fact.termination = fact.termination or reason

    def note_protection(self, event):
        if fact := self.requests.get(event.get("requestId")):
            fact.protected = True

    @staticmethod
    def gone(event, fact, method, error):
        if method not in _INTERCEPT_COMMANDS or isinstance(error, (TimeoutError, asyncio.CancelledError)) or driver_gone(error):
            return None
        status = event.get("responseStatusCode")
        if (fact.superseded or type(status) is int and status >= 400
                or event.get("responseErrorReason") not in (None, "Aborted")):
            return None
        if _invalid_interception(method, error):
            return "invalid_interception_id"
        if status is None and event.get("responseErrorReason") == "Aborted":
            return "fetch_aborted"
        proof = fact.termination
        # Redirect hops share a Network ID. Its completion is not proof that
        # the particular redirect was cancelled; use its Fetch ID for that.
        if status not in _REDIRECT_STATUS:
            return proof
        return proof if proof == "network_cancelled" else None


@dataclass
class _GuardRequest:
    attempt: int | None
    termination: str | None = None
    superseded: bool = False
    frame_id: str | None = None
    loader_id: str | None = None
    protected: bool = False
    started: bool = False
    start_seen: asyncio.Event | None = None
    url: str | None = None
    method: str | None = None
    resource_type: str | None = None


class SampleGate(ObserveGate):
    navigation_event_prefix = "sampling"

    def __init__(self, *args, dataset_paths, **kwargs):
        super().__init__(*args, **kwargs)
        self.dataset_paths = dataset_paths
        self.operation = None
        self.target = None
        self.target_sent = False
        self.period_bound = False
        self.target_sequence = None
        self.scope_rejection_sequence = None
        self._initial_target_path = None
        self.reply = None
        self.failed_request = None
        self.main_timeout = None
        self.main_json = False
        self.ready = asyncio.Event()
        self._target_started = asyncio.Event()
        self.stage = self.navigation_request = self.navigation_registration = None
        self.disclosure_leaf = self.last_disclosure_leaf = None
        self._navigation_status_count = 0
        self.refusal = None

    def configure_navigation(self, engine, stopped):
        self.engine, self.user_stop = engine, stopped
        self.navigation_registration = registration(engine.province.id)

    @asynccontextmanager
    async def navigation(self, stage, request):
        self.stage, self.navigation_request = stage, request
        try:
            self.record(f"{self.navigation_event_prefix}_navigation_intent")
            yield
        finally:
            try:
                await self.wait_idle()
            finally:
                self.stage = self.navigation_request = self.disclosure_leaf = None

    async def open_entry(self, page, url):
        await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)

    def record(self, event, **fields):
        if self.stage:
            fields.setdefault("stage", self.stage)
            fields.update(navigation_stage=self.stage, dataset=self.navigation_request[NAVIGATION_KEY]["dataset"])
        super().record(event, **fields)

    def _allow_navigation_default(self):
        return self.navigation_registration.navigation_default

    async def _navigation_business(self, route, menu, sequence):
        actual = route.request
        wanted = self.navigation_request
        if actual.frame.page != self.page or not actual.frame.url.startswith(self.origin + "/"):
            self.stop(f"{self.navigation_event_prefix}_navigation_left_site")
            return await self._abort(route, menu, sequence)
        path = urlsplit(actual.url).path
        if ((leaf := self.disclosure_leaf) is not None and self.stage == "leaf" and leaf.request is wanted
                and actual.frame == self.page.main_frame
                and leaf.observes(actual.url, actual.method, actual.resource_type, self.origin)
                and self.navigation_registration.same_route(actual.frame.url, wanted["frame"], self.origin)):
            leaf.home_request_seen = True
        is_dataset_path = path in self.dataset_paths
        if is_dataset_path and (self.stage != "leaf" or path != wanted["path"]
                or not self._allow_navigation_default()
                or not self.navigation_registration.same_route(actual.frame.url, wanted["frame"], self.origin)):
            return await self._abort(route, menu, sequence,
                                     reason=f"{self.navigation_event_prefix}_navigation_default_not_sent")

        def allow_business_status(response, business_status, payload):
            gate_registration = self.navigation_registration
            if self.blocked or response.status != 200 or gate_registration is None:
                return False
            exact_match = (path, business_status) in gate_registration.navigation_business_status_allowlist
            if not exact_match and not gate_registration.navigation_tolerate_side_business_status:
                return False
            if self._navigation_status_count >= _NAVIGATION_STATUS_LIMIT:
                self._complete_failure("navigation_tolerated_status_limit")
                return True  # Already classified with the limit reason.
            digest = hashlib.sha256(payload).hexdigest()
            save_bytes(self.instance / "evidence" / digest, payload)
            event = "navigation_business_status_allowed" if exact_match else "navigation_business_status_tolerated"
            self.record(event, sequence=sequence, path=path, http_status=response.status,
                        business_status=business_status, sha256=digest)
            self._navigation_status_count += 1
            return True

        return await super()._business(route, menu, sequence,
                                       allow_business_status=None if is_dataset_path else allow_business_status)

    def begin_operation(self, request=None, *, suppress_initial_defaults=False):
        self.operation = self.target = self.reply = None
        self._initial_target_path = request["path"] if suppress_initial_defaults else None
        self.failed_request = None
        self._navigation_status_count = 0
        self.main_timeout = request.get("_pmos_main_timeout") if request else None
        self.main_json = bool(request and request.get("_pmos_main_json"))
        self.target_sent = False
        self.period_bound = False
        self.target_sequence = None
        self.scope_rejection_sequence = None
        self.ready.clear()
        self._target_started.clear()
        self.passive = False

    async def wait_operation(self, operation, *stops, preparation_stages, extra_preparation_seconds=0):
        started = asyncio.create_task(self._target_started.wait())
        ready = asyncio.create_task(self.ready.wait())
        try:
            phase = (operation, ready, *stops)
            done, _ = await asyncio.wait((*phase, started),
                                         timeout=self.timeout * preparation_stages + self.interval + extra_preparation_seconds,
                                         return_when=asyncio.FIRST_COMPLETED)
            if (started in done or self.target_sent) and not any(task in done for task in phase):
                done, _ = await asyncio.wait(phase, return_when=asyncio.FIRST_COMPLETED)
            return done
        finally:
            started.cancel()
            ready.cancel()

    def expect(self, frame, request):
        self.operation = (frame, request)

    async def component_steps(self, frame, request):
        return request["prepare"]

    def _pre_send_rejection(self, request, path):
        if self.operation is None and path == self._initial_target_path:
            return "production_initial_default_not_sent"
        return None

    def _dataset_event_fields(self):
        return {}

    def _record_target_selected(self, sequence, path):
        pass

    def _target_matches(self, request, frame, bound_frame, expected):
        return _matches(request, frame, bound_frame, expected)

    def _record_dataset_rejection(self, sequence, reason, frame_matches=None):
        if self._initial_target_path is None:
            return
        try:
            self.record("production_dataset_request_rejected", sequence=sequence, reason=reason,
                        operation_phase="call" if self.operation is not None else "preparation",
                        frame_matches=frame_matches, target_selected=self.target is not None,
                        **self._dataset_event_fields())
        except ValueError:
            pass  # record() has already stopped the gate. The route still needs to be aborted.

    async def _business(self, route, menu, sequence):
        if self.stage:
            return await self._navigation_business(route, menu, sequence)
        if not self.passive and not self.closed:
            request = route.request
            frame = request.frame
            path = urlsplit(request.url).path
            origin = urlsplit(frame.url)
            if frame.page != self.page or f"{origin.scheme}://{origin.netloc}" != self.origin:
                self.stop("sampling_other_page_request", block=False)
            elif reason := self._pre_send_rejection(request, path):
                self._record_dataset_rejection(sequence, reason, frame == self.operation[0] if self.operation else None)
                return await self._abort(route, menu, sequence, reason=reason)
            elif path in self.dataset_paths or path == self._initial_target_path:
                if self.operation is None:
                    reason = "sampling_data_before_call"
                    self.stop(reason, block=False)
                    self._record_dataset_rejection(sequence, reason)
                else:
                    bound_frame, bound_request = self.operation
                    if self.target is not None or not self._target_matches(request, frame, bound_frame, bound_request):
                        same_frame = frame == bound_frame
                        unbound_rejection = self.target is None and same_frame and request.method == bound_request["method"]
                        duplicate_rejection = self.target is not None and self._initial_target_path == path
                        if path == bound_request["path"] and (unbound_rejection or duplicate_rejection):
                            self.scope_rejection_sequence = sequence
                        self.stop(REQUEST_OUTSIDE_SCOPE, block=False)
                        self._record_dataset_rejection(sequence, REQUEST_OUTSIDE_SCOPE, same_frame)
                    else:
                        self.target = request
                        self.target_sequence = sequence
                        try:
                            self._record_target_selected(sequence, path)
                        except ValueError:
                            pass  # The failed evidence write closes the gate before forwarding.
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
            self.period_bound = response.status == 200 and bool(self.operation[1].get("_pmos_period_matcher"))
            if self.period_bound:
                self.record("component_period_matched", sequence=self.target_sequence,
                            source_sha256=hashlib.sha256(payload).hexdigest(), **self.menu)
            self.reply = Response(response.status, response.headers.get("content-type", ""), payload)
            self.ready.set()

    def _business_finished(self, request, outcome, observed):
        if outcome in ("unknown", "stopped") and self.failed_request is None:
            self.failed_request = (outcome, observed)
            self.ready.set()

    def result_fault(self, fallback):
        if self.failed_request is None:
            return Fault(self.reason or fallback, "unknown", unsent=not self.target_sent and not self.blocked)
        outcome, observed = self.failed_request
        category = "network" if outcome == "unknown" else "site_data" if observed.response_complete and not self.blocked else "unknown"
        return Fault(self.reason or observed.reason or fallback, category, unsent=not self.target_sent and not self.blocked,
                     http_status=observed.http_status, business_status=observed.business_status)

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
    period_matcher = expected.get("_pmos_period_matcher")
    if period_matcher and not _bound_component_body(request, period_matcher):
        return False
    query = parse_qs(parsed.query, keep_blank_values=True)
    return all(query.get(key) == [value] for key, value in expected.get("required_native_query", {}).items())


class ComponentSampler(PageTransport):
    """Use the existing component preparation and call, with an audited response."""
    def __init__(self, page, province, gate):
        super().__init__(page, province.origin, None, province.policy.request_timeout_seconds, province.scripts())
        self.sample_gate = gate
        self.select_frame = None

    async def prepare_component(self, request):
        frame = (await self.select_frame(request) if self.select_frame
                 else await ui.ensure_frame(self.page, request, self.timeout))
        parsed = urlsplit(frame.url)
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin:
            raise Fault("sampling_frame_not_same_origin", "local", unsent=True)
        if request.get("prepare"):
            await self._prepare(frame, await self.sample_gate.component_steps(frame, request))
        return frame

    async def invoke(self, request):
        frame = await self.prepare_component(request)
        for condition in request.get("preflight", []):
            await self._wait_for(frame, condition, "preflight_condition_unmet")
        target = {"component": request["component"], "match": request.get("match")}
        await self._wait_for(frame, target, "component_missing")
        if self.sample_gate.closed:
            return
        directory = request.get("_pmos_directory_scan")
        if directory is not None:
            from ..directory_scan import MODEL_MISMATCH

            # Apply only the reviewed native model values, then read them back
            # before the target is armed. A model mutation that triggers a
            # query cannot consume the target identity in preparation.
            await frame.evaluate(_DIRECTORY_PREPARE_JS, {**target, "set": directory["model"]})
            if not await frame.evaluate(_DIRECTORY_CHECK_JS, directory):
                raise Fault(MODEL_MISMATCH, "local")
            if self.sample_gate.closed:
                return
        self.sample_gate.expect(frame, request)
        await self.invoke_component(frame, {**target, "set": {} if directory else request.get("set", {}),
                                            "call": request["call"], "args": request.get("args", [])})

    async def invoke_component(self, frame, args):
        await frame.evaluate(_COMPONENT_JS, args)

    async def directory_view(self, config):
        frame, request = self.sample_gate.operation
        registration = self.sample_gate.navigation_registration
        if registration.same_route(frame.url, request["frame"], self.origin):
            value = await frame.evaluate(_DIRECTORY_VIEW_JS, config)
            if registration.same_route(frame.url, request["frame"], self.origin):
                return value

    async def file_view(self, frame, config):
        return await frame.evaluate(_DIRECTORY_VIEW_JS, config)


_DIRECTORY_PREPARE_JS = "args => {" + _FIND + """
  const vm = pmosOne(args.component, args.match);
  pmosSet(vm, args.set);
  return vm.$nextTick ? vm.$nextTick().then(() => true) : true;
}"""

_DIRECTORY_READER_JS = """
  const read = (target, path) => path.split('.').reduce((value, key) => value?.[key], target);
  const model = Object.fromEntries(Object.keys(args.model).map(path => [path, read(vm, path)]));
"""

_DIRECTORY_CHECK_JS = "args => {" + _FIND + """
  const vm = pmosOne(args.component, args.match);
""" + _DIRECTORY_READER_JS + """
  return Object.keys(args.model).every(path => JSON.stringify(model[path]) === JSON.stringify(args.model[path]));
}"""

_DIRECTORY_VIEW_JS = "args => {" + _FIND + """
  const vm = pmosOne(args.component, args.match);
""" + _DIRECTORY_READER_JS + """
  if (!vm.$el?.isConnected || !vm.$el.getClientRects().length ||
      [...vm.$el.querySelectorAll('.el-loading-mask')].some(e => e.getClientRects().length &&
                                                              getComputedStyle(e).visibility !== 'hidden')) return null;
  const rows = read(vm, args.fields.rows);
  const limit = args.page_size ?? 10000;
  if (!Array.isArray(rows) || rows.length > limit) return null;
  const result = {model, rows: rows.map(row => args.id_fields.map(field => read(row, field)))};
  for (const key of ['page', 'size', 'total']) if (args.fields[key]) result[key] = read(vm, args.fields[key]);
  return result;
}"""


@asynccontextmanager
async def guard_browser(page, gate, *, all_redirects=False):
    """Refuse redirects that would evade a budget slot and expose requests to routing."""
    def owns_worker(worker):
        parsed = urlsplit(worker.url)
        return f"{parsed.scheme}://{parsed.netloc}" == gate.origin

    if any(owns_worker(worker) for worker in page.context.service_workers):
        raise ValueError("sampling_active_service_worker")

    registration = getattr(gate, "navigation_registration", None)
    gone_limit = getattr(registration, "production_guard_request_gone_limit", None)
    request_gone = getattr(gate, "browser_guard_request_gone", None) if gone_limit is not None else None
    entry_idle = getattr(gate, "browser_guard_entry_idle", None) if request_gone is not None else None
    network = _GuardRequests() if request_gone is not None else None
    remount_enabled = (entry_idle is not None and not all_redirects
                       and registration.production_entry_remount_max_seconds is not None)

    def active_remount():
        return gate.entry_remount if remount_enabled and gate.stage == "entry" else None

    def request_attempt():
        return None if getattr(gate, "entry_draining", False) else gate.attempt

    def stop_context():
        # ObserveGate.__aexit__ sets closed/stopped even on a normal exit.
        reason = gate.reason
        return reason, gate.scope_rejection_sequence if reason == REQUEST_OUTSIDE_SCOPE else None

    def report_failure(phase, method, error, *, request_id=None, stop=(None, None), invalidated=False, facts=None):
        reason, sequence = stop
        cleanup = reason is not None or invalidated
        event = "sampling_browser_guard_cleanup_error" if cleanup else GUARD_FAILED
        if not cleanup:
            gate.stop(event, source="browser_guard")
        try:
            gate.record(event, guard_phase=phase, cdp_method=method, error_type=type(error).__name__,
                        request_id=request_id, stop_reason=reason, stop_sequence=sequence,
                        **({"error_category": _cdp_error_category(method, error)} if network is not None else {}),
                        **(facts or {}))
        except ValueError:
            pass  # record() already stops the gate if evidence cannot be written.

    try:
        session = await page.context.new_cdp_session(page)
    except Exception as error:
        report_failure("intercept", "new_cdp_session", error)
        raise ValueError("sampling_browser_guard_unavailable") from None

    async def handle(event, prior_stop, fact, stage, remount):
        request_id = None
        failure_facts = {}

        def owns_entry_document():
            return (remount is not None and remount is active_remount()
                    and fact.attempt is not None and fact.attempt == gate.attempt and not fact.superseded
                    and remount.document_pause(event) and not (gate.browser_guard_redirects or gate.refusal))

        def static_gate_idle(method):
            return gate.browser_guard_entry_static_idle(redirect_refusal=method == "Fetch.failRequest")

        def owns_static_pause(method):
            return (remount is active_remount() and network.requests.get(event.get("networkId")) is fact
                    and not fact.superseded and not fact.protected
                    and static_gate_idle(method))

        def note_static_frame():
            frame_id = event.get("frameId") or fact.frame_id
            loader_id = fact.loader_id if fact.frame_id == frame_id else None
            document = remount.asset_document(frame_id, loader_id)
            frame = remount.asset_frame(frame_id, document)
            failure_facts.update(frame_id=frame_id, asset_frame=frame, asset_document=document, loader_id=loader_id,
                                 entry_commit=remount.document_commit,
                                 old_frame_detached=frame == "old_child" and frame_id in remount.detached_old_children)
            return frame, frame_id, loader_id

        async def entry_static_gone(method, error):
            status, response_error = event.get("responseStatusCode"), event.get("responseErrorReason")
            has_headers = event.get("responseHeaders") not in (None, [])
            response_pause = status is not None or response_error is not None or has_headers
            terminal = status is None and not has_headers and response_error in _ENTRY_STATIC_TERMINAL_ERRORS
            frame_id = event.get("frameId")
            failure_facts["fetch_stage"] = "response" if response_pause else "request"
            if response_error is not None:
                failure_facts["response_error_category"] = (_FETCH_RESPONSE_ERROR_CATEGORIES.get(response_error, "other")
                                                             if isinstance(response_error, str) else "other")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + min(ENTRY_COMMIT_WAIT_SECONDS, gate.timeout)
            parsed, refused = _entry_static_route(event, gate, remount, fact)
            note_static_frame()
            if parsed is not None:
                failure_facts["path_pattern"] = _entry_static_path_pattern(parsed)
            ordinary_response = type(status) is int and 100 <= status < 400 and response_error is None
            if (isinstance(error, TimeoutError) or driver_gone(error) or fact.protected
                    or (response_pause and not (ordinary_response or terminal))):
                failure_facts["entry_static_check"] = "protection_or_invalid_pause"
                return False
            if not static_gate_idle(method):
                failure_facts["entry_static_check"] = "gate_not_idle"
                return None  # Existing business and protection rules still apply.
            if (not fact.started and fact.start_seen is not None and (not frame_id or remount.has_asset_frame(frame_id)
                    or remount.document_id is not None)):
                # At the request stage Chromium can publish the Network start
                # after Fetch pauses. Keep the same fact until it arrives.
                try:
                    async with asyncio.timeout_at(deadline):
                        await fact.start_seen.wait()
                except TimeoutError:
                    pass
                parsed, refused = _entry_static_route(event, gate, remount, fact)
                if parsed is not None:
                    failure_facts["path_pattern"] = _entry_static_path_pattern(parsed)
                if not owns_static_pause(method):
                    note_static_frame()
                    failure_facts["entry_static_check"] = "proof_changed"
                    return False
            if fact.superseded:
                failure_facts["entry_static_check"] = "network_superseded"
                return None
            if refused is not None:
                failure_facts["entry_static_check"] = refused
                return None  # Preserve the prior handling of unproved routes.
            frame, frame_id, loader_id = note_static_frame()
            if not owns_static_pause(method):
                failure_facts["entry_static_check"] = "proof_changed"
                return False
            if frame == "unknown" and remount.document_id is not None and loader_id:
                # A new child's frame event can arrive after both its Network
                # start and the main commit. Use the same deadline for both.
                ready = await remount.wait_asset_frame(frame_id, loader_id, deadline)
                frame, _, _ = note_static_frame()
                if not owns_static_pause(method):
                    failure_facts["entry_static_check"] = "proof_changed"
                    return False
                if not ready:
                    failure_facts["entry_static_check"] = "frame_wait_timeout"
                    return False
            if frame == "unknown":
                failure_facts["entry_static_check"] = "frame_unverified"
                return False  # No evidence that the pause belongs to this page.
            if terminal and failure_facts["asset_document"] != "old":
                failure_facts["entry_static_check"] = "terminal_document_unverified"
                return False
            remount.static_interceptions_gone += 1
            failure_facts.update(count=remount.static_interceptions_gone, limit=_ENTRY_STATIC_INTERCEPTION_LIMIT)
            if remount.static_interceptions_gone > _ENTRY_STATIC_INTERCEPTION_LIMIT:
                failure_facts["entry_static_check"] = "limit"
                return False
            try:
                gate.record(ENTRY_STATIC_INTERCEPTION_GONE, request_id=request_id, cdp_method=method,
                            guard_phase=_INTERCEPT_COMMANDS[method], error_category="invalid_interception_id",
                            **failure_facts)
            except ValueError:
                pass  # record() already stops the gate on an evidence failure.
            return True

        async def classify(method, error):
            if network is None or gate.closed and gate.reason != GUARD_REQUEST_GONE:
                return False
            proof = network.gone(event, fact, method, error)
            category = _cdp_error_category(method, error)
            evidence = {"termination": proof}
            if (remount_enabled and stage == "entry" and method in ("Fetch.continueRequest", "Fetch.failRequest")
                    and category == "invalid_interception_id"):
                failure_facts.update(resource_type=event.get("resourceType"), network_id=event.get("networkId"),
                                     frame_id=event.get("frameId"), http_status=event.get("responseStatusCode"))
                if remount is not None:
                    failure_facts["navigation_id"] = remount.navigation_id
            if (remount is not None and remount is active_remount() and category == "invalid_interception_id"
                    and method in ("Fetch.continueRequest", "Fetch.failRequest")
                    and event.get("resourceType") in _ENTRY_STATIC_TYPES):
                tolerated = await entry_static_gone(method, error)
                if tolerated is not None:
                    return tolerated
                proof = network.gone(event, fact, method, error)
                evidence.update(failure_facts, termination=proof)
            if (remount is not None and method == "Fetch.continueRequest" and proof is not None
                    and (signal := remount.cancellation_signal(event.get("networkId"))) is not None
                    and event.get("responseStatusCode") not in _REDIRECT_STATUS):
                gate.record("sampling_browser_guard_cleanup_error", guard_phase="allow", cdp_method=method,
                            request_id=request_id, error_category=category, termination=signal,
                            navigation_id=remount.navigation_id)
                return True
            if (remount_enabled and stage == "entry" and event.get("resourceType") == "Document"
                    and (remount is not None or proof == "invalid_interception_id")):
                if method != "Fetch.continueRequest" or proof != "invalid_interception_id" or not owns_entry_document():
                    return False
                failure_facts["entry_document"] = True
                if entry_idle():
                    commit = remount.document_commit
                    if commit == "pending":
                        # Keep the attempt on the navigation receipts. Reuse
                        # the entry drain for every route that has not sent.
                        gate.begin_entry_drain(preserve_attempt=True)
                        try:
                            gate.record("production_entry_document_commit_wait", request_id=request_id, **failure_facts)
                        except ValueError:
                            return False
                        commit = await remount.wait_document_commit()
                    failure_facts["entry_commit"] = commit
                    if (commit != "matched" or not owns_entry_document() or not entry_idle()
                            or gate.closed and gate.reason != GUARD_REQUEST_GONE):
                        return False
                elif (remount.document_commit == "mismatch" or not remount.managed_reload
                      or not gate.browser_guard_entry_settling(remount)):
                    return False
                # The managed reload's legacy branch can settle a separately
                # proven old request. Its charge prevents an unsent result.
                evidence.update(failure_facts, entry_route_category="document", entry_remount=remount.managed_reload,
                                path=remount.path,
                                network_termination=fact.termination)
            elif (entry_idle is not None and stage == gate.stage == "entry"
                    and method == "Fetch.continueRequest" and fact.attempt is not None and not fact.superseded
                    and category not in ("session_closed", "target_closed") and not driver_gone(error)
                    and not isinstance(error, TimeoutError) and (route_kind := _entry_auxiliary_route(event, gate))
                    and entry_idle()):
                evidence["entry_route_category"] = route_kind
            elif proof is None or (remount is not None and remount.managed_reload and proof == "invalid_interception_id"
                                   and fact.termination != "network_cancelled"):
                # During a reload an expired ID on a non-auxiliary route is
                # not evidence that no business request escaped.
                return False
            request_gone(fact.attempt, guard_phase=_INTERCEPT_COMMANDS[method], cdp_method=method, error_type=type(error).__name__,
                         request_id=request_id, error_category=category, **evidence)
            return True

        try:
            request_id = event["requestId"]
            capture = getattr(gate, "file_capture", None)
            if capture is not None and await capture.capture(session, event, classify if network is not None else None):
                return
            request = event.get("request") or {}
            if (remount is not None and event.get("resourceType") in _ENTRY_STATIC_TYPES
                    and event.get("responseStatusCode") in _REDIRECT_STATUS
                    and (not request.get("url") or not request.get("method"))):
                # An incomplete redirect is still denied before a follow-up.
                # If its Fetch ID is gone, the static classifier can verify it.
                redirect = True
            else:
                redirect = (event.get("responseStatusCode") in _REDIRECT_STATUS
                            if all_redirects else _business_redirect(event, gate))
        except Exception as error:
            report_failure("intercept", "Fetch.requestPaused", error, request_id=request_id)
            return

        stop = prior_stop if prior_stop[0] is not None else stop_context()
        if redirect:
            # Do not let another business request out while the redirect
            # refusal is pending. Preserve the old immediate stop for provinces
            # without the terminal-request policy.
            if network is None:
                if stop[0] is None:
                    gate.stop("sampling_redirect_refused")
            else:
                gate.browser_guard_redirects += 1
            try:
                if await command_for(event, classify, stop, "Fetch.failRequest", {"errorReason": "BlockedByClient"},
                                     redirect=True, facts=failure_facts):
                    if network is not None and stop[0] in (None, GUARD_REQUEST_GONE):
                        gate.stop("sampling_redirect_refused")
            finally:
                if network is not None:
                    gate.browser_guard_redirects -= 1
            return
        await command_for(event, classify, stop, "Fetch.continueRequest", {}, facts=failure_facts)

    async def command_for(event, classify, prior_stop, method, params, *, redirect=False, facts):
        request_id = event["requestId"]
        try:
            await session.send(method, {"requestId": request_id, **params})
        except Exception as error:
            # An earlier stop still owns cleanup. A redirect's own stop
            # must not hide a genuine failure to refuse that hop.
            prior = prior_stop if redirect or prior_stop[0] is not None else stop_context()
            invalidated = (event.get("responseErrorReason") == "BlockedByClient"
                           and event.get("responseStatusCode") is None)
            if prior[0] in (None, GUARD_REQUEST_GONE):
                was_blocked = gate.blocked
                if await classify(method, error):
                    return False
                # The soft stop is not proof about any other active request.
                prior = stop_context() if gate.blocked and not was_blocked else (None, None)
                if redirect and network is not None:
                    gate.stop("sampling_redirect_refused")
            report_failure(_INTERCEPT_COMMANDS[method], method, error, request_id=request_id, stop=prior,
                           invalidated=invalidated and method == "Fetch.continueRequest", facts=facts)
            return False
        return True

    def paused(event):
        remount = active_remount()
        fact = network.paused(event, request_attempt(), entry_assets=remount is not None) if network is not None else None
        gate._spawn(handle(event, stop_context(), fact, gate.stage, remount))

    def request_started(event):
        if network is not None:
            network.started(event, request_attempt(), entry_assets=remount_enabled)
        if remount := active_remount():
            remount.request_started(event)
        capture = getattr(gate, "file_capture", None)
        if capture is not None:
            capture.observe(event)

    def loading_failed(event):
        if remount_enabled and (event.get("blockedReason") or event.get("corsErrorStatus")):
            network.note_protection(event)
        remount = active_remount()
        if remount:
            remount.request_ended(event, failed=True)
            remount.asset_ended(event)
        if event.get("canceled") is True or (remount and remount.cancellation_signal(event.get("requestId"))):
            network.terminal(event, request_attempt(), "network_cancelled")

    def loading_finished(event):
        network.terminal(event, request_attempt(), "network_finished")
        if remount := active_remount():
            remount.request_ended(event)
            remount.asset_ended(event)

    def asset_ended(event):
        if remount := active_remount():
            remount.asset_ended(event)

    def response_received(event):
        status = event.get("response", {}).get("status")
        if type(status) is int and status >= 400:
            network.note_protection(event)
        if (remount := active_remount()) and remount.response(event):
            record_commit(remount)

    def data_received(event):
        if remount := active_remount():
            remount.data_received(event)

    def frame_navigated(event):
        if (remount := active_remount()) and remount.frame_navigated(event):
            record_commit(remount)

    def frame_detached(event):
        if remount := active_remount():
            remount.frame_detached(event)

    def record_commit(remount):
        try:
            gate.record("production_entry_navigation_committed", navigation_id=remount.navigation_id,
                        network_id=remount.document_id, frame_id=remount.frame_id)
        except ValueError:
            pass  # Evidence writes already stop the gate.

    async def cleanup_command(method, params=None):
        try:
            await session.send(method, params)
        except Exception as error:
            report_failure("cleanup", method, error, stop=stop_context())

    def started_worker(worker):
        if owns_worker(worker):
            gate.stop("sampling_active_service_worker")

    session.on("Fetch.requestPaused", paused)
    page.context.on("serviceworker", started_worker)
    file_enabled = bool(getattr(gate, "file_paths", ()))
    network_enabled = file_enabled or network is not None
    network_callbacks = []
    try:
        try:
            await session.send("Network.setBypassServiceWorker", {"bypass": True})
            if network_enabled:
                network_callbacks.append(("Network.requestWillBeSent", request_started))
                if network is not None:
                    network_callbacks.extend((("Network.loadingFailed", loading_failed), ("Network.loadingFinished", loading_finished)))
                if remount_enabled:
                    network_callbacks.extend((("Network.responseReceived", response_received), ("Network.dataReceived", data_received),
                                              ("Network.requestServedFromCache", asset_ended),
                                              ("Page.frameNavigated", frame_navigated), ("Page.frameDetached", frame_detached)))
                for name, callback in network_callbacks:
                    session.on(name, callback)
                await session.send("Network.enable", {"maxPostDataSize": 65536} if remount_enabled else None)
                if remount_enabled:
                    await session.send("Page.enable")
            if file_enabled:
                await session.send("Network.setCacheDisabled", {"cacheDisabled": True})
            await session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Response"}]})
        except Exception:
            raise ValueError("sampling_browser_guard_unavailable") from None
        if file_enabled:
            gate.file_cdp = session
        if remount_enabled:
            gate.entry_remount_cdp = session
        yield
    finally:
        if remount_enabled:
            gate.entry_remount_cdp = None
        if file_enabled:
            gate.file_cdp = None
        method = "serviceworker.remove_listener"
        try:
            page.context.remove_listener("serviceworker", started_worker)
            await cleanup_command("Fetch.disable")
            if file_enabled:
                await cleanup_command("Network.setCacheDisabled", {"cacheDisabled": False})
            if network_enabled:
                await cleanup_command("Network.disable")
            if remount_enabled:
                await cleanup_command("Page.disable")
            await cleanup_command("Network.setBypassServiceWorker", {"bypass": False})
            method = "Fetch.requestPaused.remove_listener"
            session.remove_listener("Fetch.requestPaused", paused)
            for name, callback in network_callbacks:
                session.remove_listener(name, callback)
            method = "wait_idle"
            await gate.wait_idle()
        except Exception as error:
            report_failure("cleanup", method, error, stop=stop_context())
        finally:
            try:
                await session.detach()
            except Exception as error:
                report_failure("detach", "detach", error, stop=stop_context())


def _business_redirect(event, gate):
    status = event.get("responseStatusCode")
    if status not in _REDIRECT_STATUS:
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
