"""吉林's native Vue 2 menu and Vue 3 report frames, under the production gate."""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from ..faults import Fault, driver_gone
from ..recon import _alarm
from ..province_registry import NAVIGATION_KEY
from .inspection import ARM_JS, DISARM_JS

PORTAL = "/#/dashboard"
COMPREHENSIVE = "/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"
STABILITY_SECONDS = 0.25

# Resolve the live Element node on every use. A stable name or route alone is
# insufficient: both duplicate labels and micro-app routes occur in 吉林.
MENU_JS = r"""async ({path, action}) => {
  const matches = [];
  const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  for (const element of document.querySelectorAll('.el-tree')) {
    const vm = element.__vue__;
    if (!visible(element) || typeof vm?.getNode !== 'function') continue;
    const props = vm.props || {};
    const labelKey = typeof props.label === 'string' ? props.label : 'label';
    const childrenKey = typeof props.children === 'string' ? props.children : 'children';
    const seen = new WeakSet();
    const walk = (rows, depth) => {
      if (!Array.isArray(rows)) return;
      for (const row of rows.slice(0, 5000)) {
        if (!row || typeof row !== 'object' || seen.has(row)) continue;
        seen.add(row);
        const descriptor = row.currentNode || row;
        const label = row[labelKey] || descriptor.name || descriptor.title || row.name;
        if (label !== path[depth]) continue;
        if (depth + 1 < path.length) {
          walk(row[childrenKey] || row.nextNode || row.children, depth + 1);
          continue;
        }
        const id = row.id ?? row.guid ?? descriptor.id ?? descriptor.guid;
        if (id == null || String(id) === '') continue;
        matches.push({id: String(id), row, vm, element});
      }
    };
    walk(vm.data || vm.$props?.data, 0);
  }
  if (matches.length !== 1) return {count: matches.length};
  const {id, row, vm, element} = matches[0];
  const node = vm.getNode(row);
  if (!node || (node.data && node.data !== row)) return {count: 0};
  const current = vm.getCurrentNode?.();
  const currentDescriptor = current?.currentNode || current;
  const currentId = current?.id ?? current?.guid ?? currentDescriptor?.id ?? currentDescriptor?.guid;
  const selected = current === row ||
    (currentId != null && String(currentId) === id && vm.getNode(current) === node);
  if (action === 'read') return {count: 1, id, selected};
  if (action === 'expand') {
    if (typeof node.expand !== 'function' || !node.lazy || node.loaded) return {count: 1, expanded: false};
    node.expand();
    return {count: 1, expanded: true};
  }
  const parents = [];
  for (let parent = node.parent; parent && parent.level > 0; parent = parent.parent) parents.unshift(parent);
  for (const parent of parents) {
    if (parent.lazy && !parent.loaded) return {count: 1, clicked: false};
    if (!parent.expanded) parent.expand();
  }
  if (typeof vm.$nextTick === 'function') await new Promise(resolve => vm.$nextTick(resolve));
  const nodes = [...element.querySelectorAll('.el-tree-node')].filter(e => e.__vue__?.node === node);
  const target = nodes.length === 1 && nodes[0].querySelector(':scope > .el-tree-node__content');
  if (!visible(target)) return {count: 1, clicked: false};
  const anchor = target.closest('a') || target.querySelector('a[href]');
  if (anchor && ((anchor.target && anchor.target !== '_self')
      || new URL(anchor.href, location.href).origin !== location.origin)) return {count: 1, clicked: false};
  target.click();
  return {count: 1, clicked: true};
}"""

LOAD_CATEGORIES_JS = r"""() => {
  const root = document.querySelector('#app')?.__vue__;
  const headers = [], seen = new Set();
  const walk = vm => {
    if (!vm || seen.has(vm)) return;
    seen.add(vm);
    if (vm.$options?.name === 'chHeader') headers.push(vm);
    (vm.$children || []).forEach(walk);
  };
  walk(root);
  const header = headers[0];
  if (headers.length !== 1 || !Array.isArray(header.catalogues) || header.catalogues.length
      || typeof header.queryParent !== 'function') return false;
  header.queryParent();
  return true;
}"""

