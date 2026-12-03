"""Send one dataset request through the logged-in page.

Three transports cover every adapted PMOS report so far:

``fetch``      Replay the page's own request *template* (frame + gateway headers
               such as X-Token/CurrentRoute, captured when the human or the page
               made the same call) with a new body, via ``fetch`` inside that
               frame. Cookies are sent by the browser. Used for exports/APIs
               whose headers stay valid across bodies (Shanxi).
``component``  Set parameters on the report's own Vue component and call its
               query method, then read the network response it triggers. The
               front end computes every token/signature itself (Liaoning).
``native``     Call a function of the page's own webpack bundle (``module`` id,
               ``export`` name, ``args``) and read the response it triggers.
               The site's file helper adds its own SSO exchange and signature;
               used for disclosure attachments (Shanxi, Liaoning).
``ui``         Fill the report form like a human (date input, selects), click
               查询 and, for exports, 导出; keep the query response or the
               downloaded file (Anhui). ``list`` reads an article listing page
               (table + el-pagination) into JSON; ``record`` opens one article
               dialog and returns each attachment it offers (or its images, or
               its text when it has neither) as parts of one response.

``component``, ``native`` and ``ui`` open the report frame through the site
menu (``request.menu``) or ``request.open_url`` when it is not already open.
While a component or native call runs, the page's own "save file" anchor
clicks and ``window.open`` are suppressed, so nothing lands in the browser's
download folder or opens a tab; the bytes come from the network response.

Templates hold auth headers in memory only; they are never written to disk.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .. import platform
from ..faults import DriverLost, Fault, driver_gone
from ..validate import CAPTURE_TYPE, Response
from . import challenge, finereport, ui

MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_CHROMIUM_ERROR_CODE = re.compile(r"(?:^|:\s+)(net::ERR_[A-Z][A-Z0-9_]{0,63})(?=\s|$)")
SITE_SERVICE_UNAVAILABLE = "site_service_unavailable"
_FREQUENT_ACCESS = re.compile(r"访问频繁|访问过于频繁|请求过于频繁|请求太频繁|too many requests", re.I)


def _matches_request_body(request, expected: dict | None) -> bool:
    """Opt-in exact payload binding: ignore an older automatic query's response."""
    if not expected:
        return True
    try:
        body = request.post_data_json
        for path, wanted in expected.items():
            value = body
            for part in path.split("."):
                if not isinstance(value, dict) or part not in value:
                    return False
                value = value[part]
            if value != wanted:
                return False
        return True
    except Exception:
        return False


def _bound_component_body(request, required):
    # Compare typed JSON, including all nested filter fields if specified.
    # A boolean page or a nested boolean in place of a numeric filter is different.
    try:
        body = request.post_data_json
        for path, wanted in required.items():
            value = body
            for key in path.split("."):
                value = value[key]
            if json.dumps(value, sort_keys=True, allow_nan=False) != json.dumps(wanted, sort_keys=True, allow_nan=False):
                return False
        return bool(required)
    except Exception:
        # Playwright can fail to decode opaque native payloads. Abort the route.
        return False


_FETCH_JS = """async args => {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), args.timeout);
  try {
    const init = {method: args.method, headers: args.headers, credentials: 'include',
                  redirect: 'error', cache: 'no-store', signal: controller.signal};
    if (args.body !== null) init.body = args.body;
    const response = await fetch(args.url, init);
    const bytes = new Uint8Array(await response.arrayBuffer());
    if (bytes.length > args.limit) throw new Error('response_size_limit');
    let raw = '';
    for (let i = 0; i < bytes.length; i += 16384) raw += String.fromCharCode(...bytes.subarray(i, i + 16384));
    return {status: response.status, contentType: response.headers.get('content-type') || '', base64: btoa(raw)};
  } finally { clearTimeout(timer); }
}"""

# Vue 2 component lookup shared by the component scripts: by component name
# (case-insensitive; "*" = any name) and optional exact field values, e.g.
# {"viewId": "<menu guid>"} or {"queryUrl": "<the path it queries>"}; "*function" = any
# function, for a view that has no name and no field of its own to tell it by.
_FIND = """
  const pmosFind = (name, match) => {
    const roots = [...document.querySelectorAll('*')].map(e => e.__vue__).filter(Boolean);
    const seen = new Set(), found = [];
    const walk = v => { if (!v || seen.has(v)) return; seen.add(v);
      if (v.$options && (name === '*' || String(v.$options.name || '').toLowerCase() === name.toLowerCase())
          && Object.entries(match || {}).every(([k, x]) => x === '*function' ? typeof v[k] === 'function'
                                                                             : JSON.stringify(v[k]) === JSON.stringify(x))) found.push(v);
      (v.$children || []).forEach(walk); };
    roots.forEach(r => walk(r.$root || r));
    return found;
  };
  const pmosOne = (name, match) => {
    const found = pmosFind(name, match);
    if (found.length !== 1) throw new Error(found.length ? 'component_ambiguous' : 'component_missing');
    return found[0];
  };
  const pmosSet = (vm, values) => {
    for (const [path, value] of Object.entries(values || {})) {
      const keys = path.split('.'); let target = vm;
      for (const key of keys.slice(0, -1)) {
        if (target[key] === undefined || target[key] === null) throw new Error('component_param_missing');
        target = target[key];
      }
      target[keys[keys.length - 1]] = value;
    }
  };
"""

_INSPECT_JS = "args => {" + _FIND + """
  const vm = pmosOne(args.component, args.match);
  return {queryParam: JSON.parse(JSON.stringify(vm.queryParam === undefined ? null : vm.queryParam)),
          methods: Object.keys((vm.$options && vm.$options.methods) || {})};
}"""

_COMPONENT_JS = "args => {" + _FIND + """
  const vm = pmosOne(args.component, args.match);
  pmosSet(vm, args.set);
  if (typeof vm[args.call] !== 'function') throw new Error('component_method_missing');
  const result = vm[args.call](...(args.args || []));
  if (result && typeof result.catch === 'function') result.catch(() => {});
  return true;
}"""

_CHECK_JS = "cond => {" + _FIND + """
  const found = pmosFind(cond.component, cond.match);
  return found.length === 1
    && Object.entries(cond.equals || {}).every(([k, x]) => JSON.stringify(found[0][k]) === JSON.stringify(x));
}"""

# One ``prepare`` step: set fields, emit on the page's event bus, call a method.
_STEP_JS = "async step => {" + _FIND + """
  const vm = pmosOne(step.component, step.match);
  if (step.set) pmosSet(vm, step.set);
  if (step.emit !== undefined) {
    const bus = vm[step.bus || '$EventBus'];
    if (!bus || typeof bus.$emit !== 'function') throw new Error('component_bus_missing');
    bus.$emit(step.emit, step.payload);
  }
  if (step.call !== undefined) {
    if (typeof vm[step.call] !== 'function') throw new Error('component_method_missing');
    const result = vm[step.call](...(step.args || []));
    if (step.await) await result;
    else if (result && typeof result.catch === 'function') result.catch(() => {});
  }
  return true;
}"""


# Installed once per frame; active only while window.__pmosQuietUntil lies ahead.
# While a PMOS call runs, the page's "save file" click is suppressed and the
# Blob it was about to save is handed to PMOS instead: the site builds it from
# its own arraybuffer response, which CDP's response.body() can corrupt for
# charset-labelled binary exports (Shanxi production saves the download for
# the same reason).
_QUIET_JS = """ms => {
  if (window.__pmosQuietInstalled !== 3) {
    const quiet = () => (window.__pmosQuietUntil || 0) > Date.now();
    const blobs = new Map();
    const create = URL.createObjectURL;
    URL.createObjectURL = function (object) {
      const url = create.apply(this, arguments);
      if (quiet() && object instanceof Blob) {
        blobs.set(url, object);
        while (blobs.size > 4) blobs.delete(blobs.keys().next().value);
      }
      return url;
    };
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (quiet() && (this.hasAttribute('download') || /^blob:|^data:/.test(this.href || ''))) {
        const blob = blobs.get(this.href), name = this.getAttribute('download') || '';
        if (blob) {
          blobs.delete(this.href);
          // The page never revokes its download URLs: each file stayed in the
          // renderer for good. The Blob object itself stays readable here.
          try { URL.revokeObjectURL(this.href); } catch (e) {}
          window.__pmosBlob = {pending: true, name};
          blob.arrayBuffer().then(buffer => {
            const bytes = new Uint8Array(buffer); let raw = '';
            for (let i = 0; i < bytes.length; i += 16384) raw += String.fromCharCode(...bytes.subarray(i, i + 16384));
            window.__pmosBlob = {name, size: bytes.length, base64: btoa(raw)};
          }, () => { window.__pmosBlob = {name, error: 'blob_read_failed'}; });
        }
        return;
      }
      return click.apply(this, arguments);
    };
    const open = window.open;
    window.open = function () { return quiet() ? null : open.apply(this, arguments); };
    window.__pmosQuietInstalled = 3;
  }
  window.__pmosQuietUntil = Date.now() + ms;
  return true;
}"""

