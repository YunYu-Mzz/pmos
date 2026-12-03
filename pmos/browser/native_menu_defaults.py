"""Read default conditions and identify the selected menu's native query."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from ..finereport import PATH as FORM_PATH, REPORT_PATH, REPORT_STAGES, STAGES
from ..production_ownership import DISCLOSURE_TARGETS, MEMBER_CONFIGURATION, wire_body
from .disclosure_navigation import OPEN_DISCLOSURE_JS, _tree_args
from .native_menu_observation import ENTRY, PORTAL, REPORT_FRAME, MenuIssue, NativeReport, document_url, same_origin, same_route
from .pinned_page_trace import MAX_BODY, TRACE_WAIT_SECONDS, _marked

DIRECTORY_CONFIGURATION = MEMBER_CONFIGURATION + "ByPublishType"
PORTAL_REPORT = re.compile(r"/px-dif-settlement-infpubquery/pdbljReportController/(?:pdbljReport|dbljReportSql)\d{3}")
PORTAL_REPORT_OPTIONS = re.compile(PORTAL_REPORT.pattern + r"(?:Data)?NameList")
TRADE_TARGET = {"dayStr", "spotType", "membersType", "appType"}
TRADE_AUXILIARY = ({"dayStr", "spotType"}, {"startEffectiveTime"}, {"year", "startTime", "endTime"})
REPORT_OPERATIONS = {FORM_PATH: STAGES, REPORT_PATH: REPORT_STAGES}
REPORT_BOOTSTRAP = {("form_getsource", "fr_form", "GET"), ("load_content", "fr_form", "GET")}


def _object(raw):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate_field")
        return value

    try:
        if isinstance(raw, str) and len(raw) <= MAX_BODY:
            value = json.loads(raw, object_pairs_hook=unique)
            if isinstance(value, dict):
                return value
    except (ValueError, RecursionError):
        pass
    return {}


def _encrypted_query(body):
    # This envelope is only accepted on a known read endpoint, after a live
    # view check. The site's sender supplies it and its contents stay opaque.
    key = body.get("authKey")
    return (body.keys() == {"publicKey", "authKey"} and isinstance(body["publicKey"], str) and body["publicKey"]
            and isinstance(key, dict) and key.keys() == {"sm2", "sm4"}
            and all(isinstance(value, str) and value for value in key.values()))


def directory_request(request, path, node, pager):
    if request.method != "POST" or path not in DISCLOSURE_TARGETS or urlsplit(request.url).query:
        return False
    body = _object(request.post_data)
    if _encrypted_query(body):
        return True  # The native view/model is checked before both the click and the forward.
    data, paging = body.get("data"), body.get("pageInfo")
    return (isinstance(data, dict) and data.get("menuId") == node["id"] and isinstance(paging, dict)
            and pager and type(paging.get("pageNum")) is int and type(paging.get("pageSize")) is int
            and (paging["pageNum"], paging["pageSize"]) == (pager["page"], pager["size"]))


def portal_menu_request(request, node):
    # The permission tree identifies a native portal selection call even
    # when the inventory only retained the request's field names.
    if request.method != "POST" or urlsplit(request.url).query:
        return False
    body = _object(request.post_data)
    route = node.get("route")
    menu_path = body.get("menuPath")
    if route and (not isinstance(menu_path, str) or menu_path.split("?", 1)[0] != route):
        return False
    if route and body.keys() == {"menuPath"}:
        return True
    return (body.keys() == {"menuId", "menuCode", "menuPath", "menuType"}
            and str(body["menuId"]) == node["id"]
            and all(isinstance(body[k], (str, int)) for k in ("menuCode", "menuPath", "menuType")))


def menu_request_role(request, path, node):
    """Classify a native read inside an already identified frame/view."""
    if path in REPORT_OPERATIONS and node["kind"] in ("report", "portal"):
        params = parse_qs(urlsplit(request.url).query, keep_blank_values=True)
        for key, values in parse_qs(request.post_data or "", keep_blank_values=True).items():
            params.setdefault(key, []).extend(values)
        cmd, op = params.get("cmd", [None]), params.get("op", [])
        if len(cmd) != 1 or len(op) != 1:
            return None
        step = cmd[0], op[0], request.method
        steps = REPORT_OPERATIONS[path]
        if step == steps[-1]:
            return "target"
        if step in steps[:-1] or step in REPORT_BOOTSTRAP:
            return "companion"
    if request.method != "POST" or urlsplit(request.url).query:
        return None
    if node["kind"] == "directory" and path in DISCLOSURE_TARGETS:
        return "target"
    if node["kind"] == "portal":
        if PORTAL_REPORT.fullmatch(path):
            return "target"
        if PORTAL_REPORT_OPTIONS.fullmatch(path):
            return "companion"
        if node["alias"] == "HL070":
            shape = set(_object(request.post_data))
            if shape == TRADE_TARGET:
                return "target"
            if shape in TRADE_AUXILIARY:
                return "companion"
    return None


def _signature(url, method, raw):
    if raw is not None and len(raw) <= MAX_BODY:
        return url, method, sha256(raw).digest()


class NativeActionTrace:
    """Join Chromium's initiator to an exact paused request in one document."""

    def __init__(self, session, frame, document, marker, maximum):
        self.session, self.frame, self.document, self.marker = session, frame, document, marker
        self.maximum = maximum
        self.seen = defaultdict(dict)
        self.count, self.overflow = 0, False
        self.changed = asyncio.Event()

    @staticmethod
    async def frame_document(session, frame):
        tree = (await session.send("Page.getFrameTree"))["frameTree"]
        matches = []

        def walk(branch):
            item = branch["frame"]
            if item["url"] + item.get("urlFragment", "") == frame.url and item.get("loaderId"):
                matches.append((item["id"], item["loaderId"]))
            for child in branch.get("childFrames", ()):
                walk(child)

        walk(tree)
        return matches[0] if len(matches) == 1 and not frame.is_detached() else None

    def observe(self, event):
        if ((event.get("frameId"), event.get("loaderId")) != self.document
                or event.get("type") not in ("XHR", "Fetch") or not event.get("requestId")
                or event.get("redirectResponse") is not None):
            return
        self.count += 1
        if self.count > self.maximum:
            self.overflow = True
        else:
            request = event["request"]
            body = request.get("postData", None if request.get("hasPostData") else "")
            if isinstance(body, str):
                signature = _signature(request["url"], request["method"], body.encode("utf-8", "surrogatepass"))
                if signature is not None:
                    initiator = event.get("initiator", {})
                    self.seen[signature][event["requestId"]] = initiator.get("type") == "script" and _marked(
                        initiator.get("stack"), self.marker)
        self.changed.set()

    async def verified(self, request):
        if request.frame != self.frame or self.overflow:
            return False
        raw = wire_body(request)
        if raw is None and request.post_data is None:
            raw = b""
        signature = _signature(request.url, request.method, raw)
        if signature is None:
            return False
        try:
            async with asyncio.timeout(TRACE_WAIT_SECONDS):
                while not (self.overflow or self.seen.get(signature)):
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError:
            return False
        if await self.frame_document(self.session, self.frame) != self.document:
            return False
        observed = self.seen.get(signature)
        # Identical requests are safe to recognize only when every matching
        # copy belongs to the action. MenuGate separately grants one target.
        return not self.overflow and bool(observed) and all(observed.values())