# The same Vue date and pagination models that jilin_bind_query uses. Setup
# events may change the native view, but their default requests cannot serve
# as the requested collection page.
VIEW_JS = r"""async ({binding, paginated, desired, action}) => {
  const shown = (root, css) => [...root.querySelectorAll(css)].filter(e =>
    e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
  const app = document.querySelector('#app');
  const root = app?.__vue__;
  if (!app || (!root && !(app.__vue_app__ && app._vnode))) return null;
  const dateLabels = binding.dateLabels || [];
  const dates = shown(app, 'input').filter(e => dateLabels.includes(e.placeholder || e.getAttribute('aria-label')));
  const pattern = {day: /^\d{4}-\d{2}-\d{2}$/, month: /^\d{4}-\d{2}$/, year: /^\d{4}$/}[binding.periodKind];
  if (pattern && !binding.component && (dates.length !== binding.dateInputCount ||
      !dates.every(input => pattern.test(input.value)))) return null;
  const period = pattern && dates.length === 1 ? dates[0].value : null;
  const vue2 = [], seen = new Set();
  const walk = vm => {
    if (!vm || seen.has(vm)) return;
    seen.add(vm);
    vue2.push(vm);
    (vm.$children || []).forEach(walk);
  };
  walk(root);
  if (binding.component) {
    const views = vue2.filter(vm => vm.$options?.name === binding.component && vm.$el?.getClientRects().length);
    const asides = vue2.filter(vm => vm.$options?.name === 'chAside');
    if (views.length !== 1 || asides.length !== 1 || asides[0].viewName !== binding.component
        || asides[0].viewCode !== views[0].infoCode) return null;
    const view = views[0];
    const selected = shown(app, '.el-tree').map(e => e.__vue__?.getCurrentNode?.())
      .map(node => node?.currentNode || node).filter(node => node && (node.label || node.name) === binding.title
        && (view.viewId ? node.guid === view.viewId : node.infoCode === view.infoCode));
    if (selected.length !== 1 || typeof view.queryData !== 'function'
        || (view.queryParam?.data?.menuId && view.queryParam.data.menuId !== view.viewId)) return null;
  }
  const pagers = shown(app, '.el-pagination');
  if (paginated && pagers.length !== 1) return null;
  const vnodeComponents = name => {
    const found = [], visited = new Set();
    const visit = node => {
      if (!node || typeof node !== 'object' || visited.has(node)) return;
      visited.add(node);
      if (node.component?.type?.name === name) found.push(node);
      visit(node.component?.subTree);
      if (Array.isArray(node.children)) node.children.forEach(visit);
    };
    visit(app._vnode);
    return found;
  };
  const pager = root ? vue2.find(vm => vm.$options?.name === 'ElPagination' && vm.$el === pagers[0])
    : vnodeComponents('ElPagination').find(node => node.el === pagers[0]);
  const pageSize = Number(root ? pager?.pageSize || pager?.internalPageSize : pager?.component?.props?.pageSize);
  if (action === 'size') {
    const sizes = root ? pager?.pageSizes : pager?.component?.props?.pageSizes;
    if (binding.component || !Array.isArray(sizes) || !sizes.includes(desired.size)) return false;
    if (pageSize === desired.size) return true;
    if (root && typeof pager.$emit === 'function') pager.$emit('size-change', desired.size);
    else if (!root && typeof pager.props?.onSizeChange === 'function' && typeof pager.component?.emit === 'function')
      pager.component.emit('size-change', desired.size);
    else return false;
    return true;
  }
  if (action === 'date') {
    if (dates.length !== 1 || !pattern?.test(desired.period) || dates[0].disabled || dates[0].readOnly) return false;
    if (root) {
      const pickers = vue2.filter(vm => vm.$options?.name === 'ElDatePicker' && vm.$el?.contains(dates[0]));
      if (pickers.length !== 1 || typeof pickers[0].$emit !== 'function') return false;
      pickers[0].$emit('input', desired.period);
      if (root.$nextTick) await root.$nextTick();
      pickers[0].$emit('change', desired.period);
      return true;
    }
    const pickers = vnodeComponents('ElDatePicker').filter(node => node.el?.contains?.(dates[0]));
    if (pickers.length !== 1 || typeof pickers[0].props?.['onUpdate:modelValue'] !== 'function'
        || typeof pickers[0].component?.emit !== 'function') return false;
    const picker = pickers[0].component;
    const format = {day: 'YYYY-MM-DD', month: 'YYYY-MM', year: 'YYYY'}[binding.periodKind];
    const compact = binding.periodKind === 'month' && picker.props.valueFormat === 'YYYYMM';
    if (!compact && picker.props.valueFormat !== format) return false;
    const model = compact ? desired.period.replace('-', '') : desired.period;
    if (picker.props.modelValue !== model || period !== desired.period) picker.emit('update:modelValue', model);
    return true;
  }
  const rows = shown(app, '.el-table tbody tr, table tbody tr');
  const empty = shown(app, '.el-table__empty-block,.el-empty,[data-observe-empty]').some(
    e => /暂无|无数据|没有|empty|no data/i.test(e.innerText || e.textContent || ''));
  const result = rows.length || empty || shown(app, 'canvas,[_echarts_instance_]').length;
  if (document.readyState !== 'complete' || shown(app, '.el-loading-mask,[aria-busy=true]').length || !result) return null;
  let fingerprint = 2166136261;
  for (const character of rows.map(e => e.innerText).join('\n') + pagers.map(e => e.innerText).join('\n'))
    fingerprint = Math.imul(fingerprint ^ character.charCodeAt(0), 16777619) >>> 0;
  return {generation: performance.timeOrigin, period, pageSize: pageSize || null, fingerprint};
}"""