_NATIVE_RESOLVE = """
  if (typeof window.__pmosRequire !== 'function') {
    const chunks = window.webpackJsonp;
    if (!chunks || typeof chunks.push !== 'function') throw new Error('webpack_runtime_missing');
    const id = 'pmos_require_' + Date.now();
    chunks.push([[], {[id]: (module, exports, require) => { window.__pmosRequire = require; }}, [[id]]]);
    if (typeof window.__pmosRequire !== 'function') throw new Error('webpack_require_unavailable');
  }
  let exported;
  try { exported = window.__pmosRequire(args.module); } catch (e) { throw new Error('native_module_missing'); }
  const fn = args.export ? (exported && (exported[args.export] || (exported.default || {})[args.export]))
                         : (exported && (exported.default || exported));
  if (typeof fn !== 'function') throw new Error('native_export_missing');
"""

_NATIVE_JS = "args => {" + _NATIVE_RESOLVE + """
  const result = fn(...(args.args || []));
  if (result && typeof result.catch === 'function') result.catch(() => {});
  return true;
}"""

# Preflight only: the helper must already be loaded in this frame. A module of
# a lazily loaded chunk (Shanxi's file helper 63a1 arrives with the announcement
# dialog) is missing until the page itself loads it.
_NATIVE_PROBE_JS = "args => {" + _NATIVE_RESOLVE + "  return true;\n}"


class _Expect:
    """``page.expect_response`` / ``expect_download`` without Playwright's Waiter.

    The Waiter sends ``__waitInfo__`` messages that expect no reply, yet the
    1.63 Python client keeps each one's callback (with its stack) in the
    connection and the driver never answers: two leaked per wait, for the life
    of the connection (654 after 327 Shanxi calls). A plain listener for the
    duration of the wait leaves nothing behind.
    """

    def __init__(self, page, event: str, predicate=None, *, timeout: float):
        self.page, self.event, self.timeout = page, event, timeout / 1000
        self.predicate = predicate or (lambda value: True)

    def _on(self, value) -> None:
        if self.future.done():
            return
        try:
            if self.predicate(value):
                self.future.set_result(value)
        except Exception as exc:
            self.future.set_exception(exc)

    def _close(self) -> None:
        self.page.remove_listener(self.event, self._on)
        if not self.future.done():
            self.future.cancel()

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        self.future, self.deadline = loop.create_future(), loop.time() + self.timeout
        self.page.on(self.event, self._on)
        return self

    async def __aexit__(self, exc_type, *exc):
        if exc_type is not None:
            self._close()
        return False

    @property
    def value(self):
        """Awaitable, like Playwright's: the first matching event within the timeout."""
        return self._value()

    async def _value(self):
        try:
            remaining = self.deadline - asyncio.get_running_loop().time()
            return await asyncio.wait_for(self.future, max(remaining, 0.001))
        finally:
            self._close()


class Templates:
    """Latest observed request per site path, captured from the page itself.

    Listening to the context's requests makes the Playwright driver keep an
    object per network request (the Shanxi collector's memory growth). By
    default PMOS therefore listens only inside :meth:`window`, i.e. while one
    of its own page operations runs (a bootstrap export, a component call):
    the page's own request is captured as a template there, and background
    traffic between operations creates nothing. ``always=True`` keeps the
    old behaviour for sources whose template only a human click provides.
    """

    def __init__(self, origin: str, clock=time.monotonic, *, max_items: int = 128, ttl: float = 900):
        self.origin = origin
        self.clock = clock
        self.items: dict[str, dict] = {}
        self.shapes: dict[str, dict[str, dict]] = {}     # path -> body shape -> newest template of it
        self.sending = 0
        self.pending: set = set()
        self.max_items, self.ttl = max_items, ttl
        self._context = self._listener = None
        self._spawn = None
        self._always = False
        self._windows = 0

    def observe(self, context, spawn, *, always: bool = False) -> None:
        self.detach()
        self._context, self._spawn, self._always = context, spawn, always
        if always:
            self._listen()

    @property
    def listening(self) -> bool:
        return self._listener is not None

    def _listen(self) -> None:
        if self._context is not None and self._listener is None:
            self._listener = lambda request: self._request(request, self._spawn)
            self._context.on("request", self._listener)

    def _unlisten(self) -> None:
        if self._context is not None and self._listener is not None:
            self._context.remove_listener("request", self._listener)
        self._listener = None

    def window(self):
        """Listen for the duration of one PMOS page operation (nests)."""
        templates = self

        class _Window:
            def __enter__(self):
                templates._windows += 1
                templates._listen()

            def __exit__(self, *exc):
                templates._windows -= 1
                if templates._windows == 0 and not templates._always:
                    templates._unlisten()
                return False
        return _Window()

    def detach(self) -> None:
        self._unlisten()
        self._context = self._spawn = None
        self._always, self._windows = False, 0
        self.items.clear()
        self.shapes.clear()

    def prune(self, *, keep_detached: bool = False) -> None:
        for path, template in list(self.items.items()):
            if self.clock() - template["at"] > self.ttl or (_frame_gone(template["frame"]) and not keep_detached):
                self.items.pop(path, None)
        for path, shapes in list(self.shapes.items()):
            for shape, template in list(shapes.items()):
                if self.clock() - template["at"] > self.ttl or (_frame_gone(template["frame"]) and not keep_detached):
                    shapes.pop(shape, None)
            if not shapes or path not in self.items:
                self.shapes.pop(path, None)
        while len(self.items) > self.max_items:
            self.items.pop(min(self.items, key=lambda key: self.items[key]["at"]))

    def _request(self, request, spawn) -> None:
        if self.sending:
            return  # our own replays must not overwrite the page's template
        parsed = urlsplit(request.url)
        if (f"{parsed.scheme}://{parsed.netloc}" != self.origin or request.method not in ("GET", "POST")
                or parsed.path in platform.NATIVE_BACKGROUND_PATHS or request.resource_type not in ("xhr", "fetch")):
            return
        spawn(self._capture(request, parsed.path))

    async def _capture(self, request, path: str) -> None:
        try:
            headers = {k.lower(): v for k, v in (await request.all_headers()).items()
                       if k.lower() in platform.REPLAY_HEADERS}
            # Do not retain request objects or their driver backing buffers. The page's own JSON body
            # is kept as a short text copy for a template_body_set replay (Anhui: the date and options
            # change, the page's other fields stay); a replay without it never sends one ("body").
            try:
                text = request.post_data if request.method == "POST" else None
            except Exception:
                text = None                       # a binary body: the template is kept, without one
            page_body = text if isinstance(text, str) and len(text) <= MAX_PAGE_BODY_CHARS else None
            template = {"frame": request.frame, "headers": headers, "method": request.method,
                        "body": None, "page_body": page_body, "at": self.clock()}
            self.items[path] = template
            # Reports sharing an endpoint send different bodies (Anhui 2026-11-01 14:04: 6d80's replay found
            # another report's body, template_body_field_missing): the newest of each body shape is kept too.
            shape = _body_shape(page_body)
            if shape is not None:
                shapes = self.shapes.setdefault(path, {})
                shapes.pop(shape, None)
                shapes[shape] = template
                while len(shapes) > MAX_BODY_SHAPES:
                    shapes.pop(next(iter(shapes)))
            self.prune()
        except Exception:
            pass  # a vanished frame simply leaves no template

    def get(self, path: str, max_age: float | None = None, *, fallback_frame=None, fields=None) -> dict:
        """``fallback_frame``: a template whose frame is gone is sent from it (its headers are the session's).

        ``fields`` (a template_body_set's dotted paths): the newest template of this path whose page body
        has them all.
        """
        self.prune(keep_detached=fallback_frame is not None)
        template = self.items.get(path)
        if fields and template is not None and not _has_fields(template.get("page_body"), fields):
            fitting = [t for t in self.shapes.get(path, {}).values() if _has_fields(t.get("page_body"), fields)]
            template = max(fitting, key=lambda t: t["at"]) if fitting else template
        if template is None:
            raise Fault("request_template_missing", "local")
        if max_age is not None and self.clock() - template["at"] > max_age:
            raise Fault("request_template_stale", "local")
        if _frame_gone(template["frame"]):
            if fallback_frame is None:
                raise Fault("request_template_frame_detached", "local")
            return {**template, "frame": fallback_frame}
        return template


MAX_BODY_SHAPES = 4


def _body_shape(text):
    try:
        body = json.loads(text) if text else None
    except ValueError:
        return None
    return ",".join(sorted(body)) if isinstance(body, dict) else None


def _has_fields(text, fields) -> bool:
    try:
        body = json.loads(text) if text else None
    except ValueError:
        return False
    for path in fields:
        target = body
        for key in path.split("."):
            if not isinstance(target, dict) or key not in target:
                return False
            target = target[key]
    return True


def _frame_gone(frame) -> bool:
    """Detached, or on a page that was closed: Playwright keeps a closed page's main frame attached
    (Anhui 2026-11-01 13:42/13:55: replays after a page recycle hit the old page, "Target page … closed")."""
    try:
        if frame.is_detached():
            return True
        page = getattr(frame, "page", None)
        return bool(page is not None and page.is_closed())
    except Exception:
        return True


