"""Bounded, native menu reconnaissance separate from the production task ledger."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urljoin, urlsplit
from uuid import uuid4

from . import periods, platform
from .browser.attach import AttachError
from .browser.native_menu_defaults import (DIRECTORY_CONFIGURATION, DefaultNativeMenus, directory_request,
                                           menu_request_role, portal_menu_request)
from .browser.native_menu_observation import (ENTRY, PORTAL, SERVICE_TEXT, MenuIssue, NativeReport, document_url,
                                               same_origin, same_route)
from .browser.native_menu_redirects import REDIRECTS, RedirectChain, meter_redirects
from .browser.observation import EvidenceLog, ensure_unblocked, province_owner, request_structure, save_bytes
from .browser.transport import MAX_RESPONSE_BYTES
from .contracts import canonical
from .finereport import MAPPING_PATH, PATH as FORM_PATH, REPORT_PATH, REPORT_STAGES, SESSION_END, STAGES, html_rows
from .ledger import validate_ledger_path
from .production_accounting import pacing_wait
from .production_handoff import ensure_receipt
from .production_ownership import DISCLOSURE_TARGETS
from .production_quarantine import _stopped_worker, _unchanged_ledger
from .province_registry import registration
from .recon import _background_paths, _telemetry_paths
from .sampling import _attach_or_stop
from .state import StateStore
from .validate import classify_envelope

HTTP_PROTECTION = {401, 403, 412, 429}
BUDGET_STOPS = {"native_menu_business_limit", "native_menu_shared_entry_limit", "native_menu_batch_business_limit",
                "native_menu_route_limit"}
TELEMETRY = {"/px-gateway/exception/sendError"}
SIDE_STATUS = "/px-service-omemberregister-sncyh/powerUser/showSelfDisciplineDialog"
# The Heilongjiang disclosure entry makes eight POSTs on these six routes.
ENTRY_CONFIG_PATHS = frozenset("/px-settlement-infpubquery/" + route for route in (
    "ipHomeMenu/queryParent",
    "ipHomeMenu/changeInformationTypeIdNew",
    "ipProvinceUrl/queryProvinceUrlList",
    "pSysparamConfig/getFootProg",
    "pSysparamConfig/getFootContact",
    "ipNoticeApply/getRollNoticeApplyData",
))
CHROME_NEW_TAB_KINDS = {"chrome://new-tab-page/": "chrome_new_tab_page", "chrome://newtab/": "chrome_new_tab"}
REFUSAL_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"})
MAX_REFUSAL_GROUPS = 200
QUIET = 0.6
STATIC_SUFFIX = re.compile(r"\.(?:css|m?js|png|jpe?g|gif|svg|ico|webp|woff2?|ttf|otf|mp[34]|webm)$", re.I)
REPORT_ENDPOINTS = {FORM_PATH: STAGES[-1], REPORT_PATH: REPORT_STAGES[-1]}
REPORT_PREFIX = "/px-basesystem-reportform/"
DEFAULT_BUSINESS = {"navigation", "automatic", "companion", "target"}
BUSINESS = {"business", "shared_entry", "report_document"} | DEFAULT_BUSINESS


@dataclass(frozen=True)
class Limits:
    menu_business: int
    shared_entry_business: int
    batch_business: int
    http_routes: int

    def __post_init__(self):
        if any(type(n) is not int or n <= 0 for n in asdict(self).values()):
            raise ValueError("native_menu_positive_limits_required")


@dataclass(frozen=True)
class Menu:
    alias: str
    path: tuple[str, ...]
    identity_sha256: str
    kind: str | None = None

    def receipt(self):
        value = asdict(self)
        if self.kind is None:
            del value["kind"]
        return value

    @property
    def entry(self):
        return PORTAL if self.kind == "portal" else ENTRY

    def matches_path(self, node):
        if self.kind is None:
            return _disclosure_path(node.get("path")) == self.path
        sources = ("loaded_component_or_router", "loaded_dom") if self.kind == "portal" else (
            "loaded_disclosure_component",)
        return (node.get("source") in sources and node.get("frame_index", 0) == 0
                and _disclosure_path(node.get("path")) == self.path)

    def resolve(self, nodes):
        matches = ([node for node in nodes if self.matches_path(node)] if self.kind else
                   [node for node in nodes if tuple(node.get("path", ())) == self.path])
        if (len(matches) != 1 or not isinstance(matches[0].get("id"), str)
                or sha256(matches[0]["id"].encode()).hexdigest() != self.identity_sha256
                or (self.kind != "directory" and any(
                    _disclosure_path(node.get("path"))[:len(self.path)] == self.path
                    and len(node["path"]) > len(self.path) for node in nodes))):
            raise MenuIssue("native_menu_identity_changed")
        chosen = matches[0]
        info_code = chosen.get("info_code")
        if not isinstance(info_code, str) or not info_code.strip():
            info_code = None  # A view without an information code must echo the node ID.
        node = {"id": chosen["id"], "path": list(self.path), "info_code": info_code,
                "component": chosen.get("component"), "source_unique": info_code is not None
                and sum(item.get("info_code") == info_code for item in nodes) == 1}
        if self.kind:
            node.update(kind=self.kind, alias=self.alias, route=chosen.get("route"))
        return node


def _disclosure_path(path):
    if not isinstance(path, list) or not path or not all(isinstance(label, str) for label in path):
        return ()
    return ("disclosure", *path[1:]) if path[0] in ("综合披露", "disclosure") else tuple(path)


def plan_menus(province, names, specs, tree_path, *, default_conditions=False):
    if (not names or len(set(names)) != len(names) or
            any(not isinstance(alias, str) or not re.fullmatch(r"HL\d{3,5}", alias) for alias in names)):
        raise ValueError("native_menu_aliases_invalid")
    if tree_path.is_symlink() or not tree_path.is_file():
        raise ValueError("native_menu_reviewed_tree_required")
    payload = tree_path.read_bytes()
    tree = json.loads(payload)
    if (not isinstance(tree, dict) or tree.get("schema") != "pmos-menu-tree/1" or tree.get("province") != province.id
            or tree.get("valid") is False or tree.get("truncated")
            or tree.get("requests", {}).get("business_seen") != 0 or tree.get("requests", {}).get("needs_review")
            or not isinstance(tree.get("menus"), list)):
        raise ValueError("native_menu_reviewed_tree_invalid")
    inventory_payload = (province.directory / "inventory.json").read_bytes()
    inventory = json.loads(inventory_payload)
    if inventory.get("province") != province.id or inventory.get("schema") != "pmos-structural-inventory/1":
        raise ValueError("native_menu_inventory_invalid")
    sources = [spec.source for spec in specs.values()]
    registered_paths = {_disclosure_path(source.get("menu_path")) for source in sources}
    registered_digests = {source.get("menu_identity_sha256") for source in sources}
    plan = []
    for alias in names:
        rows = [row for row in inventory["entries"] if row.get("id") == alias]
        if len(rows) != 1:
            raise ValueError("native_menu_alias_not_reviewed:" + alias)
        path = _disclosure_path(rows[0].get("menu_path"))
        kind = None
        if default_conditions:
            source = rows[0].get("source_kind")
            if path and path[0] == "disclosure":
                kind = {"linked_report": "report", "disclosure_record_query": "directory"}.get(source)
            elif source in ("report", "trade_report", "navigation_entry"):
                kind = "portal"
        supported = kind is not None if default_conditions else path[:1] == ("disclosure",)
        if len(path) < 2 or not supported or alias in specs or path in registered_paths:
            status = "native_menu_not_unregistered" if default_conditions else "native_menu_not_unregistered_disclosure"
            raise ValueError(status + ":" + alias)
        planned = Menu(alias, path, "", kind)
        matches = [node for node in tree["menus"] if planned.matches_path(node)
                   and (kind is not None or node.get("source") == "loaded_disclosure_component")]
        if (len(matches) != 1 or (kind != "directory" and matches[0].get("is_directory"))
                or not isinstance(matches[0].get("id"), str)
                or not matches[0]["id"].strip()):
            raise ValueError("native_menu_reviewed_node_not_unique:" + alias)
        digest = sha256(matches[0]["id"].encode()).hexdigest()
        if digest in registered_digests or any(menu.identity_sha256 == digest for menu in plan):
            raise ValueError("native_menu_identity_already_registered:" + alias)
        plan.append(Menu(alias, path, digest, kind))
    return plan, {"menu_tree_sha256": sha256(payload).hexdigest(), "inventory_sha256": sha256(inventory_payload).hexdigest()}


def _service_unavailable(body):
    return (isinstance(body, dict) and platform.business_status(body) == "5030"
            and body.get("error") == "Microservice internal exception"
            and re.match(SERVICE_TEXT, platform.message_text(body)) is not None)


def _response_shape(body, *, report=False):
    rows = None
    if isinstance(body, list):
        rows = body
    elif isinstance(body, dict):
        data = body.get("data")
        for container in (data, data.get("page") if isinstance(data, dict) and report else None, body):
            if isinstance(container, list):
                rows = container
                break
            if isinstance(container, dict):
                lists = [container[key] for key in ("rows", "list", "records", "content", "items", "dataList", "tableData")
                         if isinstance(container.get(key), list)]
                if len(lists) == 1:
                    rows = lists[0]
                    break
    row_count = len(rows) if rows is not None else None
    if report and rows is None and isinstance(body, dict):
        html = body.get("htmlTag", body.get("html"))
        if isinstance(html, str):
            row_count = len(html_rows(html))
    return {"response_fields": sorted(body)[:200] if isinstance(body, dict) else [], "rows": row_count,
            "row_fields": sorted({key for row in rows if isinstance(row, dict) for key in row})[:200]
            if rows is not None else []}


def _json_body(payload):
    try:
        return json.loads(payload)
    except (ValueError, UnicodeError):
        return None


def _normalized_path(path):
    return "/".join(part.split(";", 1)[0] for part in unquote(path).split("/")).rstrip("/").lower()


def _report_target(request, path):
    cmd, op, method = REPORT_ENDPOINTS[path]
    if request.method != method:
        return False
    params = parse_qs(urlsplit(request.url).query, keep_blank_values=True)
    for key, values in parse_qs(request.post_data or "", keep_blank_values=True).items():
        params.setdefault(key, []).extend(values)
    return params.get("op") == [op] and params.get("cmd") == ([cmd] if cmd is not None else None)


ENTRY_CONFIG_NORMALIZED = frozenset(map(_normalized_path, ENTRY_CONFIG_PATHS))


def _refused_path(url, origin):
    if not same_origin(url, origin):
        return "<off-origin>"
    path = urlsplit(url).path
    if len(path) > 512:
        return "<redacted-path>"
    parts = []
    for part in path.split("/"):
        # Split before decoding so an encoded slash can't expose a matrix value.
        name = unquote(part).split(";", 1)[0].lower()
        if name and (not re.fullmatch(r"[a-z0-9._-]{1,80}", name)
                     or re.fullmatch(r"[0-9]+|[0-9a-f-]{16,}", name)):
            name = ":redacted"
        parts.append(name)
    return "/".join(parts).rstrip("/") or "/"


def _extra_page_kind(url, origin):
    if url in CHROME_NEW_TAB_KINDS:
        return CHROME_NEW_TAB_KINDS[url]
    if url.partition(":")[0] in ("chrome", "chrome-untrusted", "edge", "about", "devtools"):
        return "browser_internal"
    return "same_origin_tab" if same_origin(url, origin) else "other_tab"


class MenuGate:
    """Reserve one durable row per forward, including every applicable counter."""

    def __init__(self, page, province, path, plan, limits, state, stopped, *, paths=(), log=None, interval=None):
        self.page, self.origin = page, province.origin
        self.path, self.state, self.user_stop = path, state, stopped
        self.plan, self.limits = tuple(plan), limits
        self.default_conditions = bool(self.plan and self.plan[0].kind is not None)
        self.entry = ENTRY
        self.timeout = province.policy.request_timeout_seconds
        self.interval = province.policy.response_interval_seconds if interval is None else interval
        self.paths = frozenset(_normalized_path(path) for path in paths)
        self.login_routes = province.browser.get("login_routes", ["#/outNet", "#/login", "/login", "/signin"])
        self.background = platform.NATIVE_BACKGROUND_PATHS | frozenset(_background_paths(province))
        self.telemetry = TELEMETRY | frozenset(_telemetry_paths(province))
        self.log = EvidenceLog(path / "requests.jsonl") if log is None else log
        self.used, self.per_menu, self.categories = Counter(), Counter(), Counter()
        self.targets = {}
        self.refused, self.refused_overflow = Counter(), 0
        self.browser_preflight = None
        self.results = []
        self.frame_admissions = []
        self.errors = set()
        self.reason, self.closed, self.blocked = None, False, False
        self.stopped = asyncio.Event()
        self.serial = asyncio.Lock()
        self._handlers, self._tasks, self._tracked = set(), set(), set()
        self._documents, self._completion = {}, {}
        self._last_end, self._activity = None, 0
        self.stage, self.menu, self.node, self.frame = "login_check", None, None, None
        self.native, self.next_menu = None, 0
        self._mapped_report = self._report_frame = self._report_document_sequence = None
        self.redirect_chain = self.cdp = None

    def record(self, event, **fields):
        try:
            self.log.append({"event": event, **fields})
        except (OSError, ValueError):
            self.reason = "native_menu_evidence_write_failed"
            self.closed = True
            self.stopped.set()
            self._block(self.reason)
            raise ValueError(self.reason) from None

    def _block(self, reason):
        self.blocked = True
        try:
            self.state.block(reason, category="observation", keepalive_allowed=False)
        except (OSError, ValueError):
            self.errors.add("native_menu_block_write_failed")

    def issue(self, reason, **fields):
        if reason not in self.errors:
            self.errors.add(reason)
            self.record("native_menu_issue", reason=reason, **fields)

    def stop(self, reason, *, block=True, source=None):
        if not self.blocked and (not self.reason or block):
            self.reason = reason
        if block and not self.blocked:
            self._block(reason)
        self.closed = True
        self.stopped.set()
        try:
            self.issue(reason, source=source, menu=self.menu.alias if self.menu else None)
        except ValueError:
            pass  # record() already protected the instance.

    def select(self, menu, node):
        if self.closed or self.next_menu >= len(self.plan) or menu != self.plan[self.next_menu]:
            raise MenuIssue("native_menu_outside_plan")
        self.next_menu += 1
        self.stage, self.menu, self.node, self.frame = "open", menu, node, None
        self._documents.clear()
        self._mapped_report = self._report_frame = self._report_document_sequence = None

    def current_unavailable(self):
        return self.menu is not None and any(r["menu"] == self.menu.alias and r.get("service_unavailable")
                                            for r in self.results)

    def loaded_document(self, frame):
        return self._documents.get(frame) == document_url(frame.url)

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)

        def done(task):
            self._tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                self.stop("observation_unknown_request")

        task.add_done_callback(done)

    async def wait_idle(self, quiet=0):
        deadline = asyncio.get_running_loop().time() + self.timeout
        while True:
            tasks = (self._handlers | self._tasks) - {asyncio.current_task()}
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=max(0, deadline - asyncio.get_running_loop().time()))
                if pending:
                    self.stop("observation_unknown_request")
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    return
            elif quiet and not self.closed:
                before = self._activity
                await asyncio.sleep(quiet)
                if before == self._activity and not (self._handlers or self._tasks):
                    return
                if asyncio.get_running_loop().time() >= deadline:
                    self.stop("native_menu_traffic_not_settled")
                    return
            else:
                return

    def counts(self):
        return {"http_routes": self.used["http_routes"], "batch_business": self.used["batch_business"],
                "shared_entry_business": self.used["shared_entry_business"],
                "menu_business": {menu.alias: self.per_menu[menu.alias] for menu in self.plan},
                "route_categories": dict(self.categories)}

    def note_refused(self, url, method, stage, category):
        method = method if method in REFUSAL_METHODS else "OTHER"
        identity = method, _refused_path(url, self.origin), stage, category
        if identity in self.refused or len(self.refused) < MAX_REFUSAL_GROUPS:
            self.refused[identity] += 1
        else:
            self.refused_overflow += 1

    def refusal_receipt(self):
        return {"refused_routes": [{"method": method, "path": path, "stage": stage, "category": category, "count": count}
                                   for (method, path, stage, category), count in sorted(self.refused.items())],
                "refused_routes_overflow": self.refused_overflow}

    def _can_send(self):
        if self.closed:
            return False
        if self.user_stop.is_set() or self.state.control().get("stop_all") is not True:
            self.stop("native_menu_worker_stop_changed", block=False)
            return False
        if self.state.blocked():
            self.stop("native_menu_instance_blocked", block=False)
            return False
        return True

    def _next_counts(self, category, menu):
        business = category in BUSINESS
        shared = category == "shared_entry"
        return (self.used["http_routes"] + 1, self.used["batch_business"] + business,
                self.used["shared_entry_business"] + shared, self.per_menu[menu.alias] + business if menu else None)

    def budget_available(self, category, context):
        routes, total, entry, menu_total = self._next_counts(category, context[1])
        checks = (
            (routes, self.limits.http_routes, "native_menu_route_limit"),
            (total, self.limits.batch_business, "native_menu_batch_business_limit"),
            (entry, self.limits.shared_entry_business, "native_menu_shared_entry_limit"),
            (menu_total, self.limits.menu_business, "native_menu_business_limit"),
        )
        for used, limit, reason in checks:
            if used is not None and used > limit:
                self.stop(reason, block=False)
                return False
        return True

    def reserve(self, category, structure, context):
        stage, menu = context
        alias = menu.alias if menu else None
        # The one-target allowance is consumed with the durable reservation.
        # A failed response can never make room for a different request.
        if category == "target" and (alias is None or alias in self.targets):
            return None
        if not self.budget_available(category, context):
            return None
        routes, total, entry, menu_total = self._next_counts(category, menu)
        reservation = {"sequence": routes, "stage": stage, "menu": alias, "category": category,
                       "http_routes": routes, "batch_business": total, "shared_entry_business": entry,
                       "menu_business": menu_total, **structure}
        self.record("native_menu_route_reserved", **reservation)
        self.used.update(http_routes=1, batch_business=total - self.used["batch_business"],
                         shared_entry_business=entry - self.used["shared_entry_business"])
        if menu_total is not None:
            self.per_menu[alias] = menu_total
        self.categories[category] += 1
        if category == "target":
            self.targets[alias] = reservation
        return reservation

    def can_start(self):
        if not self._can_send():
            return False
        if self.default_conditions and self.used["http_routes"] >= self.limits.http_routes:
            self.stop("native_menu_route_limit", block=False)
            return False
        return True

    def ended(self):
        self._last_end = asyncio.get_running_loop().time()

    async def space(self):
        if self._last_end is None:
            return
        delay = self._last_end + self.interval - asyncio.get_running_loop().time()
        if delay > 0:
            try:
                await asyncio.wait_for(self.stopped.wait(), delay)
            except TimeoutError:
                pass

    def _aux_category(self, path):
        if path in self.background:
            return "keepalive" if path.endswith(("/forAWhile", "/refreshExpireTime")) else "background"
        return "auth" if path in platform.GATE_AUTH_PATHS else None

    def redirect_category(self, request, destination, method, category):
        path = urlsplit(destination).path
        normalized = _normalized_path(path)
        if normalized in self.paths or path in self.telemetry:
            return False
        if normalized in ENTRY_CONFIG_NORMALIZED and (self.stage != "entry" or category != "shared_entry"):
            return False
        if category == "static":
            return method in ("GET", "HEAD") and STATIC_SUFFIX.search(path) is not None
        if category in ("shared_entry", "business"):
            # A redirect on the already observed endpoint can inherit its
            # menu identity. A different endpoint needs its own native proof.
            return (not normalized.startswith(REPORT_PREFIX) and path == urlsplit(request.url).path
                    and method == request.method)
        return category in ("auth", "background", "keepalive") and category == self._aux_category(path)

    def redirect_structure(self, original, hop, wire):
        if hop.category not in ("business", "shared_entry"):
            return {"method": hop.method, "path": urlsplit(hop.url).path}
        if hop.method == "POST" and (not isinstance(wire.get("postData"), str)
                                     or wire["postData"] != original.post_data):
            return None
        # request_structure expects a Playwright-shaped object. The original
        # body has already been verified by the new hop's wire fact.
        return request_structure(SimpleNamespace(url=hop.url, method=hop.method, post_data=wire.get("postData")))

    async def _default_business(self, request, path):
        if (self.stage not in ("open", "query") or self.node is None
                or request.resource_type not in ("xhr", "fetch")):
            return None
        is_main = request.frame == self.page.main_frame
        kind = self.node["kind"]
        if self.stage == "query" and request.frame != self.frame:
            return None
        if kind == "directory":
            if not is_main:
                return None
            if self.stage == "open" and path == DIRECTORY_CONFIGURATION and request.method == "POST" and not urlsplit(request.url).query:
                return "automatic" if await self.native.directory_view(self.node, configuration=True) else None
            active = await self.native.directory_view(self.node)
            if not active:
                return None
        elif kind == "portal" and is_main:
            if self.stage == "open" and portal_menu_request(request, self.node):
                return "navigation" if await self.native.verifies_navigation(request) else None
            if not await self.native.owns_frame(request.frame, self.node, request.frame.url):
                return None
        elif is_main or kind == "report" and (request.frame != self._report_frame or
                                               path != urlsplit(self._documents[request.frame]).path):
            return None
        elif path in REPORT_ENDPOINTS and path != urlsplit(self._documents[request.frame]).path:
            return None
        role = menu_request_role(request, path, self.node)
        if not role:
            return None
        if kind == "directory":
            # The shared path is only useful after the live column is proved.
            pager = active if self.stage == "open" else (self.native.prepared or {}).get("pager")
            if not directory_request(request, path, self.node, pager):
                return None
        if self.stage == "open":
            return "automatic"
        return role

    async def _category(self, request, path, admission):
        if admission is not None:
            admission.update(step="request_frame", request_frame="unavailable")
        frame, method, resource = request.frame, request.method, request.resource_type
        is_main = frame == self.page.main_frame
        if frame is None:
            return None
        if admission is not None:
            admission.update(step="request_scope", request_frame="main" if is_main else "child")
        if frame.page != self.page or getattr(request, "service_worker", None):
            return None
        if request.redirected_from is not None:
            return None  # Automatic follow-ups have their own Chromium admission.
        normalized = _normalized_path(path)
        report_route = normalized.startswith(REPORT_PREFIX)
        # Reviewed directory list endpoints are shared. Only the directory
        # scope below can admit one, after binding it to the active column.
        shared_directory = (self.default_conditions and self.node is not None and self.node["kind"] == "directory"
                            and path in DISCLOSURE_TARGETS)
        if normalized in self.paths and not shared_directory:
            return None
        if self.stage == "entry" and is_main and resource == "document":
            return "document" if method == "GET" and document_url(request.url) == self.origin + urlsplit(self.entry).path else None
        if not is_main:
            if resource == "document":
                if self.node is None or self.stage != "open" or method != "GET" or frame in self._documents:
                    return None
                if self.default_conditions and self.node["kind"] == "portal":
                    if not (path.startswith("/pxf-") or path in REPORT_ENDPOINTS):
                        return None
                    return "report_document" if await self.native.owns_frame(frame, self.node, request.url, opening=True) else None
                if self.default_conditions and self.node["kind"] == "directory":
                    return None
                if report_route:
                    admission["step"] = "mapping_match"
                    if (path not in REPORT_ENDPOINTS or self._mapped_report is None or self._report_frame is not None
                            or document_url(request.url) != self._mapped_report[0]):
                        return None
                    admission["mapping_sequence"] = self._mapped_report[1]
                    if not await self.native.owns_frame(frame, self.node, request.url, opening=True, admission=admission):
                        return None
                    admission["owner_verified"] = True
                    return "report_document"
                if self.default_conditions or self._mapped_report is not None:
                    return None
                return "document" if await self.native.owns_frame(frame, self.node, request.url) else None
            if not self.loaded_document(frame):
                return None
            if self.frame is not None and frame != self.frame:
                return None
            if self.node is None or not await self.native.owns_frame(
                    frame, self.node, frame.url, opening=frame == self._report_frame and self.stage == "open"):
                return None
        elif resource == "document":
            return None
        if path == MAPPING_PATH:
            if (self.stage != "open" or not is_main or method != "POST" or resource not in ("xhr", "fetch")
                    or self._report_frame is not None or (self.default_conditions and self.node["kind"] != "report")):
                return None
            body = _json_body(request.post_data or "")
            return "shared_entry" if (self.node["source_unique"] and isinstance(body, dict)
                                      and body.get("tableName") == self.node["info_code"]) else None
        if path in self.telemetry:
            return None
        if normalized in ENTRY_CONFIG_NORMALIZED:
            # Do not let these routes inherit another stage's generic admission.
            if (is_main and self.stage == "entry" and self.entry == ENTRY and method == "POST" and path in ENTRY_CONFIG_PATHS
                    and resource in ("xhr", "fetch")):
                return "shared_entry"
            return None
        if self.default_conditions and shared_directory:
            return await self._default_business(request, path)
        if report_route and (is_main or frame != self._report_frame or self.stage not in ("open", "prepare", "query")):
            return None
        if auxiliary := self._aux_category(path):
            return auxiliary
        if self.default_conditions and path in REPORT_ENDPOINTS:
            return await self._default_business(request, path)
        if method in ("GET", "HEAD") and resource in platform.GATE_STATIC_TYPES:
            return "static"
        if self.stage == "entry" and is_main and path == SIDE_STATUS and method == "POST":
            return "business"
        if self.default_conditions:
            return await self._default_business(request, path)
        # Only the current native report frame may issue an as yet unknown
        # business path, and only while operating that report's own controls.
        if not is_main and (self.stage == "open" or (frame == self.frame and self.stage in ("prepare", "query"))) and method in ("GET", "POST"):
            if frame == self._report_frame and path != urlsplit(self._documents[frame]).path:
                return None
            return "business" if resource in ("xhr", "fetch") else None
        return None

    def _remember_mapping(self, body, reserved):
        self._mapped_report = None
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or data.get("tableName") != self.node["info_code"]:
            return
        value = data.get("url")
        if not isinstance(value, str) or not value.strip():
            return
        try:
            url = document_url(urljoin(self.page.url, value))
            if same_origin(url, self.origin) and urlsplit(url).path in REPORT_ENDPOINTS:
                self._mapped_report = url, reserved["sequence"]
        except ValueError:
            pass

    async def _deny(self, route):
        try:
            await route.abort("blockedbyclient")
        except Exception:
            self.stop("native_menu_route_abort_unknown")

    def _finish(self, reserved, **fields):
        observed = {**reserved, **fields}
        self.record("native_menu_route_finished", **observed)
        if reserved["menu"] is not None:
            self.results.append(observed)

    async def _response(self, request, reserved, chain):
        response = await request.response()
        depth = 0
        while True:
            if response is None:
                if chain.refused_status is None:
                    raise ValueError("native_menu_response_missing")
                self._finish(reserved, http_status=chain.refused_status, redirect="refused")
                return
            if response.status not in REDIRECTS:
                break
            if depth >= len(chain.hops):
                self._finish(reserved, http_status=response.status, redirect="refused")
                if not self.reason:
                    self.stop("native_menu_redirect_unattributed")
                return
            self._finish(reserved, http_status=response.status, redirect="follow_up")
            hop = chain.hops[depth]
            response = await hop.response
            if hop.reservation is None:
                return  # The follow-up was refused at request stage.
            request, reserved = (response.request if response else request), hop.reservation
            depth += 1
        status = response.status
        if status in HTTP_PROTECTION:
            self.stop(f"observation_http_{status}")
        if not await self._completion[request]:
            raise ValueError("native_menu_response_incomplete")
        category, stage = reserved["category"], reserved["stage"]
        observed = {"http_status": status}
        if category != "static":
            body_bytes = await response.body()
            if len(body_bytes) > MAX_RESPONSE_BYTES:
                raise ValueError("native_menu_response_too_large")
            body = _json_body(body_bytes)
            code = platform.business_status(body)
            message = platform.message_text(body)
            unavailable = _service_unavailable(body) or (self.default_conditions and (code == "5030" or status == 503))
            observed.update(business_status=code, service_unavailable=unavailable,
                            **_response_shape(body, report=self.default_conditions and category == "target"))
            fault = classify_envelope(body, status) if isinstance(body, dict) else None
            protection = {"auth": "observation_business_unauthenticated", "permission": "observation_business_denied",
                          "rate_limit": "observation_rate_limited"}.get(fault.category if fault else None)
            text = body_bytes[:200000].decode("utf-8", "replace") if body is None else message
            if protection:
                self.stop(protection)
            elif self.default_conditions and SESSION_END in body_bytes:
                self.stop("observation_business_unauthenticated")
            elif code == "412" or re.search(r"验证码|captcha", message, re.I):
                self.stop("observation_captcha")
            elif platform.RATE_LIMIT_TEXT.search(text) or platform.NETWORK_CHANGED_TEXT.search(text):
                self.stop("observation_rate_limited")
            elif re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password\b", text, re.I):
                self.stop("observation_login_form")
            if (category in BUSINESS or category == "document") and reserved["menu"] is not None:
                digest = sha256(body_bytes).hexdigest()
                relative = "originals/" + digest + ".bin"
                save_bytes(self.path / relative, body_bytes)
                _sync_directory(self.path / "originals")
                _sync_directory(self.path)
                observed.update(sha256=digest, original=relative, bytes=len(body_bytes))
            if (stage == "entry" and reserved["path"] == SIDE_STATUS and code == "303" and status == 200):
                pass
            elif not unavailable and (status >= 400 or (code is not None and code not in platform.SUCCESS_STATUS)):
                self.stop("native_menu_response_error")
        elif status >= 400:
            self.issue("native_menu_static_http_error", http_status=status)
        self._finish(reserved, **observed)
        if (not self.closed and category == "shared_entry" and reserved["path"] == MAPPING_PATH
                and status == 200 and code in platform.SUCCESS_STATUS and fault is None):
            self._remember_mapping(body, reserved)
        if category in ("document", "report_document") and reserved["menu"] is not None and 200 <= status < 300:
            self._documents[request.frame] = document_url(request.url)
            if category == "report_document":
                self._report_frame, self._report_document_sequence = request.frame, reserved["sequence"]

    async def handle(self, route):
        request = route.request
        task = asyncio.current_task()
        self._handlers.add(task)
        self._activity += 1
        context = self.stage, self.menu
        admission = ({"step": "route_lock", "request_frame": "unchecked", "owner_verified": False}
                     if context[0] == "open" and request.resource_type == "document"
                     and _normalized_path(urlsplit(request.url).path).startswith(REPORT_PREFIX) else None)
        forwarded = False
        noted = False

        def record_admission(result):
            if admission is None or len(self.frame_admissions) >= MAX_REFUSAL_GROUPS:
                return
            fields = {"menu": context[1].alias if context[1] else None, "stage": context[0],
                      "path": _refused_path(request.url, self.origin),
                      "result": result, **admission}
            if fields not in self.frame_admissions:
                self.record("native_menu_report_admission", **fields)
                self.frame_admissions.append(fields)

        async def refuse(category, result="refused"):
            nonlocal noted
            if not noted:
                self.note_refused(request.url, request.method, context[0], category)
                noted = True
                try:
                    record_admission(result)
                except ValueError:
                    pass  # The gate is already closed. Still abort the route.
            await self._deny(route)

        try:
            if self.closed:
                return await refuse("closed")
            if context[0] == "login_check":
                return await refuse("login_check")
            async with self.serial, asyncio.timeout(self.timeout):
                if context != (self.stage, self.menu):
                    return await refuse("stale_stage")
                if not self._can_send():
                    return await refuse("closed")
                if admission is not None:
                    admission["step"] = "pacing"
                await self.space()
                if not self._can_send():
                    return await refuse("closed")
                parsed = urlsplit(request.url)
                local = same_origin(request.url, self.origin)
                category = await self._category(request, parsed.path, admission) if local else None
                if category is None:
                    # Refuse unrelated requests instead of relabelling them as
                    # work for the current menu. The receipt counts each route.
                    self.issue("native_menu_route_unattributed", menu=self.menu.alias if self.menu else None,
                               stage=context[0])
                    return await refuse("unattributed" if local else "off_origin")
                if self.stage in ("prepare", "query"):
                    await self.native.signals(request.frame)
                if self.default_conditions and category in ("target", "companion"):
                    if category == "target" and context[1].alias in self.targets:
                        return await refuse("target_already_sent")
                    if self.current_unavailable() or not await self.native.verifies_query(request, self.node):
                        return await refuse("query_initiator_unproved")
                if context != (self.stage, self.menu):
                    return await refuse("stale_stage")
                if not self._can_send():
                    return await refuse(category)
                structure = (request_structure(request) if category in BUSINESS else
                             {"method": request.method, "path": parsed.path})
                if category == "report_document":
                    if admission is not None:
                        admission["step"] = "budget"
                        if not self.budget_available(category, context):
                            return await refuse(category)
                        if "mapping_sequence" in admission:
                            structure["mapping_sequence"] = admission["mapping_sequence"]
                        record_admission("verified")
                elif category == "business" and request.frame == self._report_frame:
                    structure.update(report_document_sequence=self._report_document_sequence,
                                     report_target=_report_target(request, parsed.path))
                elif category == "target":
                    structure["native_query_verified"] = True
                reserved = self.reserve(category, structure, context)
                if reserved is None:
                    return await refuse(category)
                # No await between the durable reservation and the forward.
                self._tracked.add(request)
                self.redirect_chain = chain = RedirectChain(request, reserved, context)
                self._expect_completion(request)
                forwarded = True
                try:
                    await route.continue_()
                    await self._response(request, reserved, chain)
                finally:
                    self.redirect_chain = None
                    self._completion.clear()
                    self.ended()
        except (Exception, asyncio.CancelledError) as error:
            if forwarded:
                self.stop("observation_unknown_request")
                try:
                    self._finish(reserved, outcome="delivery_or_evidence_unknown")
                except ValueError:
                    pass
            else:
                if not self.closed:
                    self.stop("native_menu_admission_failed")
                outcome = "timeout" if isinstance(error, TimeoutError) else (
                    "cancelled" if isinstance(error, asyncio.CancelledError) else "error")
                await refuse("admission_failed", outcome)
        finally:
            self._handlers.discard(task)

    def _response_event(self, response):
        if response.status in HTTP_PROTECTION:
            self.stop(f"observation_http_{response.status}")
        request = response.request
        if urlsplit(request.url).scheme in ("http", "https") and request not in self._tracked:
            if self.redirect_chain and self.redirect_chain.receive(response):
                self._expect_completion(request)
            else:
                self.stop("native_menu_untracked_response")

    def _expect_completion(self, request):
        self._completion[request] = asyncio.get_running_loop().create_future()

    def _request_finished(self, request):
        if (completion := self._completion.get(request)) is not None and not completion.done():
            completion.set_result(True)

    def _request_failed(self, request):
        if (completion := self._completion.get(request)) is not None and not completion.done():
            completion.set_result(False)

    @asynccontextmanager
    async def install(self, guard):
        context = self.page.context
        pages = context.pages
        extra_pages = Counter(_extra_page_kind(page.url, self.origin) for page in pages if page != self.page)
        workers = sum(len(page.workers) for page in pages)
        service_workers = len(context.service_workers)
        attached = self.page in pages
        self.browser_preflight = {"attached_page_present": attached, "extra_pages": dict(extra_pages),
                                  "workers": workers, "service_workers": service_workers}
        if not attached or extra_pages or workers or service_workers:
            if (attached and extra_pages and set(extra_pages).issubset(CHROME_NEW_TAB_KINDS.values())
                    and not workers and not service_workers and not self.used["http_routes"]):
                # No guard, navigation or request reservation has started.
                raise MenuIssue("native_menu_close_chrome_new_tab")
            raise ValueError("native_menu_single_idle_browser_required")

        def unexpected_page(_):
            self.stop("observation_new_page_attempted")

        async def refuse_socket(socket):
            self.stop("native_menu_websocket_refused")
            await socket.close()

        listeners = [(context, "response", self._response_event), (context, "requestfinished", self._request_finished),
                     (context, "requestfailed", self._request_failed), (context, "page", unexpected_page),
                     (context, "serviceworker", unexpected_page), (self.page, "worker", unexpected_page)]
        for source, event, callback in listeners:
            source.on(event, callback)
        try:
            await context.route("**/*", self.handle)
            try:
                await context.route_web_socket("**/*", refuse_socket)
                async with guard(self.page, self):
                    try:
                        yield
                    finally:
                        self.closed = True
                        self.stopped.set()
                        await self.wait_idle()
            finally:
                await context.unroute("**/*", self.handle)
        finally:
            for source, event, callback in listeners:
                source.remove_listener(event, callback)


async def _observe(gate, native, menus, day, sentinels, guard):
    items = [{**menu.receipt(), "status": "not_started", "query_clicked": False} for menu in menus]
    login = {"verified": False, "http_routes": 0, "method": "loaded_page_only"}
    try:
        async with gate.install(guard):
            try:
                before = gate.used["http_routes"]
                nodes = await native.loaded()
                await gate.wait_idle(quiet=QUIET)
                login["http_routes"] = gate.used["http_routes"] - before
                if gate.closed:
                    raise MenuIssue(gate.reason)
                if login["http_routes"] != 0:
                    gate.stop("native_menu_login_sent_request")
                    raise MenuIssue(gate.reason)
                # A missing tree is allowed only on the already loaded dashboard.
                # Its subsequent navigation is a separate, fully counted phase.
                expected = menus[0].entry
                if (not nodes and not same_route(gate.page.url, PORTAL, gate.origin)
                        and not (gate.default_conditions and same_route(gate.page.url, expected, gate.origin))):
                    raise MenuIssue("native_menu_reviewed_portal_not_ready")
                if not (await native.signals(gate.page)).get("ready") or not gate._can_send():
                    raise MenuIssue("native_menu_login_not_verified")
                if not nodes or gate.default_conditions and not same_route(gate.page.url, expected, gate.origin):
                    nodes = await _enter_menu_group(gate, native, expected)
                    login.update(method="metered_entry", http_routes=gate.used["http_routes"] - before)
                if gate.closed:
                    raise MenuIssue(gate.reason)
                if not nodes:
                    raise MenuIssue("native_menu_entry_tree_missing")
                # Resolve every requested identity before any leaf is opened.
                def check_group(entry, nodes):
                    for menu in menus:
                        if menu.entry == entry:
                            menu.resolve(nodes)

                check_group(expected, nodes)
                login["verified"] = True
                gate.record("native_menu_login_checked", **login)
                for index, (menu, item) in enumerate(zip(menus, items, strict=True)):
                    if not gate.can_start():
                        break
                    if gate.default_conditions and menu.entry != expected:
                        expected = menu.entry
                        nodes = await _enter_menu_group(gate, native, expected)
                        if not gate.can_start():
                            break
                        if not nodes:
                            raise MenuIssue("native_menu_entry_tree_missing")
                        check_group(expected, nodes)
                    try:
                        node = menu.resolve(await native.loaded())
                        gate.select(menu, node)
                        gate.record("native_menu_open_intent", **menu.receipt())
                        item["status"] = "opened"
                        await native.open(node)
                        await gate.wait_idle(quiet=QUIET)
                        known_unavailable = gate.default_conditions and gate.current_unavailable()
                        if gate.closed or (not known_unavailable and not gate.can_start()):
                            item["status"] = "stopped"
                            break
                        frame, unavailable = (None, True) if known_unavailable else await native.ready(node)
                        unavailable = unavailable or any(
                            r.get("service_unavailable") and r["category"] in ("shared_entry", "document", "report_document")
                            for r in gate.results if r["menu"] == menu.alias)
                        if gate.closed:
                            item["status"] = "stopped"
                        elif unavailable:
                            item["status"] = "service_unavailable"
                            gate.issue("service_unavailable", menu=menu.alias)
                        elif frame is None:
                            raise MenuIssue("native_menu_active_view_unproved" if menu.kind in ("directory", "portal")
                                            else "native_menu_report_not_ready")
                        else:
                            gate.frame, gate.stage = frame, "prepare"
                            prepared = await native.prepare(frame, node, day, item)
                            await gate.wait_idle(quiet=QUIET)
                            if not gate.can_start():
                                item["status"] = "stopped"
                                break
                            gate.record("native_menu_query_intent", menu=menu.alias, date=day, controls=item["controls"])
                            gate.stage = "query"
                            if not await native.click(frame, node, prepared):
                                raise MenuIssue("native_menu_controls_changed_before_click")
                            item["query_clicked"] = True
                            await gate.wait_idle(quiet=QUIET)
                            if not gate.closed:
                                await native.signals(frame)
                            if gate.default_conditions:
                                _settle_default_query(gate, item)
                            else:
                                candidates = [r for r in gate.results if not r.get("redirect") and
                                              (r["menu"], r["stage"], r["category"]) == (menu.alias, "query", "business")]
                                if gate._report_frame == frame and len(candidates) > 1:
                                    candidates = [r for r in candidates if r.get("report_target")]
                                item["target_sequence"] = candidates[0]["sequence"] if len(candidates) == 1 else None
                                item["status"] = ("stopped" if gate.closed else "observed" if item["target_sequence"]
                                                  else "query_unverified")
                            if item["status"] == "query_unverified":
                                gate.issue("native_menu_query_target_unproved", menu=menu.alias)
                    except MenuIssue as error:
                        item.update(status="stopped" if gate.closed else str(error))
                        gate.issue(str(error), menu=menu.alias)
                        if gate.menu is None:
                            raise  # Losing the next identity must not shift it onto a substituted menu.
                    finally:
                        # Requests between leaf operations must not inherit the next identity.
                        gate.stage = "between_menus"
                        await gate.wait_idle(quiet=QUIET)
                        gate.menu = gate.node = gate.frame = None
                    if not gate.default_conditions and index + 1 == sentinels and all(
                            s["status"] == "service_unavailable" for s in items[:sentinels]):
                        gate.stop("native_menu_sentinels_unavailable", block=False)
                        break
                    if not gate.can_start():
                        break
            finally:
                gate.closed = True
                gate.stopped.set()
                await native.disarm()
    except MenuIssue as error:
        gate.stop(str(error), block=False)
    except Exception:
        if not gate.blocked:
            gate.stop("native_menu_browser_or_evidence_failed")
    for item in items:
        item["business_requests"] = gate.per_menu[item["alias"]]
        item["responses"] = [result for result in gate.results if result["menu"] == item["alias"]]
        item["report_admissions"] = [row for row in gate.frame_admissions if row["menu"] == item["alias"]]
        if gate.default_conditions:
            reservation = gate.targets.get(item["alias"])
            item["target_sequence"] = reservation["sequence"] if reservation else None
            item["query_requests"] = int(reservation is not None)
            item["target_response"] = next((row for row in item["responses"] if row["category"] == "target"), None)
        if item["status"] == "opened":
            item["status"] = "stopped"
    return items, login


async def _enter_menu_group(gate, native, expected):
    gate.stage, gate.entry = "entry", expected
    await native.open_entry()
    await gate.wait_idle(quiet=QUIET)
    return [] if gate.closed else await native.loaded()


def _settle_default_query(gate, item):
    alias = item["alias"]
    target = next((r for r in gate.results if r["menu"] == alias and r["category"] == "target"), None)
    if gate.blocked:
        item["status"] = "stopped"
    elif gate.current_unavailable():
        item["status"] = "service_unavailable"
        gate.issue("service_unavailable", menu=alias)
    elif target and target.get("redirect"):
        item["status"] = "native_menu_target_redirect_refused"
    elif target and target.get("sha256") and 200 <= target.get("http_status", 0) < 300:
        item["status"] = "observed"
    else:
        item["status"] = "stopped" if gate.closed else "query_unverified"


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


async def run_menu_observation(province, names, day, sentinels, limits, approval, *, menu_tree=None,
                               attach, stopped, record, native_factory=None, guard=meter_redirects):
    if not registration(province.id).production_menu_observation:
        raise ValueError("native_menu_observation_not_registered")
    if not isinstance(approval, str) or not approval.strip():
        raise ValueError("approval_required")
    default_conditions = day is None
    if default_conditions and sentinels is not None:
        raise ValueError("native_menu_sentinels_fixed_date_only")
    if not default_conditions and (periods.parse("day", day) > periods.today() or type(sentinels) is not int
                                   or not 1 <= sentinels <= len(names)):
        raise ValueError("native_menu_date_or_sentinels_invalid")
    native_factory = native_factory or (DefaultNativeMenus if default_conditions else NativeReport)
    instance = province.instance().resolve()
    ledger_path = instance / "ledger.sqlite3"
    if not ledger_path.is_file() or ledger_path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(ledger_path)
    with province_owner(province.id, create=False), _stopped_worker(instance), _unchanged_ledger(ledger_path) as ledger:
        handoff = ensure_receipt(ledger, province)
        state = StateStore(instance / "state")
        ensure_unblocked(instance)
        if state.control().get("stop_all") is not True:
            raise ValueError("native_menu_requires_stop_all")
        if ledger.unsettled() or ledger.db.execute("SELECT 1 FROM production_requests WHERE outcome='pending' LIMIT 1").fetchone():
            raise ValueError("production_unsettled_requires_review")
        specs = province.datasets()
        menus, evidence = plan_menus(province, names, specs, menu_tree or instance / "evidence/menu_tree.json",
                                     default_conditions=default_conditions)
        parent = instance / "evidence" / "native-menu-runs"
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if parent.resolve() != parent:
            raise ValueError("native_menu_evidence_path_invalid")
        for previous in parent.iterdir():
            if previous.is_dir() and not (previous / "receipt.json").is_file():
                raise ValueError("native_menu_previous_run_unfinished")
        run = uuid4().hex
        path = parent / run
        intent = {"run": run, "province": province.id, "approval": approval, "date": day, "sentinels": sentinels,
                  "limits": asdict(limits), "menus": [menu.receipt() for menu in menus],
                  "handoff_receipt_sha256": handoff["receipt_sha256"], **evidence}
        if default_conditions:
            intent["default_conditions"] = True
        record()
        path.mkdir(mode=0o700)
        log = EvidenceLog(path / "requests.jsonl")
        log.append({"event": "native_menu_batch_intent", **intent})
        for directory in (path, parent, parent.parent, instance):
            _sync_directory(directory)
        delay = pacing_wait(ledger, province.policy)
        if delay > 0 and not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), delay)
            except TimeoutError:
                pass
        attached_error = None
        try:
            driver, page = await _attach_or_stop(attach, province, stopped) if not stopped.is_set() else (None, None)
        except (AttachError, RuntimeError, OSError, ValueError):
            driver, page, attached_error = None, None, "native_menu_browser_attach_failed"
        paths = {spec.request.get("path") for spec in specs.values()} - {None}
        gate = MenuGate(page, province, path, menus, limits, state, stopped, paths=paths, log=log)
        login = {"verified": False, "http_routes": 0, "method": "loaded_page_only"}
        items = [{**m.receipt(), "status": "not_started", "query_clicked": False, "business_requests": 0,
                  "responses": []} for m in menus]
        if default_conditions:
            for item in items:
                item.update(query_requests=0, target_sequence=None, target_response=None)
        if driver is None:
            gate.stop(attached_error or "native_menu_interrupted", block=False)
        else:
            try:
                try:
                    gate.native = native = native_factory(page, province, gate)
                except ImportError:
                    gate.stop("native_menu_browser_adapter_unavailable", block=False)
                else:
                    items, login = await _observe(gate, native, menus, day, sentinels, guard)
            finally:
                await driver.stop()
        result = {**intent, "ok": not gate.blocked and (gate.reason is None or gate.reason in
                  (BUDGET_STOPS | {"native_menu_sentinels_unavailable"})), "reason": gate.reason,
                  "login": login, "menus": items, "errors": sorted(gate.errors), "used": gate.counts(),
                  "browser_preflight": gate.browser_preflight, **gate.refusal_receipt(),
                  "receipt": str(path.relative_to(instance) / "receipt.json")}
        save_bytes(path / "receipt.json", canonical(result) + b"\n")
        _sync_directory(path)
        return result