def navigation_plan(spec):
    path = spec.source.get("menu_path")
    if path is None:
        return None
    steps = [step.get("args") for step in spec.request.get("prepare", []) if step.get("script") == "jilin_bind_query"]
    if (not isinstance(path, list) or not path or any(not isinstance(s, str) or not s.strip() for s in path)
            or path[0] == "综合查询" and len(path) < 3 or len(steps) != 1 or not isinstance(steps[0], dict)
            or steps[0].get("dataset") != spec.id or steps[0].get("pending")):
        raise ValueError("production_jilin_navigation_contract_invalid")
    frame = urlsplit(spec.request["frame"])
    if frame.scheme or frame.netloc or not frame.path.startswith("/") or not frame.fragment.startswith("/"):
        raise ValueError("production_jilin_navigation_frame_invalid")
    home = path[0] == "综合查询"
    return {"dataset": spec.id, "entry": COMPREHENSIVE if home else PORTAL, "path": path[1:] if home else path,
            "section": path[1] if home else None, "binding": steps[0], "paginated": "pagination" in spec.request}


def same_route(url, expected, origin):
    actual, wanted = urlsplit(url), urlsplit(expected)
    return (f"{actual.scheme}://{actual.netloc}" == origin and actual.path == wanted.path
            and actual.fragment.split("?", 1)[0] == wanted.fragment.split("?", 1)[0])


