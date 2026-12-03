"""Navigate to a reviewed Heilongjiang menu and its existing same-origin view."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import re
from urllib.parse import urlsplit
from uuid import uuid4

from ..faults import Fault, driver_gone
from ..recon import _alarm
from .inspection import ARM_JS, DISARM_JS, DISCLOSURE_TREE_JS, OPEN_DISCLOSURE_JS, OPEN_JS, TREE_JS

PORTAL = "/#/dashboard"
COMPREHENSIVE = "/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"


def same_route(url, expected, origin):
    actual, wanted = urlsplit(url), urlsplit(expected)
    return (f"{actual.scheme}://{actual.netloc}" == origin and actual.path == wanted.path
            and actual.fragment.split("?", 1)[0] == wanted.fragment)


def navigation_plan(spec):
    path = spec.source.get("menu_path")
    if path is None:
        return None
    steps = [step.get("args") for step in spec.request.get("prepare", [])
             if step.get("script") == "heilongjiang_bind_query"]
    if (not isinstance(path, list) or len(path) < 2 or any(not isinstance(label, str) or not label.strip() for label in path)
            or len(steps) != 1 or not isinstance(steps[0], dict) or steps[0].get("dataset") != spec.id):
        raise ValueError("heilongjiang_navigation_contract_invalid")
    binding = steps[0]
    frame = urlsplit(spec.request["frame"])
    if (frame.scheme or frame.netloc or frame.query or not frame.path.startswith("/")
            or not frame.fragment.startswith("/") or (frame.path, frame.fragment) !=
            (binding.get("documentPath"), binding.get("route"))):
        raise ValueError("heilongjiang_navigation_frame_invalid")
    digest = spec.source.get("menu_identity_sha256", "")
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or binding.get("menuIdentitySha256") != digest:
        raise ValueError("heilongjiang_navigation_menu_identity_missing")
    disclosure = path[0] == "综合披露"
    native = binding.get("directoryOwnership")
    if native is not None:
        declared = (spec.source.get("decoder_contract") or {}).get("directory_ownership", {})
        if (not disclosure or spec.period["kind"] != "snapshot" or not isinstance(native, dict)
                or set(native) != {"adapter", "modelFields", "targetPath"}
                or not isinstance(native["adapter"], str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", native["adapter"])
                or not isinstance(native["modelFields"], list) or not native["modelFields"]
                or any(not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key)
                       for key in native["modelFields"])
                or len(set(native["modelFields"])) != len(native["modelFields"])
                or native["targetPath"] != spec.request["path"] or not declared.get("query_model_sha256")
                or not declared.get("response")):
            raise ValueError("heilongjiang_directory_ownership_binding_invalid")
    return {"dataset": spec.id, "entry": COMPREHENSIVE if disclosure else PORTAL,
            "path": ["disclosure", *path[1:]] if disclosure else path, "menu_sha256": digest,
            "binding": binding, "disclosure": disclosure, "paginated": "pagination" in spec.request,
            **({"query_hook": True} if native else {})}


VUE_VIEWS_JS = r"""
  const vueViews = () => {
    const views = new Set();
    const visit = vm => {
      if (!vm || views.has(vm)) return;
      views.add(vm);
      for (const child of vm.$children || []) visit(child);
    };
    // Several Vue components can share one DOM root. An element's
    // __vue__ reference alone can miss the view that owns the menu.
    for (const element of document.querySelectorAll('*')) visit(element.__vue__?.$root || element.__vue__);
    return [...views];
  };