VIEW_JS = Path(__file__).with_name("native_menu_default_view.js").read_text(encoding="utf-8")
VIEW = "args => (" + VIEW_JS + ")(args, (" + REPORT_FRAME + "))"


class DefaultNativeMenus(NativeReport):
    def __init__(self, page, province, gate):
        super().__init__(page, province, gate)
        from .inspection import OPEN_JS, TREE_JS

        self.portal_tree = TREE_JS
        self.portal_click = "args => { const read = (" + TREE_JS + "); const find = (" + OPEN_JS + ");" + r"""
          const {path, id, ancestor, marker} = args;
          const nodes = read().menus;
          const permitted = nodes.filter(n => n.id && n.source !== 'loaded_navigation_dom');
          const exact = n => JSON.stringify(n.path) === JSON.stringify(path);
          const matches = permitted.filter(exact);
          if (matches.length !== 1 || matches[0].id !== id) return false;
          const title = path[path.length - 1];
          const sameLabel = permitted.filter(n => n.path.at(-1) === title);
          const native = nodes.filter(n => n.source === 'loaded_navigation_dom' && !n.id && !n.route &&
            n.path.length === 1 && n.path[0] === title);
          const preferred = native.length === 1 && sameLabel.length === 1 ? native[0] : matches[0];
          const found = find({...preferred, route: null, is_directory: ancestor, route_requires_click: true});
          if (ancestor && found.method === 'loaded_dom_directory_expanded') return true;
          const el = found.native_selector && document.querySelector(found.native_selector);
          if (!el?.isConnected || !el.getClientRects().length || el.closest('[hidden],[inert],[aria-hidden="true"]')) return false;
          if (!ancestor && preferred === matches[0]) {
            const domId = el.dataset.menuId || el.getAttribute('index') || el.__vue__?.index;
            if (String(domId).split('?')[0] !== id) return false;
          }
          if (ancestor) el.click();
          else ({[marker]() { HTMLElement.prototype.click.call(el); }})[marker]();
          return true;
        }"""
        self.trace = None
        self.prepared = None

    async def loaded(self):
        if same_route(self.page.url, ENTRY, self.origin):
            return await super().loaded()
        if same_route(self.page.url, PORTAL, self.origin) and (await self.signals(self.page)).get("ready"):
            tree = await self.page.evaluate(self.portal_tree)
            if tree.get("truncated"):
                raise MenuIssue("native_menu_tree_truncated")
            return tree["menus"]
        return []

    async def open_entry(self):
        if not any(same_route(self.page.url, entry, self.origin) for entry in (PORTAL, ENTRY)):
            raise MenuIssue("native_menu_entry_unproved")
        await self.page.goto(self.origin + self.gate.entry, wait_until="domcontentloaded", timeout=self.timeout)

    def view_args(self, node, phase, **fields):
        return {"node": node, "phase": phase, "entry": PORTAL if node["kind"] == "portal" else ENTRY,
                "origin": self.origin, **fields}

    async def open(self, node):
        self.prepared = self.trace = None
        await self.arm(self.page)
        nodes = await self.loaded()
        if self.gate.menu.resolve(nodes) != node:
            raise MenuIssue("native_menu_identity_changed")
        if node["kind"] == "portal":
            for depth in range(1, len(node["path"])):
                ancestor = node["path"][:depth]
                parents = [row for row in nodes if row.get("id") and row.get("source") != "loaded_navigation_dom"
                           and row["path"] == ancestor]
                if len(parents) == 1:
                    await self.page.evaluate(self.portal_click, {"path": ancestor, "id": parents[0]["id"], "ancestor": True})
                    await self.gate.wait_idle(quiet=.15)
                    if not self.gate.can_start():
                        return
            marker = await self._start_trace(self.page.main_frame, f"pmosMenuOpen_{uuid4().hex}")
            if not marker:
                raise MenuIssue("native_menu_active_document_unproved")
            if not self.gate.can_start():
                return
            opened = await self.page.evaluate(self.portal_click, {**node, "ancestor": False, "marker": marker})
        else:
            args = _tree_args(self.origin, {"entry": ENTRY}, node, nodes)
            if not args:
                raise MenuIssue("native_menu_disclosure_path_unproved")
            deadline = asyncio.get_running_loop().time() + self.gate.timeout
            expanded = 0
            while self.gate.can_start():
                value = await self.page.evaluate(OPEN_DISCLOSURE_JS, {**args, "action": "prepare_entry",
                                                 "waitMs": 0, "expandedThrough": expanded})
                if value.get("prepared"):
                    break
                expanded = value.get("expandedThrough", expanded)
                if (value.get("reason") not in ("disclosure_ancestor_not_expanded", "disclosure_tree_node_missing")
                        or asyncio.get_running_loop().time() >= deadline):
                    raise MenuIssue(value.get("reason", "native_menu_open_failed"))
                await asyncio.sleep(.15)
            else:
                return
            if not self.gate.can_start():
                return
            value = await self.page.evaluate(OPEN_DISCLOSURE_JS, {**args, "action": "click", "waitMs": 0})
            opened = value.get("opened")
        if not opened:
            raise MenuIssue("native_menu_open_failed")

    async def directory_view(self, node, *, configuration=False):
        return await self.page.evaluate(VIEW, self.view_args(node, "configuration" if configuration else "active"))

    async def owns_frame(self, frame, node, url, *, opening=False, admission=None):
        if node["kind"] != "portal":
            return await super().owns_frame(frame, node, url, opening=opening, admission=admission)
        if not same_origin(url, self.origin) or not same_route(self.page.url, PORTAL, self.origin):
            return False
        if frame == self.page.main_frame:
            return bool(await frame.evaluate(VIEW, self.view_args(node, "active")))
        if frame.parent_frame != self.page.main_frame:
            return False
        handle = await self.page.evaluate_handle(VIEW, self.view_args(node, "portal_frame", opening=opening))
        try:
            owner = handle.as_element()
            if owner is None or await owner.content_frame() != frame:
                return False
            src = await owner.evaluate("e => e.isConnected ? e.src : null")
            return same_origin(src or "", self.origin) and document_url(src) == document_url(url)
        finally:
            await handle.dispose()

    async def ready(self, node):
        if node["kind"] == "report":
            return await super().ready(node)
        deadline = asyncio.get_running_loop().time() + self.gate.timeout
        while self.gate._can_send() and asyncio.get_running_loop().time() < deadline:
            flags = await self.signals(self.page)
            if self.gate.current_unavailable():
                return None, True
            if flags.get("ready"):
                frame = (self.page.main_frame if (await self.directory_view(node) if node["kind"] == "directory" else
                         await self.owns_frame(self.page.main_frame, node, self.page.url)) else None)
                if frame is None and node["kind"] == "portal":
                    frame = await self.report_frame(node)
                if frame is not None:
                    status = flags if frame == self.page.main_frame else await self.signals(frame)
                    if (status.get("ready") or status.get("unavailable")) and not self.gate.closed:
                        return frame, status.get("unavailable", False)
            await asyncio.sleep(.15)
        return None, False

    async def prepare(self, frame, node, day, item):
        self.trace = None
        if frame != self.page.main_frame:
            await self.arm(frame)
        marker = f"pmosMenuQuery_{uuid4().hex}"
        snapshot = await frame.evaluate(VIEW, self.view_args(node, "snapshot", marker=marker))
        if snapshot is None:
            raise MenuIssue("native_menu_active_view_unproved")
        item.update(active_menu=self.gate.menu.receipt(), controls=snapshot)
        if not snapshot["query_button"]:
            raise MenuIssue("native_menu_query_button_not_unique")
        self.prepared = snapshot
        return marker

    async def click(self, frame, node, prepared):
        if not await self._start_trace(frame, prepared) or not self.gate.can_start():
            return False
        return await frame.evaluate(VIEW, self.view_args(node, "click", marker=prepared, expected=self.prepared))

    async def _start_trace(self, frame, marker):
        document = await NativeActionTrace.frame_document(self.gate.cdp, frame)
        if document is None:
            return None
        self.trace = NativeActionTrace(self.gate.cdp, frame, document, marker, 2 * self.gate.limits.http_routes)
        return marker

    async def verifies_navigation(self, request):
        return self.trace and self.trace.marker.startswith("pmosMenuOpen_") and await self.trace.verified(request)

    async def verifies_query(self, request, node):
        if not self.trace or not await self.trace.verified(request):
            return False
        return bool(await request.frame.evaluate(VIEW, self.view_args(node, "wire", marker=self.trace.marker)))