class RequestGate:
    """Owned-frame request gate for one PMOS page operation (Shanxi production's design).

    While a call runs, every request from the operation's frame (or its child
    frames) is decided here: the one expected business request (method +
    path) passes once, SSO/gateway exchanges and static assets pass, and
    everything else -- a component's own mount-time query, a second business
    request, another origin -- is aborted and recorded. One operation can
    therefore never send more business requests than the ledger recorded.
    """

    def __init__(self, page, origin: str, frame, expected: tuple[str, str] | None):
        self.page, self.origin, self.frame, self.expected = page, origin, frame, expected
        self.counts = {"business": 0, "auth": 0, "static": 0, "blocked": 0}
        self.blocked: list[str] = []
        self.closed = False
        self.required_body = None
        self.required_query = None
        self.admitted = None

    def _ours(self, frame) -> bool:
        while frame is not None:
            if frame == self.frame:
                return True
            frame = frame.parent_frame
        return False

    async def handle(self, route) -> None:
        request = route.request
        try:
            frame = request.frame
        except Exception:
            frame = None  # service-worker requests belong to no frame
        if frame is None or not self._ours(frame):
            return await route.continue_()
        parsed = urlsplit(request.url)
        if parsed.scheme in ("data", "blob"):
            return await route.continue_()
        if f"{parsed.scheme}://{parsed.netloc}" == self.origin:
            if parsed.path in platform.GATE_AUTH_PATHS:
                self.counts["auth"] += 1
                return await route.continue_()
            guarded_path = (self.required_body is not None or self.required_query is not None) and self.expected[1] == parsed.path
            if not guarded_path and request.method in ("GET", "HEAD") and request.resource_type in platform.GATE_STATIC_TYPES:
                self.counts["static"] += 1
                return await route.continue_()
            if (self.expected == (request.method, parsed.path) and self.counts["business"] == 0 and not self.closed
                    and (self.required_query is None or (frame == self.frame and all(
                        parse_qs(parsed.query, keep_blank_values=True).get(k) == [v]
                        for k, v in self.required_query.items())))
                    and (self.required_body is None or (frame == self.frame and
                         _bound_component_body(request, self.required_body)))):
                if self.required_body is not None or self.required_query is not None:
                    self.admitted = request
                self.counts["business"] += 1
                return await route.continue_()
        self.counts["blocked"] += 1
        if len(self.blocked) < 20:
            self.blocked.append(f"{request.method} {parsed.path}")
        await route.abort("blockedbyclient")

    async def __aenter__(self):
        await self.page.context.route("**/*", self.handle)
        return self

    async def __aexit__(self, *exc):
        try:
            await self.page.context.unroute("**/*", self.handle)
        except Exception:
            pass
        return False

    def summary(self) -> dict:
        return {**self.counts, "blocked_paths": list(self.blocked)}

    async def unsent(self) -> bool:
        """After a failed page call: did no business request get out?

        The gate closes first, so a request the failed call may still have
        started is aborted when it reaches the route; then the count decides.
        """
        self.closed = True
        await asyncio.sleep(0.5)
        return self.counts["business"] == 0