class JilinNavigation:
    def __init__(self, page, province, gate):
        self.page, self.province, self.gate = page, province, gate
        self.origin = province.origin
        self.timeout = province.policy.request_timeout_seconds

    async def _check(self):
        if self.gate.user_stop.is_set() or self.gate.engine.state.control().get("stop_all"):
            raise Fault("stop_all_requested", "local", unsent=True)
        if not (self.gate.closed or self.gate.refusal):
            await _alarm(self.page, self.province, self.gate)
        if self.gate.closed or self.gate.refusal:
            raise Fault(self.gate.refusal or self.gate.reason, "local", unsent=True)

    async def _menu(self, path, action="read"):
        await self._check()
        result = await self.page.evaluate(MENU_JS, {"path": path, "action": action})
        if result["count"] > 1:
            raise Fault("jilin_menu_path_ambiguous", "local", unsent=True)
        return result

    async def _wait(self, probe, reason):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while loop.time() < deadline:
            await self._check()
            if value := await probe():
                return value
            await asyncio.sleep(STABILITY_SECONDS)
        raise Fault(reason, "local", unsent=True)

    async def _frame(self, request):
        frames = []
        for frame in self.page.frames:
            if frame.is_detached() or not same_route(frame.url, request["frame"], self.origin):
                continue
            if frame == self.page.main_frame:
                frames.append(frame)
                continue
            try:
                if await (await frame.frame_element()).is_visible():
                    frames.append(frame)
            except Exception as error:
                if not frame.is_detached() or driver_gone(error):
                    raise
        if len(frames) > 1:
            raise Fault("jilin_report_frame_ambiguous", "local", unsent=True)
        return frames[0] if frames else None

    async def _view(self, frame, request, plan, action="read"):
        args = request.get("args", [])
        desired = {"period": args[0] if args else None, "size": args[2] if len(args) > 2 else None}
        try:
            return await frame.evaluate(VIEW_JS, {"binding": plan["binding"], "paginated": plan["paginated"],
                                                 "desired": desired, "action": action})
        except Exception as error:
            if frame.is_detached() and not driver_gone(error):
                return None
            raise

    async def _selected(self, plan):
        return (await self._menu(plan["path"])).get("selected", False)

    async def _ready_frame(self, request, plan, previous_frame=None, previous_generation=None):
        previous = None

        async def stable():
            nonlocal previous
            if not await self._selected(plan):
                previous = None
                return None
            frame = await self._frame(request)
            view = await self._view(frame, request, plan) if frame else None
            if (not view or (frame == previous_frame and view["generation"] == previous_generation)):
                previous = None
                return None
            observation = frame, view, self.gate.business_seen
            if observation == previous and not self.gate.inflight:
                return frame, view
            previous = observation
            return None

        return await self._wait(stable, "jilin_report_view_not_ready")

    async def _section(self, request, plan):
        category = plan["section"]
        if category is None or (await self._menu(plan["path"]))["count"] == 1:
            return
        async with self.gate.navigation("section", request):
            locator = self.page.get_by_role("menuitem", name=category, exact=True)
            if await locator.count() == 0:
                await self.page.evaluate(LOAD_CATEGORIES_JS)
                await self.gate.wait_idle()
            async def available():
                count = await locator.count()
                if count > 1:
                    raise Fault("jilin_category_ambiguous", "local", unsent=True)
                return count == 1 and await locator.is_visible()
            await self._wait(available, "jilin_category_missing")
            await locator.click(timeout=self.timeout * 1000)
            async def loaded():
                return (await self._menu(plan["path"][:1]))["count"] == 1
            await self._wait(loaded, "jilin_category_tree_not_loaded")

    async def _leaf(self, plan):
        path = plan["path"]

        async def click():
            leaf = await self._menu(path)
            if leaf["count"]:
                return (await self._menu(path, "click")).get("clicked")
            # Expand only a uniquely identified, already loaded prefix.
            for length in range(len(path) - 1, 0, -1):
                if (await self._menu(path[:length], "expand")).get("expanded"):
                    await self.gate.wait_idle()
                    break
            return None

        await self._wait(click, "jilin_menu_leaf_not_loaded")

    async def _setup(self, frame, view, request, plan):
        args = request.get("args", [])
        if not plan["paginated"] or len(args) < 3 or plan["binding"].get("component"):
            return frame
        period, page, size = args[:3]
        if view["pageSize"] is not None and view["pageSize"] != size:
            async with self.gate.navigation("controls", request):
                if not await self._view(frame, request, plan, "size"):
                    raise Fault("jilin_page_size_requires_review", "local", unsent=True)
                async def changed_size():
                    current = await self._view(frame, request, plan)
                    return current is not None and current["pageSize"] == size
                await self._wait(changed_size, "jilin_page_size_not_set")
                await asyncio.sleep(STABILITY_SECONDS)
        if page > 1 and view["period"] and view["period"] != period:
            async with self.gate.navigation("controls", request):
                if not await self._view(frame, request, plan, "date"):
                    raise Fault("jilin_page_period_requires_review", "local", unsent=True)
                async def changed_period():
                    current = await self._view(frame, request, plan)
                    return current is not None and current["period"] == period
                await self._wait(changed_period, "jilin_page_period_not_set")
                await asyncio.sleep(STABILITY_SECONDS)
        return frame

    async def ensure_frame(self, request):
        plan = request.get(NAVIGATION_KEY)
        if plan is None:
            from .ui import ensure_frame
            return await ensure_frame(self.page, request, self.timeout)
        if not same_route(self.page.url, plan["entry"], self.origin):
            async with self.gate.navigation("entry", request):
                await self.gate.open_entry(self.page, self.origin + plan["entry"])
                await asyncio.sleep(STABILITY_SECONDS)
        await self._check()
        await self.page.evaluate(ARM_JS)
        try:
            await self._section(request, plan)
            selected = await self._selected(plan)
            frame = await self._frame(request)
            generation = (await frame.evaluate("performance.timeOrigin")
                          if frame and not selected and not plan["binding"].get("component") else None)
            if selected:
                frame, view = await self._ready_frame(request, plan)
            else:
                async with self.gate.navigation("leaf", request):
                    await self._leaf(plan)
                    # A Vue 3 route may also belong to the previous leaf.
                    # The native Vue 2 view updates within the same document.
                    frame, view = await self._ready_frame(request, plan, frame if generation else None, generation)
            await self._setup(frame, view, request, plan)
            if not await self._selected(plan) or await self._frame(request) != frame:
                raise Fault("jilin_report_selection_changed", "local", unsent=True)
            return frame
        finally:
            if not self.page.is_closed():
                await self.page.evaluate(DISARM_JS)