"""

ACTIVE_JS = r"""({title, disclosure, component, menuId}) => {
  const visible = e => e?.isConnected && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const label = v => String(v ?? '').trim().replace(/\s+/g, ' ');
  if (!disclosure) {
    const tabs = [...document.querySelectorAll('[role="tab"][aria-selected="true"]')].filter(visible);
    return tabs.length === 1 && label(tabs[0].innerText) === label(title);
  }
""" + VUE_VIEWS_JS + r"""
  const views = vueViews();
  const active = views.filter(vm => vm.$options?.name === component && visible(vm.$el));
  if (active.length !== 1) return false;
  const [view] = active;
  if (view.viewId != null && view.viewId !== '') return String(view.viewId) === menuId;
  const trees = views.filter(vm => typeof vm.getCurrentNode === 'function' && visible(vm.$el));
  return trees.some(tree => String(tree.getCurrentNode()?.guid ?? '') === menuId);
}"""

REPORT_READY_JS = r"""({queryText, component, periodKind, dateLabels, preparePageSize, queryAudit, diagnose}) => {
  const visible = e => e.isConnected && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const label = value => String(value ?? '').trim().replace(/\s+/g, ' ');
  const reject = reason => diagnose ? reason : false;
  if (document.readyState !== 'complete') return reject('document_loading');
  if ([...document.querySelectorAll('.el-loading-mask')].some(visible)) return reject('loading_mask');
  const buttons = [...document.querySelectorAll('button,a,[role=button]')].filter(e =>
    visible(e) && !e.disabled && !e.closest('.el-table,table,.el-pagination') &&
    label(e.innerText || e.textContent) === label(queryText));
  if (buttons.length !== 1) return reject(buttons.length ? 'query_button_ambiguous' : 'query_button_missing');
  const [button] = buttons;

  // Check the controls that preparation needs without binding or running a query.
""" + VUE_VIEWS_JS + r"""
  const views = component || preparePageSize != null ? vueViews() : [];
  const mounted = vm => vm.$el?.isConnected && visible(vm.$el);
  let form = document;
  let owner;
  if (component) {
    const owners = views.filter(vm => vm.$options?.name === component && mounted(vm) && vm.$el.contains(button));
    if (owners.length !== 1) return reject('query_component_not_unique');
    [owner] = owners;
    form = owner.$el;
  } else {
    let element = button;
    while (element && !element.__vue__) element = element.parentElement;
    if (!element) return reject('query_owner_missing');
    owner = element.__vue__;
  }

  if (periodKind === 'day' || periodKind === 'month') {
    const labels = dateLabels.map(label);
    const dateLabel = input => label(input.closest('.el-form-item')?.querySelector('.el-form-item__label')?.textContent ||
      input.getAttribute('aria-label') || input.getAttribute('placeholder') || input.name);
    const dates = [...form.querySelectorAll('input:not([type=password]):not([type=hidden])')].filter(input =>
      visible(input) && !input.closest('.el-select,.el-pagination,.el-table,table') && labels.includes(dateLabel(input)));
    if (!dates.length || dates.length !== labels.length || dates.some((input, index) =>
      dateLabel(input) !== labels[index])) return reject('date_controls_changed');
    if (dates.some(input => input.disabled || input.readOnly)) return reject('date_controls_uneditable');
  }
  let pager = null;
  if (preparePageSize != null) {
    const pagers = views.filter(vm => vm.$options?.name === 'ElPagination' && mounted(vm) &&
      vm.$el.matches('.el-pagination') && (!component || form.contains(vm.$el)));
    if (pagers.length !== 1) return reject('pager_not_unique');
    if (queryAudit) {
      const [vm] = pagers;
      const page = Number(vm.internalCurrentPage ?? vm.currentPage);
      const size = Number(vm.internalPageSize ?? vm.pageSize);
      if (Number.isSafeInteger(page) && page > 0 && Number.isSafeInteger(size) && size > 0) pager = {page, size};
    }
  }
  if (diagnose) return 'ready';
  if (!queryAudit) return true;
  const key = Symbol.for('pmos.heilongjiang.readyMounts');
  if (!document[key]) Object.defineProperty(document, key, {value: new WeakMap()});
  let record = document[key].get(owner);
  if (!record || record.root !== owner.$el || record.button !== button || record.viewId !== owner.viewId) {
    record = {root: owner.$el, button, viewId: owner.viewId, id: crypto.randomUUID().replaceAll('-', '')};
    document[key].set(owner, record);
  }
  return {mount: record.id, pager};
}"""

REPORT_SELECTION_DIAGNOSTIC_JS = r"""(async ({component, menuIdentitySha256}) => {
  const visible = element => element?.isConnected && element.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden';
  const views = () => {
    const result = new Set();
    const visit = vm => {
      if (!vm || result.has(vm)) return;
      result.add(vm);
      for (const child of vm.$children || []) visit(child);
    };
    for (const element of document.querySelectorAll('*')) visit(element.__vue__?.$root || element.__vue__);
    return [...result];
  };
  const digest = async value => [...new Uint8Array(await crypto.subtle.digest(
    'SHA-256', new TextEncoder().encode(value)))].map(byte => byte.toString(16).padStart(2, '0')).join('');
  const result = {};
  if (component) {
    const active = views().filter(vm => vm.$options?.name === component && visible(vm.$el));
    if (active.length <= 10000) result.visible_target_component_count = active.length;
    if (active.length === 1 && typeof active[0].viewId === 'string' && active[0].viewId) {
      result.component_view_id_matches_menu = await digest(active[0].viewId) === menuIdentitySha256;
    }
  }
  const trees = views().filter(vm => typeof vm.getCurrentNode === 'function' && visible(vm.$el));
  if (trees.length === 1) {
    const selected = trees[0].getCurrentNode?.()?.guid;
    if (typeof selected === 'string' && selected) {
      result.tree_selection_matches_menu = await digest(selected) === menuIdentitySha256;
    }
  }
  result.loading_mask_visible = [...document.querySelectorAll('.el-loading-mask')].some(visible);
  return result;
})"""


class HeilongjiangNavigation:
    def __init__(self, page, province, gate):
        self.page, self.province, self.gate = page, province, gate
        self.origin = province.origin
        self.timeout = province.policy.request_timeout_seconds
        self.portal_reentered = False
        self._dated_option_epoch = uuid4().hex
        self._last_report_frame = None
        self._last_report_mount = None
        self._channel_diagnostic_binding = None
        self._channel_diagnostic = None

    def _record_channel_diagnostic(self, source, token, matched_before, list_sent_after):
        context = self._channel_diagnostic
        if context is None or type(matched_before) is not bool or type(list_sent_after) is not bool:
            return
        frame, route, dataset, expected_token, attempt = context
        if (source.get("page") != self.page or source.get("frame") != frame or token != expected_token
                or self.gate.attempt != attempt or not same_route(frame.url, route, self.origin)):
            return
        self._channel_diagnostic = None
        self.gate.record("heilongjiang_channel_date_diagnostic", dataset=dataset,
                         date_matched_before=matched_before, list_sent_after_date_commit=list_sent_after)

    async def _channel_diagnostic_args(self, frame, request, dataset):
        if getattr(self.gate, "attempt", None) is None:
            return {}
        if self._channel_diagnostic_binding is None:
            name = "__pmosChannelDateDiagnostic_" + uuid4().hex
            await self.page.expose_binding(name, self._record_channel_diagnostic)
            self._channel_diagnostic_binding = name
        token = uuid4().hex
        self._channel_diagnostic = (frame, request["frame"], dataset, token, self.gate.attempt)
        return {"channelDateDiagnostic": {"binding": self._channel_diagnostic_binding, "token": token}}

    async def _check(self):
        if self.gate.user_stop.is_set() or self.gate.engine.state.control().get("stop_all"):
            raise Fault("stop_all_requested", "local", unsent=True)
        if not (self.gate.closed or self.gate.refusal):
            await _alarm(self.page, self.province, self.gate)
        if self.gate.closed or self.gate.refusal:
            raise Fault(self.gate.refusal or self.gate.reason, "local", unsent=True)

    async def _wait(self, probe, reason):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while loop.time() < deadline:
            await self._check()
            if value := await probe():
                return value
            await asyncio.sleep(0.25)
        raise Fault(reason, "local", unsent=True)

    async def _menu(self, plan):
        script = DISCLOSURE_TREE_JS if plan["disclosure"] else TREE_JS
        tree = await self.page.evaluate(script)
        if tree.get("truncated"):
            raise Fault("heilongjiang_menu_tree_truncated", "local", unsent=True)
        matches = [item for item in tree["menus"]
                   if [label.strip() for label in item["path"]] == plan["path"] and item.get("id")
                   and sha256(item["id"].encode()).hexdigest() == plan["menu_sha256"]]
        if len(matches) > 1:
            raise Fault("heilongjiang_menu_ambiguous", "local", unsent=True)
        return (matches[0], tree["menus"]) if matches else None

    @staticmethod
    def _portal_dom(menus, title, *, directory=False):
        # Portal permissions and the actual clickable rows are distinct. The
        # caller must verify the full permission path and ID before using a row.
        matches = [item for item in menus if item.get("source") == "loaded_navigation_dom"
                   and not item.get("id") and not item.get("route") and item["path"] == [title]]
        if len(matches) != 1:
            return None
        return {**matches[0], "is_directory": directory}

    def _portal_directories(self, plan, menus):
        for index, title in enumerate(plan["path"][:-1], 1):
            if any(item["path"] == plan["path"][:index] and item.get("id") for item in menus):
                if directory := self._portal_dom(menus, title, directory=True):
                    yield directory

    async def _portal_menu(self, plan):
        current = await self._menu(plan)
        if current is None:
            return None
        menu, menus = current
        if await self._selected(menu, plan):
            return current
        leaf = self._portal_dom(menus, plan["path"][-1])
        for target in (leaf, *self._portal_directories(plan, menus), menu):
            if target is None:
                continue
            # Suppress the router branch of OPEN_JS. The native branch only
            # resolves and checks a DOM selector. Any click follows in leaf.
            checked = await self.page.evaluate(OPEN_JS, {**target, "route_requires_click": True})
            if checked.get("native_selector") or checked.get("method") == "loaded_dom_directory_expanded":
                return current
        return None

    async def _open(self, menu, script):
        opened = await self.page.evaluate(script, menu)
        if selector := opened.get("native_selector"):
            await self.page.locator(selector).click(timeout=self.timeout * 1000)
        return opened

    async def _open_menu(self, plan, menu, menus):
        if plan["disclosure"]:
            opened = await self._open(menu, OPEN_DISCLOSURE_JS)
        else:
            target = self._portal_dom(menus, plan["path"][-1])
            if not target and not menu.get("route") and menu.get("source") == "loaded_component_or_router":
                for directory in self._portal_directories(plan, menus):
                    result = await self._open(directory, OPEN_JS)
                    if not result.get("opened"):
                        continue
                    await self._check()
                    current = await self._menu(plan)
                    if not current:
                        break
                    menu, menus = current
                    if target := self._portal_dom(menus, plan["path"][-1]):
                        break
            opened = await self._open(target or menu, OPEN_JS)
        if not opened.get("opened"):
            self.gate.record("heilongjiang_menu_open_error", reason=opened.get("reason", "unavailable"),
                             dom_matches=opened.get("matches"))
            raise Fault("heilongjiang_menu_open_failed", "local", unsent=True)

    async def _frame(self, request, plan):
        matches = []
        for frame in self.page.frames:
            if frame.is_detached() or not same_route(frame.url, request["frame"], self.origin):
                continue
            if plan["disclosure"]:
                if frame == self.page.main_frame:
                    matches.append(frame)
            elif frame != self.page.main_frame:
                try:
                    element = await frame.frame_element()
                    if await element.is_visible() and not (await element.get_attribute("id") or "").startswith("pmos-"):
                        matches.append(frame)
                except Exception as error:
                    if not frame.is_detached() or driver_gone(error):
                        raise
        if len(matches) > 1:
            raise Fault("heilongjiang_report_frame_ambiguous", "local", unsent=True)
        return matches[0] if matches else None

    async def _selected(self, menu, plan):
        return await self.page.evaluate(ACTIVE_JS, {"title": plan["path"][-1], "disclosure": plan["disclosure"],
                                                    "component": plan["binding"].get("component"), "menuId": menu["id"]})

    async def _ready(self, request, plan, menu, *, audit=False):
        reason = "heilongjiang_report_selection_not_ready"
        binding = {**plan["binding"], "queryAudit": audit, "diagnose": False}
        previous = None
        last_content_frame = None
        routes_inflight = False

        async def probe():
            nonlocal reason, previous, last_content_frame, routes_inflight
            if not await self._selected(menu, plan):
                reason = "heilongjiang_report_selection_not_ready"
                previous = None
                return None
            frame = await self._frame(request, plan)
            if frame is None:
                reason = "heilongjiang_report_frame_not_ready"
                previous = None
                return None
            reason = "heilongjiang_report_content_not_ready"
            last_content_frame, routes_inflight = frame, bool(self.gate.inflight)
            if routes_inflight or not (ready := await frame.evaluate(REPORT_READY_JS, binding)):
                previous = None
                return None
            mount = ready["mount"] if audit else None
            if audit and (frame, mount) != previous:
                # Vue can replace the visible form while it applies the last
                # navigation response. Require the same mount on the next probe.
                previous = (frame, mount)
                return None
            if frame is not self._last_report_frame or mount != self._last_report_mount:
                self._last_report_frame, self._last_report_mount = frame, mount
                self._dated_option_epoch = uuid4().hex
            if audit:
                self.gate.query_report_ready(frame, request, self._dated_option_epoch, mount, ready["pager"])
            return frame

        try:
            return await self._wait(probe, "heilongjiang_report_not_ready")
        except Fault as error:
            if error.code != "heilongjiang_report_not_ready":
                raise
            detail = await self._selection_diagnostics(request, plan)
            if reason == "heilongjiang_report_content_not_ready" and not plan["disclosure"]:
                detail["report_routes_inflight"] = routes_inflight
                frame = last_content_frame
                if not frame.is_detached() and same_route(frame.url, request["frame"], self.origin):
                    try:
                        readiness = await frame.evaluate(REPORT_READY_JS, {**binding, "diagnose": True})
                    except Exception as diagnostic_error:
                        if driver_gone(diagnostic_error):
                            raise
                    else:
                        if readiness in ("document_loading", "loading_mask", "query_button_ambiguous",
                                         "query_button_missing", "query_component_not_unique", "query_owner_missing",
                                         "date_controls_changed", "date_controls_uneditable", "pager_not_unique", "ready"):
                            detail["report_readiness"] = readiness
            raise Fault(reason, "local", unsent=True,
                        detail={"pinned_preparation": detail} if detail else None) from None

    async def _selection_diagnostics(self, request, plan):
        facts = {}
        matches = []
        for frame in self.page.frames:
            if frame.is_detached() or not same_route(frame.url, request["frame"], self.origin):
                continue
            if plan["disclosure"] and frame != self.page.main_frame:
                continue
            if not plan["disclosure"] and frame == self.page.main_frame:
                continue
            matches.append(frame)
        facts["report_frame_unique"] = len(matches) == 1
        target = matches[0] if len(matches) == 1 else self.page.main_frame
        try:
            probe = await target.evaluate(REPORT_SELECTION_DIAGNOSTIC_JS, {
                "component": plan["binding"].get("component"),
                "menuIdentitySha256": plan["menu_sha256"],
            })
        except Exception:
            probe = None
        if isinstance(probe, dict):
            for key in ("component_view_id_matches_menu", "tree_selection_matches_menu", "loading_mask_visible"):
                if type(probe.get(key)) is bool:
                    facts[key] = probe[key]
            count = probe.get("visible_target_component_count")
            if type(count) is int and 0 <= count <= 10000:
                facts["visible_target_component_count"] = count
        return facts

    async def ensure_frame(self, request):
        self._channel_diagnostic = None
        plan = request.get("_heilongjiang_navigation")
        if plan is None:
            raise Fault("heilongjiang_navigation_plan_missing", "local", unsent=True)
        await self._check()
        on_entry = same_route(self.page.url, plan["entry"], self.origin)
        menu_state = None
        if on_entry and not plan["disclosure"]:
            menu_state = await self._portal_menu(plan)
            if menu_state is None:
                if self.portal_reentered:
                    raise Fault("heilongjiang_menu_open_failed", "local", unsent=True)
                self.portal_reentered = True
                self._dated_option_epoch = uuid4().hex
                async with self.gate.navigation("entry", request):
                    await self._check()
                    self.gate.record("heilongjiang_portal_reentry", reason="portal_menu_not_ready")
                    # A same-document hash navigation would not rebuild the menus.
                    await self.page.reload(wait_until="domcontentloaded", timeout=self.timeout * 1000)
                    menu_state = await self._wait(lambda: self._entry(plan), "heilongjiang_menu_open_failed")
        elif not on_entry:
            self._dated_option_epoch = uuid4().hex
            async with self.gate.navigation("entry", request):
                await self.gate.open_entry(self.page, self.origin + plan["entry"])
                reason = "heilongjiang_entry_menu_not_ready" if plan["disclosure"] else "heilongjiang_menu_open_failed"
                menu_state = await self._wait(lambda: self._entry(plan), reason)
        await self.page.evaluate(ARM_JS)
        try:
            menu, menus = menu_state or await self._wait(lambda: self._menu(plan), "heilongjiang_menu_not_loaded")
            audit = plan.get("query_hook", False) and getattr(self.gate, "uses_query_hook", lambda _: False)(request)
            frame = None
            if not await self._selected(menu, plan):
                self._dated_option_epoch = uuid4().hex
                async with self.gate.navigation("leaf", request):
                    await self._open_menu(plan, menu, menus)
                    frame = await self._ready(request, plan, menu)
            # Navigation drains its outstanding requests on exit. Issue
            # the query mount proof against the form that survives it.
            if audit or frame is None:
                frame = await self._ready(request, plan, menu, audit=audit)
            # A portal tab can hide a report iframe without unmounting it. A
            # later return must not reuse the list from before that navigation.
            if request.get("prepare"):
                steps = []
                for step in request["prepare"]:
                    if step.get("script") == "heilongjiang_bind_query":
                        args = step["args"]
                        if args.get("dateOptionListPath") and (
                                "prepareOptionValue" in args or plan["dataset"] in {"HL051", "HL052"}):
                            step = {**step, "args": {**args, "datedOptionEpoch": self._dated_option_epoch}}
                        if plan["dataset"] in {"HL022", "HL030"} and args.get("prepareChannelScope"):
                            diag = await self._channel_diagnostic_args(frame, request, plan["dataset"])
                            step = {**step, "args": {**args, **diag}}
                    steps.append(step)
                request["prepare"] = steps
            # Visible form/pager state covers encrypted wrappers. For plain
            # bodies also bind the wire page number and size to this operation.
            fields = plan["binding"].get("wirePageFields")
            if fields:
                _, page, size = request["args"]
                request["match_request_body"] = {**request.get("match_request_body", {}), fields[0]: page, fields[1]: size}
            return frame
        finally:
            if not self.page.is_closed():
                await self.page.evaluate(DISARM_JS)

    async def _entry(self, plan):
        if same_route(self.page.url, plan["entry"], self.origin):
            return await (self._menu(plan) if plan["disclosure"] else self._portal_menu(plan))
        return None