class ObserveGate:
    """Independent reconnaissance gate: serial business calls, durable evidence, no replay."""

    @dataclass
    class _ObservedRequest:
        deadline: float
        stage: str = "forward"
        source: str = "request_handler"
        http_status: int | None = None
        business_status: str | None = None
        finish_confirmed: bool = False
        response_complete: bool = False
        reason: str | None = None
        message: str | None = None

        def fields(self):
            return {"stage": self.stage, "source": self.source, "http_status": self.http_status,
                    "business_status": self.business_status, "headers_received": self.http_status is not None,
                    "finish_confirmed": self.finish_confirmed, "response_complete": self.response_complete,
                    "reason": self.reason, **({"message": self.message} if self.message is not None else {})}

    TELEMETRY_PATHS = frozenset({"/px-gateway/exception/sendError"})

    def __init__(self, page, origin, instance, *, max_business_requests, interval=5,
                 request_timeout=45, clock=time.monotonic, sleep=asyncio.sleep, log=None, passive=False,
                 background_paths=(), telemetry_paths=(), classify_service_unavailable=False):
        from .observation import EvidenceLog
        if (type(max_business_requests) is not int or max_business_requests < 0
                or type(interval) not in (int, float) or not 0 < interval < float("inf")):
            raise ValueError("observation_policy_invalid")
        for name, paths in (("background", background_paths), ("telemetry", telemetry_paths)):
            if (not isinstance(paths, (list, tuple)) or any(
                    not isinstance(path, str) or not re.fullmatch(r"/(?!/)[^?#\\\s]*", path) for path in paths)):
                raise ValueError(f"observation_{name}_paths_invalid")
        self.page, self.origin, self.instance = page, origin, Path(instance)
        self.budget, self.interval, self.timeout = max_business_requests, interval, request_timeout
        self.clock, self.sleep, self.passive = clock, sleep, passive
        self.log = log or EvidenceLog(self.instance / "evidence/observe.jsonl")
        self.background_paths = frozenset(background_paths)
        self.classify_service_unavailable = classify_service_unavailable
        self.telemetry_paths = frozenset(telemetry_paths)
        self.counts = dict(business=0, static=0, auth=0, background=0, telemetry=0, other=0, blocked=0)
        self.by_menu = {}
        self.menu = {"menu_id": "session", "menu_path": []}
        self.business_seen = 0
        self.inflight = 0
        self.max_inflight = 0
        self.last_end = None
        self.closed = self.blocked = False
        self.reason = None
        self.error = None
        self.stopped = asyncio.Event()
        self._serial = asyncio.Lock()
        self._seen = {}
        self._waiting_business = {}
        self._handlers, self._tasks = set(), set()
        self._active = {}
        self._drained = set()
        self._background_notices = set()
        self._activity = asyncio.Event()

    def select_menu(self, menu):
        self.menu = {"menu_id": menu["id"], "menu_path": list(menu.get("path", []))}

    def _count(self, kind, menu):
        self.counts[kind] += 1
        counts = self.by_menu.setdefault(menu["menu_id"], dict.fromkeys(self.counts, 0))
        counts[kind] += 1

    def _block(self, reason):
        from ..state import StateStore
        try:
            StateStore(self.instance / "state").block(reason, category="observation", keepalive_allowed=False)
        except (OSError, ValueError):
            self.error = "observation_block_write_failed"

    def record(self, event, **fields):
        try:
            self.log.append({"event": event, **fields})
        except (OSError, ValueError):
            self.closed = self.blocked = True
            self.reason = "observation_evidence_write_failed"
            self.stopped.set()
            self._block(self.reason)
            raise ValueError(self.reason) from None

    def stop(self, reason, *, block=True, source="page_guard", complete_failure=False):
        if self.closed and (self.blocked or not block and not complete_failure):
            return
        self.closed, self.reason = True, reason
        self.blocked = self.blocked or block
        self.stopped.set()
        if block:
            self._block(reason)
        if block or complete_failure:
            for observed in self._active.values():
                if observed.reason is None:
                    observed.reason, observed.source = reason, source
        try:
            message = next((observed.message for observed in self._active.values()
                            if observed.reason == reason and observed.message is not None), None)
            self.record("observation_stopped", **self.menu, reason=reason, needs_review=block, source=source,
                        **({"message": message} if message is not None else {}))
        except ValueError:
            pass

    @staticmethod
    def _worker(request):
        try:
            return bool(getattr(request, "service_worker", None)) or request.frame is None
        except Exception:
            return True

    def _category(self, request):
        if self._worker(request):
            return "other"
        parsed = urlsplit(request.url)
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin:
            return "other"
        # Suppress page error reporting even if a custom path overlaps a pass list.
        if parsed.path in self.TELEMETRY_PATHS or parsed.path in self.telemetry_paths:
            return "telemetry"
        # Native token polling overlaps GATE_AUTH_PATHS; background takes precedence.
        if parsed.path in platform.NATIVE_BACKGROUND_PATHS or parsed.path in self.background_paths:
            return "background"
        if parsed.path in platform.GATE_AUTH_PATHS:
            return "auth"
        if request.method not in ("GET", "HEAD"):
            return "business"
        if request.resource_type in platform.GATE_STATIC_TYPES:
            return "static"
        return "business" if request.resource_type in ("xhr", "fetch") else "other"

    def _spawn(self, coroutine, *, background=False):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        if background:
            self._background_notices.add(task)
        def finished(result):
            self._tasks.discard(result)
            self._background_notices.discard(result)
            if not result.cancelled() and result.exception():
                self.stop("observation_page_unknown")
        task.add_done_callback(finished)

    def _request_event(self, request):
        if self._worker(request):
            self._spawn(self._external_request(request))

    async def _external_request(self, request, *, category="other", menu=None):
        if request in self._seen:
            return
        menu = dict(self.menu) if menu is None else menu
        self._seen[request] = (category, menu)
        self._count(category, menu)
        try:
            self.record("request", **menu, category=category, method=request.method, path=urlsplit(request.url).path)
        except ValueError:
            pass

    def _response_event(self, response):
        request = response.request
        observed = self._active.get(request)
        if observed is not None:
            observed.http_status = response.status
        if response.status in (401, 403, 412, 429):
            self.stop(f"observation_http_{response.status}", source="request_handler")
        seen = self._seen.get(request)
        if seen and seen[0] == "business":
            return
        category = seen[0] if seen else self._category(request)
        self._spawn(self._response_notice(response), background=category == "background")

    def _request_failed_event(self, request):
        # AbortController/XHR cancellation does not cancel Playwright's route
        # handler. End only its pre-send wait; forwarded failures stay unknown.
        task = self._waiting_business.get(request)
        if task is not None and not task.done():
            task.cancel()

    async def _response_notice(self, response):
        request = response.request
        category, menu = self._seen.get(request, (self._category(request), dict(self.menu)))
        if response.status in (401, 403, 412, 429):
            self.stop(f"observation_http_{response.status}", source="request_handler")
        if request not in self._seen and category == "business":
            self.business_seen += 1
            self.stop("observation_untracked_business")
            from .observation import request_structure
            try:
                self.record("untracked_business_response", **menu, http_status=response.status,
                            outcome="unknown", **request_structure(request))
            except ValueError:
                pass
        elif category != "business":
            if request not in self._seen:
                await self._external_request(request, category=category, menu=menu)
            fields = {}
            if category == "background":
                # Renewal/token failures are expected. Keep only the code, never
                # credentials or body; a missing/failed body must not stop the gate.
                fields = {"business_status": None, "outcome": "finished"}
                try:
                    error = await asyncio.wait_for(response.finished(), self.timeout)
                    if error:
                        raise ValueError("response_not_finished")
                    payload = await asyncio.wait_for(response.body(), self.timeout)
                    if len(payload) > MAX_RESPONSE_BYTES:
                        raise ValueError("response_too_large")
                    fields["business_status"] = platform.business_status(json.loads(payload))
                except (Exception, asyncio.CancelledError):
                    fields["outcome"] = "unavailable"
            try:
                self.record("response", **menu, category=category, path=urlsplit(request.url).path,
                            http_status=response.status, **fields)
            except ValueError:
                pass

    async def _acquire(self):
        acquire = asyncio.create_task(self._serial.acquire())
        stopped = asyncio.create_task(self.stopped.wait())
        try:
            await asyncio.wait((acquire, stopped), return_when=asyncio.FIRST_COMPLETED)
            if self.closed:
                if acquire.done() and not acquire.cancelled() and acquire.result():
                    self._serial.release()
                else:
                    acquire.cancel()
                return False
            return bool(await acquire)
        except (Exception, asyncio.CancelledError):
            if acquire.done() and not acquire.cancelled() and acquire.result():
                self._serial.release()
            raise
        finally:
            if not acquire.done():
                acquire.cancel()
            stopped.cancel()

    async def _spacing(self):
        if self.last_end is None:
            return not self.closed
        delay = max(0, self.last_end + self.interval - self.clock())
        if not delay:
            return not self.closed
        waiting = asyncio.create_task(self.sleep(delay))
        stopped = asyncio.create_task(self.stopped.wait())
        try:
            await asyncio.wait((waiting, stopped), return_when=asyncio.FIRST_COMPLETED)
            if waiting.done():
                await waiting
            return not self.closed
        finally:
            for task in (waiting, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiting, stopped, return_exceptions=True)

    @staticmethod
    async def _abort_route(route):
        try:
            await route.abort("blockedbyclient")
        except (Exception, asyncio.CancelledError):
            pass  # An already cancelled, never forwarded route is not a site signal.

    async def _abort(self, route, menu, sequence, *, reason=None):
        from .observation import request_structure
        self._waiting_business.pop(route.request, None)
        self._count("blocked", menu)
        try:
            fields = request_structure(route.request)
        except (Exception, asyncio.CancelledError):
            fields = {}  # A vanished request must still have a not_sent audit entry.
        try:
            self.record("business_aborted", **menu, sequence=sequence, reason=reason or self.reason,
                        outcome="not_sent", **fields)
        except ValueError:
            pass  # record() already persists/stops on evidence failure.
        finally:
            await self._abort_route(route)

    def _business_request_recorded(self, request):
        """Sampling may associate a charged request with the requested page."""

    def _business_response_recorded(self, request, response, payload):
        """Sampling may retain the admitted target's already checked response."""

    def _defer_business_failure(self, request, response, error):
        """A caller may classify a transport failure before any HTTP response."""
        return None

    def _hold_before_header_failure(self, request, observed, sequence, failure):
        return False

    def _admit_business(self):
        return True

    def _request_timeout(self, request):
        return self.timeout

    def _response_body_timeout(self, request):
        return None

    def _requires_business_json(self, request, response):
        media = (getattr(response, "headers", {}) or {}).get("content-type", "").partition(";")[0].strip().lower()
        return media == "application/json" or media.endswith("+json") or media == "text/json"

    def _rate_limit_evidence(self, category):
        return {}

    def _payload_protection(self, response, payload, text):
        if re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password\b", text, re.I):
            return "observation_login_form"
        return None

    def _complete_failure(self, reason):
        self.stop(reason, block=False, complete_failure=True, source="request_handler")

    def _business_finished(self, request, outcome, observed):
        """Called after the terminal record, outside request failure classification."""

    async def _stage(self, observed, stage, call):
        observed.stage = stage
        left = observed.deadline - self.clock()
        if left <= 0:
            raise TimeoutError()
        async with asyncio.timeout(left):
            result = await call()
        if self.clock() >= observed.deadline:
            if stage == "response" and result is not None:
                observed.http_status = result.status
                if result.status in (401, 403, 412, 429):
                    self.stop(f"observation_http_{result.status}", source="request_handler")
            elif stage == "finish" and not result:
                observed.finish_confirmed = True
                self.last_end = self.clock()
            elif stage == "body":
                observed.response_complete = True
            raise TimeoutError()
        return result

    async def _business(self, route, menu, sequence):
        from .observation import request_structure, shape
        if self.passive:
            self.stop("observation_tree_business_attempt", block=False)
        if self.closed:
            return await self._abort(route, menu, sequence)
        acquired = False
        observed = response = payload = None
        fields = {}
        task = asyncio.current_task()
        try:
            self._waiting_business[route.request] = task
            if getattr(route.request, "failure", None):
                raise asyncio.CancelledError()
            acquired = await self._acquire()
            if not acquired:
                return await self._abort(route, menu, sequence)
            if not await self._spacing():
                return await self._abort(route, menu, sequence)
            if self.counts["business"] >= self.budget:
                self.stop("observation_budget_exhausted", block=False)
                return await self._abort(route, menu, sequence)
            if not self._admit_business():
                return await self._abort(route, menu, sequence)
            timeout = self._request_timeout(route.request)
            self.record("business_request", **menu, sequence=sequence, **request_structure(route.request))
            if self.closed:
                return await self._abort(route, menu, sequence)
            self._business_request_recorded(route.request)
            self._count("business", menu)
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            self._waiting_business.pop(route.request, None)
            observed = self._ObservedRequest(self.clock() + timeout)
            self._active[route.request] = observed
            self._activity.set()
            await self._stage(observed, "forward", route.continue_)
            if self.counts["business"] == self.budget:
                self.stop("observation_budget_exhausted", block=False)
            response = await self._stage(observed, "response", route.request.response)
            if response is None:
                raise ValueError("no_response")
            observed.http_status = response.status
            if response.status in (401, 403, 412, 429):
                self.stop(f"observation_http_{response.status}", source="request_handler")
            elif response.status == 200:
                if body_timeout := self._response_body_timeout(route.request):
                    observed.deadline = self.clock() + body_timeout
                    self._activity.set()
            error = await self._stage(observed, "finish", response.finished)
            if error:
                raise ValueError("response_not_finished")
            observed.finish_confirmed = True
            self.last_end = self.clock()
            payload = await self._stage(observed, "body", response.body)
            observed.response_complete = True
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ValueError("response_too_large")
            observed.stage = "parse"
            body = None
            parsed_json = False
            try:
                body = json.loads(payload)
                parsed_json = True
            except (ValueError, UnicodeError):
                pass
            try:
                text = json.dumps(body, ensure_ascii=False) if parsed_json else payload.decode("utf-8")
            except UnicodeError:
                text = ""
            observed.business_status = business_status = platform.business_status(body)
            observed.stage = "classify"
            requires_json = self._requires_business_json(route.request, response)
            message = body.get("message") if isinstance(body, dict) else None
            message = message if isinstance(message, str) else ""
            reported_message = (message[:200] or None) if self.classify_service_unavailable else None
            temporary = (self.classify_service_unavailable and response.status == 200 and business_status == "5030"
                         and "暂不可用" in message)
            frequent = _FREQUENT_ACCESS.search(text)
            if frequent or (not temporary and "稍后再试" in text):
                observed.message = reported_message
                self.stop("observation_rate_limited", source="request_handler")
                fields.update(self._rate_limit_evidence("too_frequent" if frequent else "retry_later"))
            elif business_status in platform.AUTH_STATUS or platform.AUTH_TEXT.search(text):
                observed.message = reported_message
                self.stop("observation_business_unauthenticated", source="request_handler")
            elif business_status in platform.PERMISSION_STATUS or re.search(r"无权限|无权访问|未登录", text):
                observed.message = reported_message
                self.stop("observation_business_denied", source="request_handler")
            elif business_status in platform.RATE_LIMIT_STATUS:
                observed.message = reported_message
                self.stop("observation_rate_limited", source="request_handler")
                fields.update(self._rate_limit_evidence("business_status"))
            elif protection := self._payload_protection(response, payload, "" if parsed_json else text):
                self.stop(protection, source="request_handler")
            elif response.status >= 400:
                if response.status in (401, 403, 412, 429):
                    observed.message = reported_message
                self.stop("observation_http_error", source="request_handler")
            elif temporary and not self.blocked:
                observed.message = reported_message
                self._complete_failure(SITE_SERVICE_UNAVAILABLE)
            elif requires_json and not parsed_json:
                observed.stage = "parse"
                self._complete_failure("observation_business_json_invalid")
            elif requires_json and business_status is None:
                self._complete_failure("observation_business_status_missing")
            elif business_status not in (None, *platform.SUCCESS_STATUS):
                self._complete_failure("observation_unexpected_business_status")
            fields["data_shape"] = (shape(body.get("data") if isinstance(body, dict) else body) if parsed_json
                                    else {"type": "binary", "bytes": len(payload)})
            outcome = ("failed" if observed.reason == SITE_SERVICE_UNAVAILABLE else
                       "stopped" if observed.reason else "finished")
        except (Exception, asyncio.CancelledError) as error:
            if observed is None:
                reason = (self.reason if self.reason == "observation_evidence_write_failed" else
                          "page_cancelled_before_send" if isinstance(error, asyncio.CancelledError) else
                          "request_failed_before_send")
                return await self._abort(route, menu, sequence, reason=reason)
            source = "drain" if task in self._drained else "request_handler"
            reason = self._defer_business_failure(route.request, response, error)
            if reason:
                observed.reason, observed.source = reason, source
                outcome = "unavailable"
            elif observed.response_complete:
                self.stop("observation_request_deadline" if isinstance(error, TimeoutError) else
                          "observation_response_processing_failed", source=source)
                outcome = "stopped"
            else:
                fields["failure"] = ("deadline" if isinstance(error, TimeoutError) else
                                     "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
                if fields["failure"] == "failed":
                    fields["error_class"] = type(error).__name__
                    request_failure = getattr(route.request, "failure", None)
                    for detail in (request_failure, str(error)):
                        if isinstance(detail, str) and (match := _CHROMIUM_ERROR_CODE.search(detail)):
                            fields["net_error_code"] = match[1]
                            break
                recovery = (source == "request_handler" and observed.stage == "response"
                            and observed.http_status is None and fields["failure"] in ("deadline", "failed")
                            and self._hold_before_header_failure(route.request, observed, sequence, fields["failure"]))
                if recovery:
                    observed.reason = "observation_unknown_request"
                    fields["browser_terminated_before_headers"] = True
                    if isinstance(recovery, str):
                        fields["retry_reason"] = recovery
                else:
                    self.stop("observation_unknown_request", source=source)
                outcome = "unknown"
            if not observed.finish_confirmed:
                self.last_end = self.clock()
        finally:
            self._waiting_business.pop(route.request, None)
            self._drained.discard(task)
            if observed is not None:
                self._active.pop(route.request, None)
                self.inflight -= 1
            if acquired:
                self._serial.release()
        try:
            self.record("business_response", **menu, sequence=sequence, outcome=outcome, **observed.fields(),
                        response_ended=self.last_end if observed.finish_confirmed else None, **fields)
            if outcome in ("finished", "stopped", "failed") and payload is not None and observed.response_complete:
                self._business_response_recorded(route.request, response, payload)
            self._business_finished(route.request, outcome, observed)
        except (Exception, asyncio.CancelledError):
            self.stop("observation_response_processing_failed", source="request_handler")

    async def handle(self, route):
        task = asyncio.current_task()
        self._handlers.add(task)
        try:
            request = route.request
            category = self._category(request)
            menu = dict(self.menu)
            if category == "business":
                self._seen[request] = (category, menu)
                self.business_seen += 1
                return await self._business(route, menu, self.business_seen)
            if request not in self._seen:
                self._seen[request] = (category, menu)
                self._count(category, menu)
                try:
                    self.record("request", **menu, category=category, method=request.method, path=urlsplit(request.url).path,
                                **({"outcome": "not_sent", "reason": "page_telemetry_suppressed"} if category == "telemetry" else {}))
                except ValueError:
                    pass
            if category == "telemetry":
                return await self._abort_route(route)
            await route.continue_()
        finally:
            self._handlers.discard(task)

    async def wait_idle(self):
        current = asyncio.current_task()
        idle_deadline = self.clock() + self.timeout
        request_deadline = None
        while tasks := ((self._handlers | self._tasks) - {current}):
            self._activity.clear()
            waiting = set(self._waiting_business.values())
            if self._active:
                request_deadline = max(observed.deadline for observed in self._active.values())
            deadline = request_deadline if request_deadline is not None else idle_deadline
            activity = asyncio.create_task(self._activity.wait())
            try:
                done, _ = await asyncio.wait((*tasks, activity), timeout=max(0, deadline - self.clock()),
                                             return_when=asyncio.FIRST_COMPLETED)
            finally:
                activity.cancel()
            if done:
                for task in done & tasks:
                    if not task.cancelled() and task.exception():
                        self.stop("observation_evidence_write_failed", source="drain")
                continue
            pending = {task for task in tasks if not task.done()}
            if pending - waiting - self._background_notices:
                self.stop("observation_unknown_request", source="drain")
            self._drained.update(pending)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._drained.difference_update(pending)
            return

    def summary(self):
        return {**self.counts, "business_seen": self.business_seen, "max_inflight": self.max_inflight,
                "reason": self.reason, "needs_review": self.blocked, "evidence_error": self.error,
                "menus": {key: dict(value) for key, value in self.by_menu.items()}}

    async def __aenter__(self):
        from .observation import ensure_unblocked
        ensure_unblocked(self.instance)
        self.record("observe_armed", business_budget=self.budget, interval=self.interval, passive=self.passive,
                    background_paths=sorted(self.background_paths), native_background_paths=sorted(platform.NATIVE_BACKGROUND_PATHS),
                    telemetry_paths=sorted(self.telemetry_paths), native_telemetry_paths=sorted(self.TELEMETRY_PATHS))
        try:
            await self.page.context.route("**/*", self.handle)
            self.page.context.on("request", self._request_event)
            self.page.context.on("response", self._response_event)
            self.page.context.on("requestfailed", self._request_failed_event)
        except Exception:
            self.stop("observation_gate_unavailable")
            try:
                await self.page.context.unroute("**/*", self.handle)
            except Exception:
                pass
            raise ValueError("observation_gate_unavailable") from None
        return self

    def _cleanup_is_settled(self):
        """Check outstanding work while the gate still owns its ledger."""
        try:
            if (self.blocked or self.error is not None or self.inflight != 0 or self._serial.locked()
                    or len(self._active) or len(self._waiting_business)):
                return False
            from .observation import EvidenceLog
            log = self.log
            if type(log) is EvidenceLog:
                # Reconnaissance has no attempt ledger. Unknown wire outcomes already block the gate.
                return True

            from ..production_accounting import ProductionLog
            from ..sampling import SamplingLog
            if isinstance(log, ProductionLog):
                query = "SELECT 1 FROM production_requests WHERE run=? AND outcome IN ('pending','unknown') LIMIT 1"
                run = log.run
            elif isinstance(log, SamplingLog):
                query = "SELECT 1 FROM sampling_requests WHERE session_id=? AND outcome IN ('pending','unknown') LIMIT 1"
                run = log.session_id
            else:
                return False
            return (isinstance(run, str) and bool(run) and not log.ledger.unsettled()
                    and log.ledger.db.execute(query, (run,)).fetchone() is None)
        except Exception:
            return False  # A failed state or ledger read cannot certify shutdown.

    async def __aexit__(self, *exc):
        self.closed = True
        self.stopped.set()
        await asyncio.sleep(0)
        await self.wait_idle()
        try:
            self.page.context.remove_listener("request", self._request_event)
            self.page.context.remove_listener("response", self._response_event)
            self.page.context.remove_listener("requestfailed", self._request_failed_event)
            await self.page.context.unroute("**/*", self.handle)
        except Exception as error:
            if self._cleanup_is_settled():
                try:
                    self.record("observation_gate_cleanup_failed", error_type=type(error).__name__)
                except ValueError:
                    pass  # record() preserves the existing evidence-write protection.
            else:
                self.stop("observation_gate_cleanup_unknown")
        await self.wait_idle()
        self._seen.clear()
        self._waiting_business.clear()


class _NoGate:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def unsent(self) -> bool:
        return False  # without a gate nothing proves it

    def summary(self):
        return None


def _lost_or_network(exc: Exception):
    """A dead driver is no network outcome: the worker must restart (DriverLost); anything else may have been sent."""
    if driver_gone(exc):
        return DriverLost(str(exc)[:200])
    return Fault("network_error", "network")


def _template_body(raw, changes: dict) -> str:
    """The template's JSON body with ``changes`` (dotted paths that must already exist) applied."""
    try:
        body = json.loads(raw or "")
    except (TypeError, ValueError):
        raise Fault("template_body_not_json", "local", unsent=True) from None
    for path, value in changes.items():
        keys, target = path.split("."), body
        for key in keys[:-1]:
            target = target.get(key) if isinstance(target, dict) else None
        if not isinstance(target, dict) or keys[-1] not in target:
            raise Fault("template_body_field_missing", "local", unsent=True)
        target[keys[-1]] = value
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


# A page's own request body kept for a template_body_set replay (Anhui bodies are a few hundred bytes).
MAX_PAGE_BODY_CHARS = 65536
# After a portal re-entry the page finishes its own load requests (SSO token exchange) first.
PORTAL_REENTRY_SETTLE_SECONDS = 8


class PageTransport:
    def __init__(self, page, origin: str, templates: Templates, timeout_seconds: float,
                 scripts: dict[str, str] | None = None, *, gate: bool = False, main_frame_fallback: bool = False):
        self.page = page
        # Anhui (legacy node_price_whole_day / native_tables.fetch): a template outlives its page; it is
        # sent from the current page's main frame once its own frame is gone (a recycled or crashed page).
        self.main_frame_fallback = main_frame_fallback
        self.origin = origin
        self.templates = templates
        self.timeout = timeout_seconds
        self.scripts = scripts or {}
        self.gate = gate
        # A renderer crash: every later call would fail in 0 s on the dead page
        # (Anhui 2026-10-31 17:05: 14 items in a row), so nothing is sent until
        # the engine reloads it.
        self.crashed = False
        # (old page) -> a fresh page of the same role; set by whoever attached (cli._browser).
        self.reopen = None
        self.opened_at = time.monotonic()
        self.finereport_sessions: dict[str, float] = {}     # report -> when its session last answered
        self._watch(page)

    def _watch(self, page) -> None:
        try:
            page.on("crash", lambda *_: setattr(self, "crashed", True))
        except Exception:
            pass

    async def recover_page(self, *, rule: dict | None = None, admit=None) -> dict:
        """After a renderer crash or for a planned recycle: a fresh page of the same role (Playwright never
        revives a crashed one).

        As the Anhui legacy did (a new page, then the keeper's check). The
        page's old request templates belong to dead frames and are not used.
        A refused document of the new page raises its Fault, except the one
        case ``rule`` (``page_recycle.challenge``) and ``admit`` allow.
        """
        if self.reopen is None:
            raise Fault("page_reopen_unavailable", "local")
        old = self.page
        info = {}
        # A replacement page whose document the site refused (Anhui 412) is never used silently.
        with challenge.DocumentWatch(old.context, self.origin, ignore=(old,)) as watch:
            try:
                fresh = await self.reopen(old)
            except Exception:
                if not watch.failures or watch.failures[0]["page"] is None:
                    if watch.failures:
                        raise watch.fault() from None
                    raise
                fresh = watch.failures[0]["page"]   # the challenge's reload broke the open itself
            if watch.failures:
                fresh, info = await self._settle_challenge(old, fresh, watch, rule, admit)
        self.page = fresh
        self.crashed = False
        self.opened_at = time.monotonic()
        self._watch(self.page)
        try:
            await old.close()
        except Exception:
            pass
        return {"reopened": True, "frames_closed": await self.reset_frames(), **info}

    async def _settle_challenge(self, old, fresh, watch, rule, admit) -> tuple:
        """Only a planned recycle (``admit``), only one ``rule["status"]`` document, and only once per
        window (``admit()`` spends it): the page must settle on the site by itself; a page that settles
        outside the work column is closed and the work page opened once more from the portal."""
        if rule is None or admit is None or not watch.only(rule.get("status", 412)) or not admit():
            raise watch.fault()
        settled = await challenge.settle(fresh, watch, rule)
        if settled is None:
            raise watch.fault()
        if rule.get("url_contains") and rule["url_contains"] not in fresh.url:
            # Anhui 11-01: the reload landed on 首页 without the 现货市场 tree; the logged-in
            # portal's own menu opens 综合查询 again.
            await fresh.close()
            fresh = await self.reopen(old)
            if len(watch.failures) != 1 or rule["url_contains"] not in fresh.url:
                raise watch.fault()
            settled["reopened_from_portal"] = True
        return fresh, {"challenge": settled}

    async def page_health(self) -> dict:
        """How long PMOS has used this page and its JS heap (in-page only, nothing is sent)."""
        try:
            heap = await self.page.evaluate("() => performance.memory ? performance.memory.usedJSHeapSize : null")
        except Exception:
            heap = None
        return {"age_seconds": time.monotonic() - self.opened_at,
                "js_heap_mb": round(heap / 1048576) if isinstance(heap, (int, float)) else None}

    async def reset_frames(self) -> int:
        """At start and after a re-login: PMOS's own app frames reopen with the current session."""
        return await ui.close_owned_frames(self.page)

    async def portal_reentry(self, route: str) -> dict:
        """Open ``route`` from the portal's menu, as a person does, then let PMOS's own frames reopen.

        A lapsed subsystem answers its page queries 40302 while its exports
        still work; reopening PMOS's frames alone did not help, entering it
        from the portal menu did (Shanxi, 2026-10-31). The page's own load
        requests go out as they do for a person; no business call of ours.
        """
        with self.templates.window():
            path = await ui.portal_menu_path(self.page, route)
            await ui.select_menu(self.page, path, self.timeout, force=True)
            frame = await ui.portal_frame(self.page, route, self.timeout)
            # A report the portal keeps open is only re-shown by the click: load it anew (r25, 22:46).
            await ui.reload_frame(frame, self.timeout, settle=PORTAL_REENTRY_SETTLE_SECONDS)
        return {"menu": path, "reloaded": True, "frames_closed": await self.reset_frames()}

    def _gate(self, frame, expected):
        return RequestGate(self.page, self.origin, frame, expected) if self.gate else _NoGate()

    def ready(self, request: dict) -> bool:
        """Could ``send`` run now without a local failure? Never sends anything."""
        if request["transport"] != "fetch":
            return True
        # Match get(): an expired entry must schedule the page bootstrap, not
        # pass admission and fail after the attempt has been recorded.
        # Keep detached entries here: readiness is also queried before the
        # caller enables its main-frame fallback. The check below rejects
        # them when the fallback is off; get() decides at actual dispatch.
        self.templates.prune(keep_detached=True)
        path = request.get("template", request["path"])
        template = self.templates.items.get(path)
        if template is None:
            return False
        fields = list(request.get("template_body_set") or [])
        if fields and not _has_fields(template.get("page_body"), fields):
            # Only another report's body on this endpoint: not ready, the report's own page call bootstraps it.
            fitting = [t for t in self.templates.shapes.get(path, {}).values() if _has_fields(t.get("page_body"), fields)]
            if not fitting:
                return False
            template = max(fitting, key=lambda t: t["at"])
        max_age = request.get("max_template_age")
        if max_age is not None and self.templates.clock() - template["at"] > max_age:
            return False
        try:
            if not _frame_gone(template["frame"]):
                return True
            return self.main_frame_fallback and not self.crashed and not self.page.is_closed()
        except Exception:
            return False

    async def send(self, request: dict) -> Response:
        if self.crashed:
            raise Fault("page_crashed", "local", unsent=True)
        kind = request["transport"]
        if kind == "fetch":
            return await self._fetch(request)
        if kind == "component" and request.get("action") == "inspect":
            with self.templates.window():
                return await self._inspect(request)
        if kind in ("component", "native"):
            with self.templates.window():
                return await self._call(request)
        if kind == "ui":
            with self.templates.window():
                return await self._ui(request)
        if kind == "finereport" and request.get("action") == "probe":
            return await finereport.probe(self.page, request, _Expect, self.timeout)
        if kind == "finereport":
            frame = await finereport.open_report(self.page, request, self.timeout, self.finereport_sessions)
            form = request.get("form") or {}
            # The form's own widgets (a date and dropdowns), or its one date under the request's own field.
            fields = (dict(request["set"]) if form.get("widgets_in_set")
                      else {form.get("date_widget", finereport.DATE_WIDGET): request["set"][request["date_field"]]})
            report = form.get("view") == "report"
            return await finereport.query_day(self.page, frame, fields, _Expect, self.timeout, self.finereport_sessions, request["frame"],
                                              stages=finereport.REPORT_STAGES if report else finereport.STAGES,
                                              path=finereport.REPORT_PATH if report else finereport.PATH)
        raise Fault("transport_unknown", "local")

    async def _fetch(self, request: dict) -> Response:
        template = self.templates.get(request.get("template", request["path"]), request.get("max_template_age"),
                                      fallback_frame=self.page.main_frame if self.main_frame_fallback else None,
                                      fields=list(request.get("template_body_set") or []))
        url = self.origin + request["path"]
        if request.get("query"):
            url += "?" + urlencode(request["query"])
        if "body" in request:
            body = json.dumps(request["body"], ensure_ascii=False, separators=(",", ":"))
        elif "template_body_set" in request:
            # The page's own body with only these fields changed (Anhui legacy
            # replay: the date, never the page's other fixed values).
            body = _template_body(template.get("page_body"), request["template_body_set"])
        else:
            body = template["body"] if request["method"] == "POST" else None
        self.templates.sending += 1
        # A request may wait longer than the policy default (an Anhui whole-day answer: ~20 MB, 6-9 s server time).
        wait = max(float(request.get("timeout") or self.timeout), self.timeout)
        try:
            result = await template["frame"].evaluate(_FETCH_JS, {
                "url": url, "method": request["method"], "headers": template["headers"], "body": body,
                "timeout": int(wait * 1000), "limit": MAX_RESPONSE_BYTES})
        except Exception as exc:
            if _frame_gone(template["frame"]) and not self.page.is_closed():
                # The frame's page closed under the call while the current page lives: the script never
                # ran there, so nothing was sent and the driver is fine (not DriverLost).
                raise Fault("template_frame_closed", "local", unsent=True) from None
            # Timeout, abort, redirect or a dropped connection: the server may
            # or may not have handled it. The ledger keeps it unknown.
            raise _lost_or_network(exc) from None
        finally:
            self.templates.sending -= 1
        return Response(int(result["status"]), result["contentType"], base64.b64decode(result["base64"]))

    async def preflight(self, request: dict) -> None:
        """Bring the page to the call's state and check it, before any attempt is recorded.

        Opens the frame, runs ``prepare``, waits for the component (a native
        call: checks its helper module is loaded) and every ``preflight``
        condition (e.g. the live form's ``exportUrl`` / ``selectUrl``). A
        failure here means nothing was sent: the engine
        defers the dataset instead of consuming the task.
        """
        if request["transport"] not in ("component", "native"):
            return
        with self.templates.window():
            frame = await ui.ensure_frame(self.page, request, self.timeout)
            async with self._gate(frame, None) as gate:  # no business request during preflight
                if request.get("prepare"):
                    await self._prepare(frame, request["prepare"])
                if request["transport"] == "component":
                    await self._wait_for(frame, {"component": request["component"], "match": request.get("match")},
                                         "component_missing")
                else:
                    try:
                        await frame.evaluate(_NATIVE_PROBE_JS, {"module": request["module"],
                                                                "export": request.get("export")})
                    except Exception as exc:
                        raise Fault(_page_error(exc, "native_probe_failed"), "local") from None
                for condition in request.get("preflight", []):
                    await self._wait_for(frame, condition, "preflight_condition_unmet")
            self.last_preflight = gate.summary()

    async def _inspect(self, request: dict) -> Response:
        """A report's form as its component holds it (preflight opened it, the gate up): nothing is called, nothing sent."""
        frame = await ui.ensure_frame(self.page, request, self.timeout)
        target = {"component": request["component"], "match": request.get("match")}
        await self._wait_for(frame, target, "component_missing")
        try:
            found = await frame.evaluate(_INSPECT_JS, target)
        except Exception as exc:
            raise Fault(_page_error(exc, "component_missing"), "local", unsent=True) from None
        return Response(200, "application/json", json.dumps({"status": 0, "data": found}, ensure_ascii=False).encode())

    async def _call(self, request: dict) -> Response:
        """Trigger the page's own code and keep the response it causes on ``path``."""
        target = {"component": request.get("component"), "match": request.get("match")}
        try:
            frame = await ui.ensure_frame(self.page, request, self.timeout)
            if request.get("prepare") and not request.get("_preflighted"):
                await self._prepare(frame, request["prepare"])
            if request["transport"] == "component":
                await self._wait_for(frame, target, "component_missing")
        except Fault as fault:
            # Before the business call: nothing of ours was sent, unless an
            # unguarded prepare step may have queried (no preflight ran).
            if fault.category != "local" or (request.get("prepare") and not request.get("_preflighted")):
                raise
            raise Fault(fault.code, "local", unsent=True) from None
        if request["transport"] == "component":
            script, args = _COMPONENT_JS, {**target, "set": request.get("set", {}), "call": request["call"],
                                           "args": request.get("args", [])}
        else:
            script, args = _NATIVE_JS, {"module": request["module"], "export": request.get("export"),
                                        "args": request.get("args", [])}
        path = request["path"]
        blob = request.get("capture") == "blob"
        # A request may wait longer than the policy default (e.g. a blank-option probe).
        wait = max(float(request.get("timeout") or self.timeout), self.timeout)
        gate = self._gate(frame, (request["method"], path))
        required_body = request.get("required_native_body")
        required_query = request.get("required_native_query")
        scoped = required_body is not None or required_query is not None
        if scoped:
            if not isinstance(gate, RequestGate):
                raise Fault("native_request_gate_required", "local", unsent=True)
            gate.required_body = required_body
            gate.required_query = required_query
        try:
            await frame.evaluate(_QUIET_JS, int(wait * 1000) + 5000)
            if blob:
                await frame.evaluate("() => { window.__pmosBlob = null; return true; }")
            async with gate:
                async with _Expect(self.page, "response",
                                   lambda r: urlsplit(r.url).path == path and r.request.method == request["method"]
                                   and (not scoped or r.request == gate.admitted),
                                   timeout=wait * 1000) as captured:
                    try:
                        await frame.evaluate(script, args)
                    except Exception as exc:
                        code = _page_error(exc, "page_call_failed")
                        raise Fault(code, "local", unsent=await gate.unsent()) from None
                try:
                    response = await captured.value
                except asyncio.TimeoutError:
                    # Still inside the gate: close it, then the count proves
                    # whether the page sent the business request at all (a form
                    # that refuses a blank option sends nothing).
                    if await gate.unsent():
                        raise Fault("page_sent_nothing", "local", unsent=True,
                                    detail={"blocked_paths": gate.summary().get("blocked_paths", [])[:8]}) from None
                    raise Fault("network_error", "network") from None
                # A JSON reply to an export is the site's answer (e.g. 40302), not a file to wait for.
                if blob and 200 <= response.status < 300 and "json" not in response.headers.get("content-type", "").lower():
                    saved = await self._saved_blob(frame)
                    body = base64.b64decode(saved["base64"])
                    try:  # its base64 copy would otherwise stay in the page until the next download
                        await frame.evaluate("() => { window.__pmosBlob = null; return true; }")
                    except Exception:
                        pass
                    return Response(response.status, response.headers.get("content-type", ""), body,
                                    name=saved.get("name") or "", operation=gate.summary())
                body = await response.body()
        except Fault:
            raise
        except Exception as exc:
            raise _lost_or_network(exc) from None
        finally:
            try:
                await frame.evaluate(_QUIET_JS, 3000)  # the save click follows the response
            except Exception:
                pass
        return Response(response.status, response.headers.get("content-type", ""), body, operation=gate.summary())

    async def _saved_blob(self, frame) -> dict:
        """The Blob the page tried to save after its response (see _QUIET_JS)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while loop.time() < deadline:
            saved = await frame.evaluate("() => window.__pmosBlob || null")
            if saved and not saved.get("pending"):
                if saved.get("error") or "base64" not in saved:
                    raise Fault("page_download_blob_unreadable", "unknown")
                return saved
            await asyncio.sleep(0.1)
        # The response arrived but the page never saved a file: result unknown.
        raise Fault("page_download_blob_missing", "unknown")

    async def _prepare(self, frame, steps: list) -> None:
        """Bring the page into the state the call needs (mount a menu's view ...).

        Steps run in order; ``unless`` skips a step whose effect is already
        visible, so an open view is not re-initialized for every page.
        """
        for step in steps:
            if "wait" in step:
                await self._wait_for(frame, step["wait"], "prepare_wait_timeout")
            elif "sleep" in step:
                await asyncio.sleep(step["sleep"])
            elif not ("unless" in step and await self._check(frame, step["unless"])):
                if "script" in step:
                    if step["script"] not in self.scripts:
                        raise Fault("page_script_missing", "local")
                    script, argument = self.scripts[step["script"]], step.get("args", {})
                else:
                    script, argument = _STEP_JS, {k: v for k, v in step.items() if k != "unless"}
                try:
                    await asyncio.wait_for(frame.evaluate(script, argument), self.timeout)
                except asyncio.TimeoutError:
                    raise Fault("prepare_step_timeout", "local") from None
                except Exception as exc:
                    raise Fault(_page_error(exc, "prepare_step_failed"), "local") from None
        await ui.settled(frame, self.timeout)

    async def _check(self, frame, condition: dict) -> bool:
        try:
            return bool(await frame.evaluate(_CHECK_JS, condition))
        except Exception:
            return False

    async def _wait_for(self, frame, condition: dict, code: str) -> None:
        """A freshly opened view mounts its component a moment after load."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while loop.time() < deadline:
            if await self._check(frame, condition):
                return
            await asyncio.sleep(0.2)
        raise Fault(code, "local")

    async def _ui(self, request: dict) -> Response:
        try:
            await ui.bring_forward(self.page)
            frame = await ui.ensure_frame(self.page, request, self.timeout)
        except Fault:
            raise
        except Exception as exc:
            # Before the report's own query: nothing of ours was sent (Anhui r23 22:14, a raw page timeout
            # here stopped the province as ``transport_exception``). A dead driver is the engine's.
            if driver_gone(exc):
                raise
            raise Fault("page_step_failed", "local", unsent=True, detail={"error": type(exc).__name__}) from None
        if request["action"] in ("list", "record"):
            try:
                if request.get("menu"):
                    await ui.select_menu(self.page, request["menu"], self.timeout,
                                         hover_exit=bool(request.get("menu_hover_exit")))
                    await ui.settled(frame, self.timeout)
                if request["action"] == "list":
                    return await self._ui_list(frame, request)
                return await self._ui_record(frame, request)
            except Fault:
                raise
            except Exception:
                raise Fault("network_error", "network") from None
        if request["action"] == "options":
            # Discovery: the date set, the one dropdown read and closed; 查询 is never clicked.
            try:
                for field in request.get("fields", []):
                    await ui.fill(frame, field, self.timeout)
                if request.get("verify_date"):
                    await ui.settled(frame, self.timeout)
                options = await ui.select_options(frame, request["select"], self.timeout)
                evidence = {}
                if request.get("verify_date"):
                    dates = [f for f in request.get("fields", []) if f.get("kind") == "date"]
                    if len(dates) != 1:
                        raise Fault("inventory_date_field_invalid", "local")
                    observed = await (await ui._field(frame, dates[0])).input_value()
                    if observed != dates[0]["value"]:
                        raise Fault("inventory_date_changed", "local")
                    evidence = {"observed_date": observed}
            except Fault:
                raise
            except Exception:
                raise Fault("network_error", "network") from None
            return Response(200, "application/json",
                            json.dumps({"status": 0, "data": options, **evidence}, ensure_ascii=False).encode())
        try:
            for field in request.get("fields", []):
                await ui.fill(frame, field, self.timeout)
        except Fault as fault:
            # 查询 was never clicked: nothing of this operation was asked for.
            raise Fault(fault.code, fault.category, http_status=fault.http_status, unsent=True,
                        detail=fault.detail) from None

        # Bind a captured query to the exact values selected on this page, not only its date.
        selected_match = dict(request.get("match_request_body") or {})
        for body_key, label in (request.get("match_selected_models") or {}).items():
            fields = [f for f in request.get("fields", []) if f.get("kind") == "select" and f.get("label") == label]
            if len(fields) != 1:
                raise Fault("selected_model_field_invalid", "local", unsent=True)
            locator = await ui._field(frame, fields[0])
            model, text = json.loads(await locator.evaluate(ui._SELECT_STATE_JS))
            if model is None or not isinstance(model, (str, int, float)) or isinstance(model, bool) or not text:
                raise Fault("selected_model_missing", "local", unsent=True)
            selected_match[body_key] = model

        def from_report(response) -> bool:
            req = response.request
            path = urlsplit(req.url).path
            return (req.frame == frame and req.resource_type in ("xhr", "fetch")
                    and path not in platform.NATIVE_BACKGROUND_PATHS
                    and (not request.get("path") or path == request["path"])
                    and _matches_request_body(req, selected_match))

        try:
            async with _Expect(self.page, "response", from_report, timeout=self.timeout * 1000) as captured:
                await (await ui.button(frame, request.get("query_button", "查询"))).click()
            query = await captured.value
            query_body = await query.body()
            await ui.settled(frame, self.timeout)
            if request["action"] == "query":
                return Response(query.status, query.headers.get("content-type", ""), query_body)
            async with _Expect(self.page, "download", timeout=self.timeout * 1000) as event:
                await (await ui.button(frame, request.get("export_button", "导出"))).click()
            return await self._downloaded(await event.value)
        except Fault:
            raise
        except Exception:
            raise Fault("network_error", "network") from None

    async def _downloaded(self, download, name: str = "") -> Response:
        if await download.failure():
            raise Fault("download_failed", "network")
        if not (download.url.startswith(self.origin + "/") or download.url.startswith("blob:" + self.origin + "/")):
            raise Fault("download_origin_changed", "unknown")
        payload = Path(await download.path()).read_bytes()
        suffix = Path(download.suggested_filename).suffix.lower()
        return Response(200, DOWNLOAD_TYPES.get(suffix, "application/octet-stream"), payload,
                        name=download.suggested_filename or name)

    async def _ui_list(self, frame, request: dict) -> Response:
        """One listing page as JSON: rows {id, title, published, page}, total, last."""
        target = request.get("page", 1)
        await ui.goto_page(frame, target, self.timeout)
        rows = await ui.list_rows(frame, request.get("columns"))
        state = await ui.pager(frame)
        if not rows and state and state["total"]:
            raise Fault("listing_rows_changed", "site_data")
        page = (state or {}).get("page") or target
        for row in rows:
            row.update(id=hashlib.sha256(f"{row['title']}\n{row['published']}".encode()).hexdigest()[:16], page=page)
        body = {"status": 0, "data": {"list": rows, "page": page,
                                      "total": state["total"] if state and state["total"] is not None else len(rows),
                                      "last": state is None or state["next_disabled"]}}
        return Response(200, "application/json", json.dumps(body, ensure_ascii=False).encode())

    async def _ui_record(self, frame, request: dict) -> Response:
        record = request["record"]
        selector = request.get("dialog", ".el-dialog:visible")
        box = await ui.open_record(frame, record, self.timeout, columns=request.get("columns"), dialog=selector)
        skip = set(request.get("skip_buttons", ["预览"]))
        names = [n.strip() for n in await box.locator("button:visible").all_text_contents()]
        names = [n for n in names if n and n not in skip]
        if len(set(names)) != len(names):
            raise Fault("record_attachment_ambiguous", "local")
        parts = []
        for name in names:
            async with _Expect(self.page, "download", timeout=self.timeout * 1000) as event:
                await box.get_by_role("button", name=name, exact=True).click(timeout=self.timeout * 1000)
            parts.append(await self._downloaded(await event.value, name))
        if not parts:
            sources = await box.locator("img").evaluate_all(_IMAGES_JS)
            for number, source in enumerate(dict.fromkeys(sources), 1):
                if f"{urlsplit(source).scheme}://{urlsplit(source).netloc}" != self.origin:
                    raise Fault("record_image_origin_changed", "unknown")
                result = await frame.evaluate(_FETCH_JS, {"url": source, "method": "GET", "headers": {}, "body": None,
                                                          "timeout": int(self.timeout * 1000), "limit": MAX_RESPONSE_BYTES})
                if int(result["status"]) != 200:
                    raise Fault("record_image_download_failed", "unknown", http_status=int(result["status"]))
                parts.append(Response(200, result["contentType"], base64.b64decode(result["base64"]), name=f"image{number}"))
        if not parts:
            text = await box.inner_text()
            rest = re.sub(r"[\s\ue000-\uf8ff]", "", text.replace(record["title"], "").replace(record["published"], ""))
            if not rest:
                raise Fault("record_detail_unavailable", "site_data")
            tables = await box.locator("table:visible").evaluate_all(_TABLES_JS)
            capture = {"title": record["title"], "published": record["published"], "text": text, "tables": tables}
            parts.append(Response(200, CAPTURE_TYPE, json.dumps(capture, ensure_ascii=False).encode(), name="body.json"))
        await ui.close_dialog(frame, selector, self.timeout)
        return Response(200, "application/x-pmos-parts", b"", parts=tuple(parts))


_IMAGES_JS = """images => images.filter(i => i.complete && i.naturalWidth >= 200 && i.naturalHeight >= 100
  && i.getClientRects().length).map(i => i.currentSrc)"""
_TABLES_JS = """tables => tables.map(t => [...t.querySelectorAll('tr')].map(r => [...r.querySelectorAll('th,td')].map(c => c.innerText.trim())))"""


def _page_error(exc: Exception, default: str) -> str:
    """The code a page script threw (``throw new Error('component_missing')``)."""
    match = re.search(r"Error: ([a-z][a-z0-9_]{2,63})\b", str(exc))
    return match.group(1) if match else default


DOWNLOAD_TYPES = {".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                  ".xls": "application/vnd.ms-excel", ".pdf": "application/pdf", ".json": "application/json",
                  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  ".doc": "application/msword", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".zip": "application/zip"}
