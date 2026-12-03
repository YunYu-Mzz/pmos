"""吉林's native Vue 2 menu and Vue 3 report frames, under the production gate."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import hashlib
from secrets import token_hex
from urllib.parse import urlsplit

from ..contracts import canonical
from ..faults import Fault, driver_gone
from ..recon import _alarm
from .inspection import ARM_JS, DISARM_JS
from .observation import save_bytes

PORTAL = "/#/dashboard"
COMPREHENSIVE = "/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"
COMPREHENSIVE_HOME = "/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/InformationDisclosureRouter/overViewInformationDisclosure"
COMPREHENSIVE_DATA = "/px-settlement-infpubquery/ipDisclosureApply/getData"
COMPREHENSIVE_MEMBER_DATA = COMPREHENSIVE_DATA + "JY"
COMPREHENSIVE_LEAF_PATHS = frozenset({COMPREHENSIVE_DATA, COMPREHENSIVE_MEMBER_DATA})
MEMBER_LISTS = frozenset({"JL594", "JL595", "JL596", "JL597"})
MEMBER_CONFIG = "/px-settlement-infpubquery/ipParameterConfiguration/getByCondition"
MEMBER_TABS = "/px-settlement-infpubquery/membersDisclosureNew/getInfoAndState"
MENU_LEAF_NOT_LOADED = "jilin_menu_leaf_not_loaded"
READINESS_DIAGNOSTICS = frozenset({"JL227", "JL307"})
DISPATCH_DIAGNOSTICS = frozenset({"JL304", "JL318"})
LEAF_QUERY_UNPROVEN = "jilin_comprehensive_leaf_query_unproven"
LEAF_QUERY_MISSING = "jilin_comprehensive_leaf_query_missing"
STABILITY_SECONDS = 0.25
PAGE_PERIOD_REVIEW = "jilin_page_period_requires_review"
NATIVE_RESUME_PREPARATION_FAILURES = frozenset({
    "jilin_date_form_changed", "jilin_date_form_range_not_blank", "jilin_date_input_changed",
    "jilin_native_control_event_unbound", "jilin_native_date_model_changed", "jilin_native_date_model_not_stable",
    "jilin_native_date_picker_disabled",
    "jilin_native_date_picker_missing", "jilin_native_date_picker_readonly", "jilin_native_date_view_not_ready",
    "jilin_native_page_control_missing", "jilin_native_page_info_missing", "jilin_native_page_target_unavailable",
    "jilin_native_pager_state_changed", "jilin_page_size_requires_preselection", "jilin_unique_pager_required",
})

# Resolve the live Element node on every use. A stable name or route alone is
# insufficient: both duplicate labels and micro-app routes occur in 吉林.
MENU_JS = r"""async ({path, action, expectedId}) => {
  const matches = [];
  const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  for (const element of document.querySelectorAll('.el-tree')) {
    const vm = element.__vue__;
    if (!visible(element) || typeof vm?.getNode !== 'function') continue;
    const props = vm.props || {};
    const labelKey = typeof props.label === 'string' ? props.label : 'label';
    const childrenKey = typeof props.children === 'string' ? props.children : 'children';
    const liveRoots = vm.store?.root?.childNodes;
    const live = Array.isArray(liveRoots);
    const seen = new WeakSet();
    const walk = (entries, depth) => {
      if (!Array.isArray(entries)) return;
      for (const entry of entries.slice(0, 5000)) {
        const row = live ? entry?.data : entry;
        if (!row || typeof row !== 'object' || seen.has(entry)) continue;
        seen.add(entry);
        const descriptor = row.currentNode || row;
        const label = row[labelKey] || descriptor.name || descriptor.title || row.name;
        if (label !== path[depth]) continue;
        const node = live ? entry : vm.getNode(row);
        if (depth + 1 < path.length) {
          if (live) walk(node.childNodes, depth + 1);
          else {
            const children = node?.childNodes?.map(child => child.data);
            for (const branch of [children, row[childrenKey], row.nextNode, row.children]) walk(branch, depth + 1);
          }
          continue;
        }
        const id = row.id ?? row.guid ?? descriptor.id ?? descriptor.guid;
        if (id == null || String(id) === '') continue;
        matches.push({id: String(id), node, row, vm, element});
      }
    };
    walk(live ? liveRoots : vm.data || vm.$props?.data, 0);
  }
  if (matches.length !== 1) return {count: matches.length, click_reason: 'menu_path_unresolved'};
  const {id, node, row, vm, element} = matches[0];
  if (!node || (node.data && node.data !== row)) return {count: 0, click_reason: 'menu_node_unresolved'};
  const current = vm.getCurrentNode?.();
  const currentDescriptor = current?.currentNode || current;
  const currentId = current?.id ?? current?.guid ?? currentDescriptor?.id ?? currentDescriptor?.guid;
  const selected = current === row ||
    (currentId != null && String(currentId) === id && vm.getNode(current) === node);
  if (action === 'read') return {count: 1, id, selected};
  if (action === 'expand') {
    if (typeof node.expand !== 'function' || node.expanded || node.loading || node.isLeaf)
      return {count: 1, expanded: false};
    node.expand();
    return {count: 1, expanded: true};
  }
  if (expectedId != null && expectedId !== id)
    return {count: 1, clicked: false, click_reason: 'menu_identity_changed'};
  if (action !== 'click-only') {
    const parents = [];
    for (let parent = node.parent; parent && parent.level > 0; parent = parent.parent) parents.unshift(parent);
    for (const parent of parents) {
      if (parent.loading || (parent.lazy && !parent.loaded))
        return {count: 1, clicked: false, click_reason: 'parent_not_loaded'};
      if (!parent.expanded && typeof parent.expand === 'function') {
        parent.expand();
        return {count: 1, clicked: false, click_reason: 'parent_expanded'};
      }
    }
    if (typeof vm.$nextTick === 'function') await new Promise(resolve => vm.$nextTick(resolve));
  }
  const findTarget = () => {
    const nodes = [...element.querySelectorAll('.el-tree-node')].filter(e => e.__vue__?.node === node);
    return nodes.length === 1 && nodes[0].querySelector(':scope > .el-tree-node__content');
  };
  const target = findTarget();
  if (!target) return {count: 1, clicked: false, click_reason: 'target_not_rendered'};
  if (!visible(target)) return {count: 1, clicked: false, click_reason: 'target_not_visible'};
  const anchor = target.closest('a') || target.querySelector('a[href]');
  if (anchor && ((anchor.target && anchor.target !== '_self')
      || new URL(anchor.href, location.href).origin !== location.origin))
    return {count: 1, clicked: false, click_reason: 'unsafe_anchor'};
  if (action === 'prepare-click') {
    target.scrollIntoView?.({block: 'nearest', inline: 'nearest'});
    return {count: 1, id, prepared: true};
  }
  target.click();
  return {count: 1, id, clicked: true};
}"""

SNAPSHOT_PAGE_CLICK_JS = r"""async ({path, menuId, component, page, size}) => {
  const menu = await (""" + MENU_JS + r""")({path, action: 'read'});
  const visible = e => e?.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  if (menu.count !== 1 || !menu.selected || menu.id !== menuId) return {clicked: false};
  const views = [], seen = new Set();
  const walk = v => {
    if (!v || seen.has(v)) return;
    seen.add(v);
    if (v.$options?.name === component && visible(v.$el)) views.push(v);
    (v.$children || []).forEach(walk);
  };
  walk(document.querySelector('#app')?.__vue__);
  if (views.length !== 1) return {clicked: false};
  const view = views[0];
  if (String(view.viewId) !== menuId || view.queryParam?.pageInfo?.pageSize !== size ||
      view.queryParam.pageInfo.pageNum !== page - 1) return {clicked: false};
  const pagers = [...view.$el.querySelectorAll('.el-pagination')].filter(visible);
  if (pagers.length !== 1) return {clicked: false};
  const buttons = [...pagers[0].querySelectorAll('.el-pager li.number')].filter(e => visible(e) &&
    e.textContent.trim() === String(page) && !e.matches('.disabled,.is-disabled,[aria-disabled=true]'));
  if (buttons.length !== 1) return {clicked: false};
  buttons[0].click();
  return {clicked: true};
}"""

SNAPSHOT_RESIZE_JS = r"""async ({path, menuId, component, size, emit}) => {
  const menu = await (""" + MENU_JS + r""")({path, action: 'read'});
  if (menu.count !== 1 || !menu.selected || menu.id !== menuId || ![50, 1000].includes(size)) return false;
  const visible = el => el?.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const views = [], asides = [], seen = new Set();
  const walk = vm => {
    if (!vm || seen.has(vm)) return;
    seen.add(vm);
    if (vm.$options?.name === component && visible(vm.$el)) views.push(vm);
    if (vm.$options?.name === 'chAside') asides.push(vm);
    (vm.$children || []).forEach(walk);
  };
  walk(document.querySelector('#app')?.__vue__);
  if (views.length !== 1 || asides.length !== 1) return false;
  const [view] = views, [aside] = asides;
  if (aside.viewName !== component || aside.viewCode !== view.infoCode || String(view.viewId) !== menuId ||
      view.queryParam?.data?.menuId !== view.viewId || view.queryParam?.pageInfo?.pageNum !== 1) return false;
  const pagers = [...view.$el.querySelectorAll('.el-pagination')].filter(visible);
  if (pagers.length !== 1) return false;
  const pager = pagers[0].__vue__;
  if (pager?.$options?.name !== 'ElPagination' || pager.disabled ||
      !Array.isArray(pager.pageSizes) || !pager.pageSizes.includes(size) || typeof pager.$emit !== 'function') return false;
  if (emit) pager.$emit('size-change', size);
  return true;
}"""

MENU_DIAGNOSTIC_JS = r"""({path, section}) => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const tabs = [...document.querySelectorAll('[role=menuitem], [role=tab]')].filter(el =>
    visible(el) && el.textContent.trim() === section);
  const sectionSelected = tabs.length === 1 ? tabs[0].matches(
    '.is-active, [aria-selected=true], [aria-current=true], [aria-current=page]') : null;
  const children = parent => [...parent.children].filter(el => el.matches('.el-tree-node') && visible(el));
  const label = node => (node.querySelector(':scope > .el-tree-node__content .el-tree-node__label')?.textContent || '')
    .trim().replace(/\s+/g, ' ').slice(0, 120);
  let nodes = [...document.querySelectorAll('.el-tree')].filter(visible).flatMap(children);
  for (const [index, segment] of path.entries()) {
    const matching = nodes.filter(node => label(node) === segment);
    const next = matching.flatMap(node => {
      const branch = node.querySelector(':scope > .el-tree-node__children');
      return branch ? children(branch) : [];
    });
    if (matching.length !== 1 || index === path.length - 1)
      return {level: index + 1, segment, matches: matching.length, section_selected: sectionSelected,
              rendered_children: [...new Set(nodes.map(label).filter(Boolean))].slice(0, 60)};
    nodes = next;
  }
}"""

REPORT_DIAGNOSTIC_JS = r"""() => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const area = document.querySelector('#app') || document.body;
  const select = selector => [...area.querySelectorAll(selector)].filter(visible);
  const controls = select('button, [role=button]').slice(0, 30);
  const text = el => (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 32);
  const controlText = /^(查\s*询|重\s*置|搜\s*索|刷\s*新|导\s*出|下\s*载|返\s*回|确\s*定|取\s*消)$/;
  const emptyText = /^(暂无数据|暂无记录|无数据|未查询到数据|没有数据|No Data)$/i;
  return {buttons: controls.map(el => controlText.test(text(el)) ? text(el) : '[其他]'),
          input_types: select('input').slice(0, 30).map(el => el.type), iframes: select('iframe').length,
          pagers: select('.el-pagination').length,
          empty_text: select('.el-table__empty-text, .el-empty__description').map(text).filter(s => emptyText.test(s))};
}"""

ATTACHMENT_HOME_DIAGNOSTIC_JS = r"""(options = {}) => {
  const visible = element => element?.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden';
  const views = [], seen = new Set();
  const visit = component => {
    if (!component || seen.has(component)) return;
    seen.add(component);
    if (component.$options?.name === 'overViewInformationDisclosure' && visible(component.$el))
      views.push(component.$el);
    for (const child of component.$children || []) visit(child);
  };
  visit(document.querySelector('#app')?.__vue__);
  if (views.length !== 1 && (!options?.inspectRendered || views.length > 1))
    return {view_count: views.length};
  const view = views[0] || document.body;
  if (!view) return {view_count: views.length};
  const text = element => (element.innerText || '').trim().replace(/\s+/g, '');
  const matching = [...view.querySelectorAll('h1,h2,h3,h4,h5,h6,span,div,p,strong,[role=tab]')].filter(element =>
    visible(element) && text(element) === '最新信息');
  const labels = matching.filter(element => element.childElementCount === 0 ||
    (options?.inspectRendered && !matching.some(child => child !== element && element.contains(child))));
  if (labels.length !== 1) return {view_count: views.length, latest_label_count: labels.length};
  const [label] = labels;
  const controls = (element, selector) => [...element.querySelectorAll(selector)].filter(visible);
  const queryButtons = element => controls(element, 'button,[role=button]').filter(control => /^(查询|搜索)$/.test(text(control)));
  const titleInputs = element => controls(element, options?.inspectRendered ? 'input' : 'input[type=text],input[type=search]').filter(input => {
    if (options?.inspectRendered && (!['text', 'search'].includes(input.type) || input.disabled || input.readOnly)) return false;
    if (/标题/.test(input.getAttribute('placeholder') || input.getAttribute('aria-label') || '')) return true;
    if (!options?.inspectRendered) return false;
    const labels = [...(input.labels || [])];
    const ids = (input.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    for (const id of ids) labels.push(document.getElementById(id));
    const formItem = input.closest('.el-form-item,.form-item');
    if (formItem) labels.push(...formItem.querySelectorAll('label,.el-form-item__label'));
    return labels.some(label => label && visible(label) && /^标题[:：]?$/.test(text(label)));
  });
  let panel = label.closest('.el-card,.el-tabs,.el-collapse-item') || view;
  if (options?.inspectRendered && panel === view) {
    for (let parent = label.parentElement; parent && parent !== view; parent = parent.parentElement) {
      if (queryButtons(parent).length === 1 && controls(parent, 'tbody tr').length > 0) {
        panel = parent;
        break;
      }
    }
  }
  const links = {same_origin: 0, other_origin: 0, invalid: 0};
  for (const anchor of controls(panel, 'a[href]')) {
    const href = anchor.getAttribute('href');
    if (!href || href === '#') continue;
    try {
      const target = new URL(href, location.href);
      links[target.origin === location.origin ? 'same_origin' : 'other_origin']++;
    } catch { links.invalid++; }
  }
  const downloadControls = options?.inspectRendered ? {
    download_controls: controls(panel, 'a,button,[role=button],[download]').filter(control =>
      control.hasAttribute('download') || /^(下载|下载附件|附件下载|查看附件)$/.test(text(control))).length
  } : {};
  const result = {view_count: views.length, latest_label_count: 1, panel_bound: panel !== view,
          title_inputs: titleInputs(panel).length, search_controls: queryButtons(panel).length,
          visible_rows: controls(panel, 'tbody tr').length, links, ...downloadControls};
  if (!options?.title || panel === view) return result;
  if (options.action === 'search') {
    if (result.title_inputs !== 1 || result.search_controls !== 1) return result;
    const [input] = titleInputs(panel), [button] = queryButtons(panel);
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (!setter || button.disabled || button.matches('.is-disabled,[aria-disabled=true]') ||
        button.closest('a[href]') || button.querySelector('a[href]')) return result;
    setter.call(input, options.title);
    input.dispatchEvent(new Event('input', {bubbles: true}));
    if (input.value !== options.title || !visible(button) || button.disabled ||
        button.matches('.is-disabled,[aria-disabled=true]')) return result;
    const openWindow = window.open;
    const preventPopup = () => null;
    if (!Reflect.set(window, 'open', preventPopup) || window.open !== preventPopup) return result;
    try { button.click(); } finally { if (window.open === preventPopup) window.open = openWindow; }
    return {...result, search_clicked: true};
  }
  if (options.action === 'match') {
    const title = options.title.trim();
    const matches = controls(panel, 'tbody tr').filter(row =>
      [...row.cells].some(cell => cell.innerText.trim() === title));
    const actions = matches.length === 1 ? controls(matches[0], 'a[href],button,[role=button],[download]') : [];
    return {...result, matching_rows: matches.length, matching_row_actions: actions.length};
  }
  return result;
}"""

ATTACHMENT_HOME_CLICK_JS = r"""async (options = {}) => {
  const visible = element => element?.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden';
  const headers = [], seen = new Set();
  const visit = component => {
    if (!component || seen.has(component)) return;
    seen.add(component);
    if (component.$options?.name === 'chHeader' && visible(component.$el)) headers.push(component);
    for (const child of component.$children || []) visit(child);
  };
  visit(document.querySelector('#app')?.__vue__);
  if (headers.length !== 1) return {header_count: headers.length};
  const [header] = headers;
  const catalogues = Array.isArray(header.catalogues) ? header.catalogues : [];
  const home = catalogues.filter(item => item?.label === '首页');
  const controls = [...header.$el.querySelectorAll('[role=menuitem]')].filter(element =>
    visible(element) && element.innerText?.trim() === '首页');
  const summary = {header_count: 1, catalogue_home_count: home.length, home_control_count: controls.length};
  if (home.length !== 1 || controls.length !== 1) return summary;
  const [control] = controls;
  if (control.matches('.is-disabled, [aria-disabled=true]') || control.closest('a[href]') ||
      control.querySelector('a[href]')) return summary;
  if (options?.inspectOnly === true) return {...summary, home_control_ready: true};
  let popupRequested = false;
  const openWindow = window.open;
  const preventPopup = () => { popupRequested = true; return null; };
  if (!Reflect.set(window, 'open', preventPopup) || window.open !== preventPopup) return summary;
  try {
    control.click();
    await new Promise(resolve => setTimeout(resolve, 450));
    return {...summary, home_clicked: true, popup_requested: popupRequested};
  } finally {
    if (window.open === preventPopup) window.open = openWindow;
  }
}"""

ATTACHMENT_ENTRY_DIAGNOSTIC_JS = r"""async ({path, reference, action}) => {
  const menu = await (""" + MENU_JS + r""")({path, action: 'read'});
  if (menu.count !== 1 || !menu.selected) return {reason: 'attachment_menu_not_selected'};
  const visible = el => el?.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const asides = [], views = [], visited = new Set();
  const visit = vm => {
    if (!vm || visited.has(vm)) return;
    visited.add(vm);
    if (vm.$options?.name === 'chAside') asides.push(vm);
    if (vm.$options?.name === 'operationOrganizationQuery' && visible(vm.$el)) views.push(vm);
    for (const child of vm.$children || []) visit(child);
  };
  visit(document.querySelector('#app')?.__vue__);
  if (views.length !== 1 || asides.length !== 1) return {reason: 'attachment_view_not_unique'};
  const [view] = views, [aside] = asides;
  if (String(view.viewId) !== menu.id || aside.viewName !== 'operationOrganizationQuery' || aside.viewCode !== view.infoCode)
    return {reason: 'attachment_view_not_bound'};
  const rows = Array.isArray(view.resultValue) ? view.resultValue : null;
  const rendered = [...view.$el.querySelectorAll('.el-table__body-wrapper tbody tr')].filter(visible);
  const controls = {title_click: typeof view.titleClick === 'function', watch_detail: typeof view.watchDetail === 'function',
                    handle_preview: typeof view.handlePreview === 'function',
                    result_rows: rows?.length ?? null, detail_open: view.dialogTableVisible === true,
                    visible_table_rows: rendered.length};
  if (!reference) return controls;
  const found = rows?.filter(row => row.guid === reference.guid && row.title === reference.title) || [];
  if (found.length !== 1) return {...controls, ready: false, reason: 'attachment_live_record_not_unique'};
  let files = found[0].attachment;
  if (typeof files === 'string') {
    try { files = JSON.parse(files); } catch { files = null; }
  }
  const sameId = Array.isArray(files) ? files.filter(file => file?.id === reference.fileId) : [];
  if (sameId.length !== 1 || sameId[0].name !== reference.fileName)
    return {...controls, ready: false, reason: 'attachment_live_file_not_bound'};
  const renderedRows = rendered.filter(row => [...row.cells].some(cell => cell.innerText.trim() === reference.title));
  if (renderedRows.length !== 1 || controls.detail_open || !(controls.title_click || controls.watch_detail))
    return {...controls, ready: false, reason: 'attachment_live_controls_not_bound'};
  const titleControls = [...renderedRows[0].querySelectorAll('a,button,[role=button],.el-link')].filter(control =>
    visible(control) && control.innerText.trim() === reference.title);
  const titleControl = titleControls.length === 1 ? titleControls[0] : null;
  const renderedRow = renderedRows[0];
  const titleCells = [...renderedRow.cells].filter(cell => cell.innerText.trim() === reference.title);
  const clickTargets = new Map();
  const detailTargets = new Map();
  const seenVNodes = new Set();
  const matchesMethod = (listener, method, name) => {
    if (typeof method !== 'function') return false;
    const functions = Array.isArray(listener?.fns) ? listener.fns : [listener?.fns || listener];
    return functions.some(candidate => typeof candidate === 'function' &&
      (candidate === method || new RegExp(`\\b${name}\\s*\\(`).test(Function.prototype.toString.call(candidate))));
  };
  const inspectVNode = vnode => {
    if (!vnode || seenVNodes.has(vnode)) return;
    seenVNodes.add(vnode);
    const element = vnode.elm;
    if (element?.nodeType === 1 && visible(element) && renderedRow.contains(element)) {
      const isTitle = titleCells.length === 1 && titleCells[0].contains(element) &&
        element.innerText?.trim() === reference.title;
      const listeners = [vnode.data?.on?.click, vnode.data?.nativeOn?.click, vnode.componentOptions?.listeners?.click];
      for (const name of ['titleClick', 'watchDetail', 'handlePreview']) {
        if (listeners.some(listener => matchesMethod(listener, view[name], name))) {
          const detail = {tag: element.localName, handler: name};
          detailTargets.set(element, detail);
          if (isTitle) clickTargets.set(element, detail);
        }
      }
    }
    for (const child of vnode.children || []) inspectVNode(child);
    inspectVNode(vnode.componentInstance?._vnode);
  };
  inspectVNode(view._vnode);
  const table = renderedRow.closest('.el-table')?.__vue__;
  const rowClickBound = !!table && matchesMethod(table.$listeners?.['row-click'], view.rowClick, 'rowClick');
  if (action === 'probe-detail' || action === 'probe-control') {
    const controlMode = action === 'probe-control';
    const controls = [...detailTargets].filter(([element]) =>
      !element.closest('a[href]:not([href="#"])') && !element.matches(':disabled, [aria-disabled=true]'));
    const detailControls = controls.filter(([, {handler}]) => handler !== 'handlePreview');
    const targets = detailControls.length ? detailControls : controls;
    const summary = {native_detail_bindings: [...detailTargets.values()], detail_control_count: targets.length};
    const target = controlMode ? targets.length === 1 && targets[0][0] :
      rowClickBound && titleCells.length === 1 && titleCells[0];
    if (!target || typeof target.click !== 'function')
      return {...summary, ready: false, reason: 'attachment_detail_click_not_bound'};
    let popupRequested = false;
    const openWindow = window.open;
    const preventPopup = () => { popupRequested = true; return null; };
    if (!Reflect.set(window, 'open', preventPopup) || window.open !== preventPopup)
      return {ready: false, reason: 'attachment_detail_popup_guard_unavailable'};
    try {
      target.click();
      await new Promise(resolve => setTimeout(resolve, 450));
      const dialogs = [...view.$el.querySelectorAll('.el-dialog__wrapper')].filter(visible);
      const matchingFileControls = dialogs.flatMap(dialog => [...dialog.querySelectorAll('a,button,[role=button],.el-link')]
        .filter(el => visible(el) && el.innerText?.trim() === reference.fileName));
      return {...summary, ready: !popupRequested, row_clicked: !controlMode, detail_control_clicked: controlMode,
              popup_requested: popupRequested,
              detail_open: view.dialogTableVisible === true, visible_dialogs: dialogs.length,
              matched_file_controls: matchingFileControls.length};
    } finally {
      if (window.open === preventPopup) window.open = openWindow;
    }
  }
  const href = titleControl?.getAttribute('href');
  let link = 'none';
  if (href && href !== '#') {
    try { link = new URL(href, location.href).origin === location.origin ? 'same_origin' : 'other_origin'; }
    catch { link = 'invalid'; }
  }
  return {...controls, ready: true, title_control_count: titleControls.length, title_cell_count: titleCells.length,
          vue_title_click_bindings: [...clickTargets.values()], row_click_bound: rowClickBound,
          title_control: titleControl ? {tag: titleControl.localName, link,
            same_tab: !titleControl.target || titleControl.target === '_self'} : null};
}"""

FILTER_EMPTY_VIEW_JS = r"""() => {
  const area = document.querySelector('#app') || document.body;
  const visible = selector => [...area.querySelectorAll(selector)].filter(el =>
    el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
  if (document.readyState !== 'complete' || visible('.el-loading-mask,[aria-busy=true],.el-table tbody tr,table tbody tr').length)
    return null;
  const empty = /^(暂无数据|暂无记录|无数据|未查询到数据|没有数据|No Data)$/i;
  const shown = selector => visible(selector).filter(el => empty.test(el.innerText.trim().replace(/\s+/g, ' ')));
  const placeholders = shown('.el-table__empty-text');
  const descriptions = shown('.el-empty__description');
  if (placeholders.length + descriptions.length !== 1) return null;
  return placeholders.length ? 'empty_placeholder' : 'empty_description';
}"""

DISPATCH_DIAGNOSTIC_JS = r"""({labels, attempt}) => {
  const inputs = [...document.querySelectorAll('input')].filter(el => el.getClientRects().length &&
    labels.includes(el.placeholder || el.getAttribute('aria-label') || ''));
  const month = inputs.length === 1 ? inputs[0].value : '';
  const action = globalThis[Symbol.for('pmos.jilin.dispatch-diagnostic')];
  return {month: /^\d{4}-?(?:0[1-9]|1[0-2])$/.test(month) ? month : null,
          action: action?.attempt === attempt ? action.kind : null};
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
VIEW_JS = r"""async ({binding, paginated, desired, action, memberType, memberInitializing, memberReadPager}, bindQuery) => {
  const unavailable = reason => action === 'inspect' ? {reason} : null;
  const shown = (root, css) => [...root.querySelectorAll(css)].filter(e =>
    e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
  const app = document.querySelector('#app');
  const root = app?.__vue__;
  if (!app || (!root && !(app.__vue_app__ && app._vnode))) return unavailable('native_root_missing');
  const settlementDay = binding.dataset === 'JL558';
  const queryOnlyRoutes = {
    JL227: ['/pxf-settlement-outnetpub/', '/pxf-settlement-outnetpub/InformationDisclosureRouter/temporaryInformation'],
    JL307: ['/pxf-settlement-outnetpub/', '/pxf-settlement-outnetpub/InformationDisclosureRouter/temporaryInformation'],
    JL320: ['/pxf-service-omarketservice/', '/pxf-service-omarketservice/publicInfo'],
    JL304: ['/pxf-settlement-outnetpub/', '/pxf-settlement-outnetpub/InformationDisclosureRouter/BasicOperationInformation'],
    JL318: ['/pxf-transaction-out/', '/pxf-transaction-out/statement/consenergy'],
  };
  const queryOnlyRoute = queryOnlyRoutes[binding.dataset];
  const monthQuery = ['JL304', 'JL318'].includes(binding.dataset);
  const queryOnlyList = queryOnlyRoute && binding.periodKind === (monthQuery ? 'month' : 'snapshot') && !binding.component &&
    location.pathname === queryOnlyRoute[0] && binding.route === queryOnlyRoute[1] &&
    location.hash.split('?', 1)[0] === '#' + binding.route;
  const dateLabels = binding.dateLabels || [];
  const scopedDate = binding.dateFormFields !== undefined;
  const dates = scopedDate ? [] : shown(app, 'input').filter(e => dateLabels.includes(e.placeholder || e.getAttribute('aria-label')));
  const pattern = {day: /^\d{4}-\d{2}-\d{2}$/, month: /^\d{4}-\d{2}$/, year: /^\d{4}$/}[binding.periodKind];
  const initialBlankDate = binding.dataset === 'JL272' && binding.preparePeriod === '{date}' && desired.page === 1;
  if (scopedDate && (root || binding.component || !pattern || typeof bindQuery !== 'function')) return null;
  if (!scopedDate && pattern && !binding.component && (dates.length !== binding.dateInputCount ||
      !dates.every(input => (settlementDay || initialBlankDate) && !input.value || pattern.test(input.value))))
    return unavailable('date_inputs_not_ready');
  let period = pattern && (dates.length === 1 || settlementDay && dates.every(input => input.value === dates[0].value))
    ? dates[0]?.value || null : null;
  const vue2 = [], seen = new Set();
  const walk = vm => {
    if (!vm || seen.has(vm)) return;
    seen.add(vm);
    vue2.push(vm);
    (vm.$children || []).forEach(walk);
  };
  walk(root);
  if (binding.component) {
    if (binding.component === 'marketShowQueryZHC') {
      const ready = await bindQuery({...binding, navigationMember: true, memberType, memberInitializing, memberReadPager});
      return ready ? {generation: performance.timeOrigin, period: null, pageSize: null, fingerprint: 0,
        memberPager: ready.pager ?? null}
        : unavailable('member_scope_not_ready');
    }
    const views = vue2.filter(vm => vm.$options?.name === binding.component && vm.$el?.getClientRects().length);
    const asides = vue2.filter(vm => vm.$options?.name === 'chAside');
    if (views.length !== 1 || asides.length !== 1 || asides[0].viewName !== binding.component
        || asides[0].viewCode !== views[0].infoCode) return unavailable('selected_component_not_ready');
    const view = views[0];
    const selected = shown(app, '.el-tree').map(e => e.__vue__?.getCurrentNode?.())
      .map(node => node?.currentNode || node).filter(node => node && (node.label || node.name) === binding.title
        && (view.viewId ? node.guid === view.viewId : node.infoCode === view.infoCode));
    if (selected.length !== 1 || typeof view.queryData !== 'function'
        || (view.queryParam?.data?.menuId && view.queryParam.data.menuId !== view.viewId))
      return unavailable('selected_menu_not_ready');
  }
  const pagers = shown(app, '.el-pagination');
  if (paginated && pagers.length !== 1 && !(settlementDay && pagers.length === 0 && desired.page === 1))
    return unavailable(pagers.length ? 'pager_ambiguous' : 'pager_missing');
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
    if (scopedDate) return !!await bindQuery({...binding, navigationFormDate: 'select', navigationPeriod: desired.period});
    const nativeMonth = binding.dataset === 'JL304';
    if (dates.length !== 1 || !pattern?.test(desired.period) || dates[0].disabled ||
        (dates[0].readOnly && !nativeMonth)) return false;
    if (root) {
      const pickers = vue2.filter(vm => vm.$options?.name === 'ElDatePicker' && vm.$el?.contains(dates[0]));
      let picker = pickers.length === 1 ? pickers[0] : null;
      if (nativeMonth && !pickers.length) {
        let owner = dates[0].__vue__;
        for (let element = dates[0]; !owner && element && element !== app; element = element.parentElement)
          owner = element.__vue__;
        for (; owner && owner.$options?.name !== 'ElDatePicker'; owner = owner.$parent) {}
        picker = owner;
      }
      if (typeof picker?.$emit !== 'function' || (nativeMonth && (picker.disabled || picker.readonly))) return false;
      picker.$emit('input', desired.period);
      if (root.$nextTick) await root.$nextTick();
      picker.$emit('change', desired.period);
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
  if (document.readyState !== 'complete') return unavailable('document_loading');
  if (shown(app, '.el-loading-mask,[aria-busy=true]').length) return unavailable('report_loading');
  if (settlementDay || queryOnlyList) {
    const buttons = shown(app, 'button').filter(button => /^\s*查\s*询\s*$/.test(button.innerText || button.textContent || ''));
    if (buttons.length !== 1 || buttons[0].disabled || buttons[0].getAttribute?.('aria-disabled') === 'true')
      return unavailable('query_button_not_ready');
    if (queryOnlyList && (!pager || !Number.isInteger(pageSize) || pageSize <= 0))
      return unavailable('pager_model_not_ready');
  } else if (!result) return unavailable('report_result_not_rendered');
  if (scopedDate) {
    const date = await bindQuery({...binding, navigationFormDate: 'read'});
    if (!date || !pattern.test(date.period)) return unavailable('native_date_model_not_ready');
    period = date.period;
  }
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


def comprehensive_snapshot_page(request):
    if not request or request.get("_jilin_filter_inventory"):
        return False
    plan = request.get("_jilin_navigation") or {}
    binding = plan.get("binding", {})
    args = request.get("args", ())
    return (plan.get("entry") == request.get("frame") == COMPREHENSIVE and plan.get("paginated")
            and request.get("path") in COMPREHENSIVE_LEAF_PATHS and request.get("method") == "POST"
            and request.get("transport") == "component" and request.get("call") == "__pmosJilinQuery"
            and binding.get("component") and binding.get("periodKind") == "snapshot"
            and not any(binding.get(key) for key in ("dateLabels", "dateFormFields", "preparePeriod"))
            and not (request.get("preflight") or request.get("set") or request.get("match_request_body"))
            and request.get("_jilin_page_identity") is not None
            and len(args) == 3 and type(args[1]) is int and args[1] >= 1
            and type(args[2]) is int and 0 < args[2] <= 1000)


def comprehensive_leaf_first_page(request):
    return comprehensive_snapshot_page(request) and request["args"][1] == 1


@dataclass(frozen=True)
class _QueryPage:
    identity: bytes
    period: str
    page: int
    size: int

    def follows(self, previous):
        return (self.identity == previous.identity and self.period == previous.period and self.size == previous.size
                and self.page == previous.page + 1)

    def native_args(self, token):
        return {"token": token, "period": self.period, "page": self.page, "size": self.size}


@dataclass(frozen=True)
class _VerifiedView:
    query: _QueryPage
    frame: object
    frame_url: str
    shell_url: str
    token: str


class JilinNavigation:
    def __init__(self, page, province, gate):
        self.page, self.province, self.gate = page, province, gate
        self.origin = province.origin
        self.timeout = province.policy.request_timeout_seconds
        self._form_date_view = None
        self._filter_controls = None
        self._prepared_frame = self._verified_view = self._pending_view = None
        self._list_retry_view = None
        self._prepared_period = None
        self._attachment_home_observed = False

    @staticmethod
    def _query_page(request):
        identity = request.get("_jilin_page_identity")
        plan = request.get("_jilin_navigation")
        args = request.get("args", ())
        if (not identity or not plan or not plan["paginated"] or len(args) != 3
                or request.get("transport") != "component" or request.get("call") != "__pmosJilinQuery"
                or request.get("set") or request.get("preflight") or request.get("_jilin_filter_selection") is not None
                or request.get("_pmos_sampling_recheck") is not None):
            return None
        binding = plan["binding"]
        period, page, size = args
        if (binding.get("component") or binding.get("periodKind") not in ("day", "month")
                or binding.get("dateInputCount") != 1 or not isinstance(period, str)
                or type(page) is not int or page < 1 or type(size) is not int or size not in (10, 50, 100, 200)):
            return None
        steps = request.get("prepare", ())
        if len(steps) != 1 or steps[0].get("script") != "jilin_bind_query":
            return None
        prepared = steps[0].get("args", {})
        if prepared.get("preparePeriod") != period or prepared.get("preparePageSize") != size:
            return None
        return _QueryPage(identity, period, page, size)

    def forget_page(self):
        self._prepared_frame = self._verified_view = self._pending_view = None
        self._prepared_period = None

    def retain_list_retry(self, request):
        pending = self._pending_view
        if pending is None or pending[0].query != self._query_page(request) or pending[3] != request.get("_pmos_attempt"):
            return False
        self._list_retry_view = (pending[0], pending[3])
        return True

    def discard_list_retry(self):
        self._list_retry_view = None

    async def retry_list_page(self, native, request):
        saved, self._list_retry_view = self._list_retry_view, None
        self.forget_page()
        query = self._query_page(request)
        plan = request["_jilin_navigation"]
        await self._check()
        if (saved is None or saved[1] != request.get("_jilin_retry_after") or query is None or saved[0].query != query
                or self.page.url != saved[0].shell_url or saved[0].frame.url != saved[0].frame_url
                or not await self._selected(plan) or await self._frame(request) != saved[0].frame
                or self.page.url != saved[0].shell_url or saved[0].frame.url != saved[0].frame_url):
            raise Fault("jilin_list_retry_view_changed", "local", unsent=True)
        await self._check()
        view = saved[0]
        self.gate.expect(view.frame, request)
        args = {**request["prepare"][0]["args"], "paginationRetry": query.native_args(view.token)}
        started = asyncio.get_running_loop().time()
        try:
            invoked = await view.frame.evaluate(native.scripts["jilin_bind_query"], args)
        except Exception:
            raise Fault("jilin_list_retry_action_unclear", "network") from None
        if invoked is not True:
            raise Fault("jilin_list_retry_control_unavailable", "local", unsent=not self.gate.target_sent)
        self._pending_view = (view, "retry", asyncio.get_running_loop().time() - started, request.get("_pmos_attempt"))

    def page_verified(self, request):
        pending, self._pending_view = self._pending_view, None
        if pending is None:
            return
        view, mode, elapsed, attempt = pending
        if view.query != self._query_page(request) or attempt != request.get("_pmos_attempt"):
            return
        self.gate.record("jilin_page_step", dataset=request["_jilin_navigation"]["dataset"],
                         operation_attempt_id=attempt, page_number=view.query.page, page_size=view.query.size,
                         page_mode=mode, invoke_seconds=round(elapsed, 6))
        self._verified_view = view

    async def _try_next_page(self, previous, query, request, script):
        plan = request["_jilin_navigation"]
        if (not query.follows(previous.query) or self.page.url != previous.shell_url
                or previous.frame.url != previous.frame_url
                or not same_route(self.page.url, plan["entry"], self.origin)):
            return False
        # Different leaves can share the same frame URL. Confirm the current
        # leaf without reopening the menu or waiting for another ready window.
        if not await self._selected(plan):
            return False
        frame = await self._frame(request)
        if (frame is None or frame != previous.frame or frame.url != previous.frame_url
                or self.page.url != previous.shell_url):
            return False
        before = self.gate.business_seen
        self.gate.expect(frame, request)
        args = {**request["prepare"][0]["args"], "paginationNext": query.native_args(previous.token)}
        # False is returned only before the native pager runs. A failed JS
        # evaluation may have invoked it, so never try the slow path on error.
        try:
            sent = await frame.evaluate(script, args)
        except Exception:
            raise Fault("jilin_native_page_action_unclear", "network") from None
        if sent is not False:
            if sent is not True:
                raise Fault("jilin_native_page_result_unclear", "network")
            return True
        if self.gate.target is not None or self.gate.target_sent or self.gate.business_seen != before or self.gate.inflight:
            raise Fault("jilin_native_page_context_unclear", "network")
        self.gate.operation = None
        return False

    async def invoke(self, native, request):
        previous = self._verified_view
        self.forget_page()
        if request.get("_jilin_filter_inventory"):
            frame = await self.ensure_frame(request)
            if request.get("_jilin_filter_branch_plan"):
                async with self.gate.navigation("controls", request):
                    await native._prepare(frame, request["prepare"])
                    await self.gate.wait_idle()
            await self.prepare_filters(frame, request)
            raise Fault("jilin_filter_inventory_uncaptured", "local", unsent=True)
        if comprehensive_snapshot_page(request):
            await self.ensure_frame(request)
            return
        query = self._query_page(request)
        if query is None:
            if (request.get("_jilin_navigation") or {}).get("dataset") in DISPATCH_DIAGNOSTICS:
                step = request["prepare"][0]
                prepared = {**step, "args": {**step["args"], "diagnosticAttempt": request.get("_pmos_attempt")}}
                await native.invoke({**request, "prepare": [prepared]})
                return
            await native.invoke(request)
            return
        script = native.scripts["jilin_bind_query"]
        started = asyncio.get_running_loop().time()
        if previous and await self._try_next_page(previous, query, request, script):
            token, frame, mode = previous.token, previous.frame, "next"
        else:
            token, mode = token_hex(16), "prepare"
            step = request["prepare"][0]
            prepared = {**step, "args": {**step["args"], "paginationSession": query.native_args(token)}}
            try:
                await native.invoke({**request, "prepare": [prepared]})
                frame = self._prepared_frame
            except Fault as fault:
                if (query.page > 1 and self._prepared_frame is not None and self.gate.operation is None
                        and fault.category == "local" and fault.code in NATIVE_RESUME_PREPARATION_FAILURES):
                    self._reject_page_period(request, self._prepared_period, fault.code)
                raise
            finally:
                self._prepared_frame = self._prepared_period = None
        if frame is not None:
            view = _VerifiedView(query, frame, frame.url, self.page.url, token)
            self._pending_view = (view, mode, asyncio.get_running_loop().time() - started, request.get("_pmos_attempt"))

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

    async def _diagnose(self, target, script, event, dataset, args=None):
        with suppress(Exception):
            detail = await asyncio.wait_for(target.evaluate(script, args), timeout=1)
            if isinstance(detail, dict):
                self.gate.record(event, dataset=dataset, **detail)
                return detail

    async def _diagnose_menu(self, plan):
        return await self._diagnose(self.page, MENU_DIAGNOSTIC_JS, "jilin_menu_path_diagnostic", plan["dataset"],
                                    {"path": plan["path"], "section": plan.get("section")})

    async def inspect_attachment_row(self, plan, reference):
        await self._check()
        frame = self.page.main_frame
        if not same_route(frame.url, COMPREHENSIVE, self.origin) or not await self._selected(plan):
            return {"ready": False, "reason": "attachment_menu_not_selected"}
        detail = await self._diagnose(frame, ATTACHMENT_ENTRY_DIAGNOSTIC_JS, "jilin_attachment_row_diagnostic",
                                      plan["dataset"], {"path": plan["path"], "reference": reference})
        return detail or {"ready": False, "reason": "attachment_readiness_unavailable"}

    async def probe_attachment_detail(self, plan, reference, listing_attempt, *, use_control=False):
        await self._check()
        frame = self.page.main_frame
        if not same_route(frame.url, COMPREHENSIVE, self.origin) or not await self._selected(plan):
            return {"ready": False, "reason": "attachment_menu_not_selected"}
        async with self.gate.attachment_detail_probe(listing_attempt) as requests:
            view = await self._diagnose(frame, ATTACHMENT_ENTRY_DIAGNOSTIC_JS, "jilin_attachment_detail_diagnostic",
                                        plan["dataset"], {"path": plan["path"], "reference": reference,
                                                          "action": "probe-control" if use_control else "probe-detail"})
            await asyncio.sleep(STABILITY_SECONDS)
        await self._check()
        await _alarm(self.page, self.province, self.gate)
        detail = view or {"ready": False, "reason": "attachment_detail_readiness_unavailable"}
        if not same_route(frame.url, COMPREHENSIVE, self.origin) or len(requests) > 16:
            detail = {**detail, "ready": False, "reason": "attachment_detail_probe_result_unverified"}
        elif detail.get("ready") and not (detail.get("visible_dialogs") or any("path" in request for request in requests)):
            detail = {**detail, "ready": False, "reason": "attachment_detail_native_action_unobserved"}
        return {**detail, "requests_not_sent": requests[:16]}

    async def probe_attachment_home(self, plan, listing_attempt):
        await self._check()
        frame = self.page.main_frame
        if not same_route(frame.url, COMPREHENSIVE, self.origin) or not await self._selected(plan):
            return {"ready": False, "reason": "attachment_menu_not_selected"}
        async with self.gate.attachment_detail_probe(listing_attempt) as requests:
            click = await self._diagnose(frame, ATTACHMENT_HOME_CLICK_JS, "jilin_attachment_home_click_diagnostic",
                                         plan["dataset"]) or {}
            route_bound = any(same_route(frame.url, route, self.origin) for route in (COMPREHENSIVE, COMPREHENSIVE_HOME))
            panel = None
            if click.get("home_clicked") and click.get("popup_requested") is False and route_bound:
                panel = await self._diagnose(frame, ATTACHMENT_HOME_DIAGNOSTIC_JS,
                                             "jilin_attachment_home_diagnostic", plan["dataset"])
        await self._check()
        await _alarm(self.page, self.province, self.gate)
        ready = (panel is not None and panel.get("latest_label_count") == 1 and panel.get("title_inputs") == 1
                 and panel.get("search_controls") == 1 and len(requests) <= 16)
        return {**click, "panel": panel, "requests_not_sent": requests[:16], "ready": ready,
                "reason": None if ready else "attachment_home_controls_unverified"}

    async def inspect_initialized_attachment_home(self, request, plan):
        from ..production_jilin_attachment import HOME_SEARCH

        frame = self.page.main_frame
        click, panel = {}, None

        async def home_control():
            nonlocal click
            if not same_route(frame.url, COMPREHENSIVE, self.origin):
                return None
            with suppress(Exception):
                click = await asyncio.wait_for(frame.evaluate(ATTACHMENT_HOME_CLICK_JS, {"inspectOnly": True}), 1)
                return click.get("home_control_ready") is True

        control_ready = False
        async with self.gate.navigation("entry", request):
            try:
                control_ready = await self._wait(home_control, "attachment_home_header_not_ready")
            except Fault as fault:
                if fault.code != "attachment_home_header_not_ready":
                    raise
        if control_ready:
            clicked, panel = await self._open_initialized_attachment_home(frame, request, plan)
            click = {**click, **clicked}
        await self._check()
        ready = bool(panel and panel.get("latest_label_count") == 1 and panel.get("title_inputs") == 1
                     and panel.get("search_controls") == 1 and panel.get("panel_bound") is True)
        reason = "attachment_home_controls_unverified" if control_ready else "attachment_home_header_not_ready"
        if ready:
            reason = None
        detail = {**click, "panel": panel, "ready": ready, "reason": reason}
        if title := request.get(HOME_SEARCH):
            search = await self._search_initialized_attachment_home(request, title) if ready else {}
            detail.update(search=search, ready=False, reason="attachment_home_download_action_unbound")
        self.gate.record("jilin_attachment_initialized_home", dataset=plan["dataset"], **detail)
        raise Fault("jilin_attachment_home_inspected", "local", unsent=True, detail={"controls": detail})

    async def _search_initialized_attachment_home(self, request, title):
        frame = self.page.main_frame
        if not any(same_route(frame.url, path, self.origin) for path in (COMPREHENSIVE, COMPREHENSIVE_HOME)):
            return {"search_clicked": False}
        args = {"inspectRendered": True, "title": title}
        async with self.gate.navigation("attachment_home_search", request):
            started = await asyncio.wait_for(frame.evaluate(ATTACHMENT_HOME_DIAGNOSTIC_JS, {**args, "action": "search"}), 2)
            if not started.get("search_clicked"):
                return {"search_clicked": False}
            found = {}
            for _ in range(8):
                await asyncio.sleep(STABILITY_SECONDS)
                await self.gate.wait_idle()
                await self._check()
                found = await asyncio.wait_for(frame.evaluate(ATTACHMENT_HOME_DIAGNOSTIC_JS, {**args, "action": "match"}), 2)
                if found.get("matching_rows") == 1:
                    break
            return {"search_clicked": True, **{key: found.get(key) for key in (
                "matching_rows", "matching_row_actions", "latest_label_count", "panel_bound", "title_inputs",
                "search_controls", "visible_rows", "download_controls")}}

    async def _open_initialized_attachment_home(self, frame, request, plan):
        panel = None
        async with self.gate.navigation("attachment_home", request):
            click = await self._diagnose(frame, ATTACHMENT_HOME_CLICK_JS, "jilin_attachment_home_click_diagnostic",
                                         plan["dataset"]) or {}
            if click.get("home_clicked") is True and click.get("popup_requested") is False:
                async def initialized():
                    nonlocal panel
                    if not any(same_route(frame.url, path, self.origin) for path in (COMPREHENSIVE, COMPREHENSIVE_HOME)):
                        return None
                    await self.gate.wait_idle()
                    panel = await self._rendered_attachment_home()
                    if (panel.get("latest_label_count") == 1 and panel.get("title_inputs") == 1
                            and panel.get("search_controls") == 1 and panel.get("panel_bound") is True):
                        return True
                    return None

                try:
                    await self._wait(initialized, "attachment_home_controls_unverified")
                except Fault as fault:
                    if fault.code != "attachment_home_controls_unverified":
                        raise
        return click, panel

    async def _rendered_attachment_home(self):
        inspected = []
        for frame in self.page.frames:
            if frame.is_detached() or not any(
                same_route(frame.url, route, self.origin) for route in (COMPREHENSIVE, COMPREHENSIVE_HOME)
            ):
                continue
            try:
                if frame != self.page.main_frame and not await (await frame.frame_element()).is_visible():
                    continue
                result = await asyncio.wait_for(
                    frame.evaluate(ATTACHMENT_HOME_DIAGNOSTIC_JS, {"inspectRendered": True}), 1,
                )
                inspected.append(result)
            except TimeoutError:
                inspected.append({"timed_out": True})
            except Exception as error:
                if not frame.is_detached() or driver_gone(error):
                    raise
        frames = {"frame_count": len(inspected), "frames": inspected}
        matches = [result for result in inspected if result.get("latest_label_count") == 1]
        ambiguous = any(result.get("latest_label_count", 0) > 1 or result.get("view_count", 0) > 1
                        or result.get("timed_out") for result in inspected)
        return {**matches[0], **frames} if len(matches) == 1 and not ambiguous else frames

    async def diagnose_dispatch(self, request, paths):
        plan = request.get("_jilin_navigation") or {}
        if plan.get("dataset") not in DISPATCH_DIAGNOSTICS:
            return
        with suppress(Exception):
            frame = await asyncio.wait_for(self._frame(request), timeout=1)
            detail = {"month": None, "action": None}
            if frame is not None:
                detail = await asyncio.wait_for(frame.evaluate(DISPATCH_DIAGNOSTIC_JS, {
                    "labels": plan["binding"]["dateLabels"], "attempt": request["_pmos_attempt"],
                }), timeout=1)
            self.gate.record("jilin_report_dispatch_diagnostic", dataset=plan["dataset"],
                             month=detail["month"], submit_triggered=detail["action"] is not None,
                             action=detail["action"], recent_paths=paths)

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
        desired = {"period": args[0] if args else None, "page": args[1] if len(args) > 1 else None,
                   "size": args[2] if len(args) > 2 else None}
        binding = plan["binding"]
        script = VIEW_JS
        member = plan["dataset"] in MEMBER_LISTS
        if "dateFormFields" in binding or member:
            if self._form_date_view is None:
                bind_query = self.province.scripts()["jilin_bind_query"]
                self._form_date_view = f"args => ({VIEW_JS})(args, ({bind_query}\n))"
            script = self._form_date_view
        try:
            return await frame.evaluate(script, {"binding": binding, "paginated": plan["paginated"],
                                                 "desired": desired, "action": action,
                                                 "memberReadPager": request.get("_jilin_member_first", False),
                                                 "memberInitializing": member and self.gate.stage == "leaf",
                                                 "memberType": self.gate.ready_member_type() if member else None})
        except Exception as error:
            if frame.is_detached() and not driver_gone(error):
                return None
            raise

    async def _selected(self, plan):
        return (await self._menu(plan["path"])).get("selected", False)

    async def _ready_frame(self, request, plan, previous_frame=None, previous_generation=None):
        previous = None
        reason = "menu_selection_pending"
        frame = None

        async def stable():
            nonlocal previous, reason, frame
            if not await self._selected(plan):
                previous = None
                frame = None
                reason = "menu_selection_pending"
                return None
            frame = await self._frame(request)
            view = await self._view(frame, request, plan, "inspect") if frame else None
            if not view or "reason" in view or (frame == previous_frame and view["generation"] == previous_generation):
                reason = ((view or {}).get("reason") or ("previous_document" if view else
                          "native_view_detached" if frame else "report_frame_missing"))
                previous = None
                return None
            observation = frame, view, self.gate.business_seen
            if observation == previous and not self.gate.inflight:
                return frame, view
            reason = "report_stability_pending"
            previous = observation
            return None

        try:
            frame, view = await self._wait(stable, "jilin_report_view_not_ready")
        except (Fault, asyncio.CancelledError) as error:
            self.gate.record("jilin_report_readiness_pending", dataset=plan["dataset"], reason=reason)
            inventory = request.get("_jilin_filter_inventory") is True
            if reason == "menu_selection_pending" and (inventory or plan["dataset"] == "JL594"):
                await self._diagnose_menu(plan)
            if frame is not None and (inventory or plan["dataset"] in READINESS_DIAGNOSTICS):
                await self._diagnose(frame, REPORT_DIAGNOSTIC_JS, "jilin_report_controls_diagnostic", plan["dataset"])
            if reason == "menu_selection_pending" and plan["dataset"] == "JL594" and isinstance(error, Fault):
                raise Fault(MENU_LEAF_NOT_LOADED, "local", unsent=True, detail={"refusal_reason": reason}) from error
            raise
        if request.get("_jilin_filter_inventory") is True or self._query_page(request) is not None or (
                request.get("_jilin_page_identity") is not None and request.get("_jilin_filter_selection") is not None):
            # The selected leaf and its unique live frame are verified here,
            # before the leaf stage ends and the native call is bound.
            self.gate.mark_prepared_jilin_frame(frame, request)
        return frame, view

    async def _section(self, request, plan, *, force=False):
        category = plan["section"]
        if category is None or (not force and (await self._menu(plan["path"]))["count"] == 1):
            return
        async with self.gate.navigation("section", request):
            locator = self.page.get_by_role("menuitem", name=category, exact=True)
            directory_missing = await locator.count() == 0
            self.gate.record("jilin_comprehensive_directory_prepare", category=category,
                             load_required=directory_missing)
            load_started = False

            async def available():
                nonlocal load_started
                count = await locator.count()
                if count > 1:
                    raise Fault("jilin_category_ambiguous", "local", unsent=True)
                if count == 1:
                    return await locator.is_visible()
                if directory_missing and not load_started and not self.gate.inflight:
                    load_started = await self.page.evaluate(LOAD_CATEGORIES_JS)
                    if load_started:
                        self.gate.record("jilin_comprehensive_directory_load_started", category=category)
                        await self.gate.wait_idle()
                return False

            await self._wait(available, "jilin_category_missing")
            await self.gate.wait_idle()
            await self._wait(available, "jilin_category_missing")
            if not self._attachment_home_observed and same_route(self.page.url, COMPREHENSIVE, self.origin):
                observed = await self._diagnose(self.page.main_frame, ATTACHMENT_HOME_DIAGNOSTIC_JS,
                                                "jilin_attachment_home_diagnostic", plan["dataset"])
                self._attachment_home_observed = bool(observed and observed.get("latest_label_count") == 1)
            self.gate.record("jilin_comprehensive_section_click", category=category)
            await locator.click(timeout=self.timeout * 1000)

            previous = None

            async def loaded():
                nonlocal previous
                if self.gate.inflight or (await self._menu(plan["path"][:1]))["count"] != 1:
                    previous = None
                    return False
                await self.gate.wait_idle()
                observation = await self._menu(plan["path"][:1])
                if observation["count"] != 1:
                    previous = None
                    return False
                stamp = observation.get("id"), self.gate.business_seen
                stable = stamp == previous and not self.gate.inflight
                previous = stamp
                return stable

            try:
                await self._wait(loaded, "jilin_category_tree_not_loaded")
            except Fault as error:
                if error.code != "jilin_category_tree_not_loaded":
                    raise
                detail = await self._diagnose_menu(plan)
                if (plan["dataset"] in {"JL450", "JL596"} and detail and detail.get("level") == 1
                        and detail.get("matches") == 0 and detail.get("rendered_children") == []):
                    raise Fault(MENU_LEAF_NOT_LOADED, "local", unsent=True, detail={"jilin_menu_root_empty": True}) from error
                raise
            await self._check()
            detail = await self._diagnose_menu(plan) if plan["dataset"] in MEMBER_LISTS else None
            self.gate.record("jilin_comprehensive_section_tree_ready", category=category,
                             **({"section_selected": detail.get("section_selected")} if detail else {}))

    async def _leaf(self, plan, request=None):
        path = plan["path"]
        expansion_attempts = set()
        reason = "menu_path_unresolved"

        async def click():
            nonlocal reason
            leaf = await self._menu(path)
            if leaf["count"]:
                prepared = await self._menu(path, "prepare-click")
                if prepared.get("prepared") is not True or prepared.get("id") != leaf["id"]:
                    reason = prepared.get("click_reason", "leaf_not_prepared")
                    return None
                await self.gate.wait_idle()
                await self._check()
                if request is not None:
                    # Arm only the actual leaf click. Earlier directory and
                    # tree expansion requests cannot acquire its identity.
                    started = asyncio.get_running_loop().time()
                    before_frame_url = getattr(self.page.main_frame, "url", None)
                    click_id = None
                    try:
                        click_id = self.gate.expect_comprehensive_leaf(self.page.main_frame, request, leaf["id"])
                        clicked = await self.page.evaluate(MENU_JS, {"path": path, "action": "click-only",
                                                                    "expectedId": leaf["id"]})
                    except Exception as error:
                        self.gate.record(
                            "jilin_comprehensive_leaf_click",
                            path=path,
                            menu_id=leaf["id"],
                            click_id=click_id,
                            selected=leaf.get("selected"),
                            clicked=False,
                            click_reason="evaluate_error",
                            before_frame_url=before_frame_url,
                            after_frame_url=getattr(self.page.main_frame, "url", None),
                            elapsed_seconds=round(asyncio.get_running_loop().time() - started, 6),
                            error=type(error).__name__,
                        )
                        raise
                    confirmed = clicked.get("clicked") is True and clicked.get("id") == leaf["id"]
                    self.gate.record(
                        "jilin_comprehensive_leaf_click",
                        path=path,
                        menu_id=leaf["id"],
                        click_id=click_id,
                        selected=leaf.get("selected"),
                        clicked=confirmed,
                        click_reason=clicked.get("click_reason"),
                        before_frame_url=before_frame_url,
                        after_frame_url=getattr(self.page.main_frame, "url", None),
                        elapsed_seconds=round(asyncio.get_running_loop().time() - started, 6),
                    )
                    if not confirmed:
                        reason = clicked.get("click_reason", "leaf_click_unconfirmed")
                        raise Fault(LEAF_QUERY_MISSING, "local", unsent=not self.gate.target_sent)
                    self.gate.note_comprehensive_leaf_click_result(True)
                    return True
                clicked = await self.page.evaluate(MENU_JS, {"path": path, "action": "click-only",
                                                            "expectedId": leaf["id"]})
                reason = clicked.get("click_reason", "leaf_clicked")
                if clicked.get("clicked"):
                    self.gate.record("jilin_menu_leaf_clicked", dataset=plan["dataset"], path=path)
                    return True
                return None
            reason = leaf.get("click_reason", "menu_path_unresolved")
            for length in range(1, len(path)):
                if length not in expansion_attempts and (await self._menu(path[:length], "expand")).get("expanded"):
                    expansion_attempts.add(length)
                    await self.gate.wait_idle()
                    break
            return None

        try:
            await self._wait(click, MENU_LEAF_NOT_LOADED)
        except (Fault, asyncio.CancelledError) as error:
            self.gate.record("jilin_menu_leaf_pending", dataset=plan["dataset"], reason=reason,
                             expanded_prefixes=sorted(expansion_attempts))
            detail = await self._diagnose_menu(plan)
            if isinstance(error, Fault) and error.code == MENU_LEAF_NOT_LOADED and detail:
                if detail.get("level") == 1 and detail.get("matches") == 0 and detail.get("rendered_children") == []:
                    error.detail["jilin_menu_root_empty"] = True
            raise

    async def _snapshot_next_page(self, plan, request):
        leaf = await self._menu(plan["path"])
        if leaf["count"] != 1 or not leaf.get("selected"):
            raise Fault("jilin_snapshot_native_page_not_ready", "local", unsent=True)
        await self.gate.wait_idle()
        await self._check()
        frame = self.page.main_frame
        click_id = self.gate.expect_comprehensive_leaf(frame, request, leaf["id"])
        arguments = {"path": plan["path"], "menuId": leaf["id"], "component": plan["binding"]["component"],
                     "page": request["args"][1], "size": request["args"][2]}
        clicked = await frame.evaluate(SNAPSHOT_PAGE_CLICK_JS, arguments)
        confirmed = clicked.get("clicked") is True
        self.gate.record("jilin_comprehensive_page_click", click_id=click_id, page_number=arguments["page"], clicked=confirmed)
        if not confirmed:
            raise Fault("jilin_snapshot_native_page_not_ready", "local", unsent=True)
        self.gate.note_comprehensive_leaf_click_result(True)

    async def _snapshot_resize(self, plan, request):
        await self._leaf(plan)
        frame = self.page.main_frame
        size = request["_jilin_snapshot_resize"]

        async def available():
            selected = await self._menu(plan["path"])
            if selected["count"] != 1 or not selected.get("selected") or not same_route(frame.url, COMPREHENSIVE, self.origin):
                return None
            args = {"path": plan["path"], "menuId": selected["id"], "component": plan["binding"]["component"], "size": size}
            return args if await frame.evaluate(SNAPSHOT_RESIZE_JS, {**args, "emit": False}) is True else None

        args = await self._wait(available, "jilin_snapshot_native_size_not_ready")
        await self.gate.wait_idle()
        await self._check()
        click_id = self.gate.expect_comprehensive_leaf(frame, request, args["menuId"])
        invoked = await frame.evaluate(SNAPSHOT_RESIZE_JS, {**args, "emit": True})
        self.gate.record("jilin_comprehensive_native_size_change", click_id=click_id, page_size=size, invoked=invoked is True)
        if invoked is not True:
            raise Fault("jilin_snapshot_native_size_not_ready", "local", unsent=True)
        self.gate.note_comprehensive_leaf_click_result(True)

    def _reject_page_period(self, request, observed_period, reason):
        period, page = request["args"][:2]
        detail = {"observed_period": observed_period, "wanted_period": period, "refusal_reason": reason}
        self.gate.record(PAGE_PERIOD_REVIEW, dataset=request["_jilin_navigation"]["dataset"],
                         page_number=page, **detail)
        raise Fault(PAGE_PERIOD_REVIEW, "local", unsent=True, detail=detail) from None

    async def _setup(self, frame, view, request, plan):
        args = request.get("args", [])
        if not plan["paginated"] or len(args) < 3 or plan["binding"].get("component"):
            return frame
        period, page, size = args[:3]
        resume = page > 1 and self._query_page(request) is not None
        if plan["dataset"] in DISPATCH_DIAGNOSTICS and view["period"] != period:
            async with self.gate.navigation("controls", request):
                if plan["dataset"] == "JL318":
                    field = frame.get_by_placeholder("选择月份", exact=True).and_(frame.locator("input:visible"))
                    if await field.count() != 1 or not await field.is_editable():
                        raise Fault("jilin_native_date_picker_missing", "local", unsent=True)
                    await field.fill(period, timeout=self.timeout * 1000)
                    await field.press("Enter", timeout=self.timeout * 1000)
                    await field.press("Tab", timeout=self.timeout * 1000)
                elif not await self._view(frame, request, plan, "date"):
                    raise Fault("jilin_native_date_picker_missing", "local", unsent=True)

                async def correct_month():
                    current = await self._view(frame, request, plan)
                    return current if current and current["period"] == period else None

                view = await self._wait(correct_month, "jilin_page_period_not_set")
                self.gate.record("jilin_native_month_input", dataset=plan["dataset"], period=period)
        if plan["dataset"] == "JL558" and view["period"] != period:
            async with self.gate.navigation("controls", request):
                for label in plan["binding"]["dateLabels"]:
                    await self._check()
                    if await self._frame(request) != frame or not await self._selected(plan):
                        raise Fault("jilin_report_selection_changed", "local", unsent=True)
                    field = frame.get_by_placeholder(label, exact=True).and_(frame.locator("input:visible"))
                    if await field.count() != 1 or not await field.is_editable():
                        raise Fault("jilin_date_input_changed", "local", unsent=True)
                    if await field.input_value() != period:
                        await field.fill(period, timeout=self.timeout * 1000)
                        await field.press("Enter", timeout=self.timeout * 1000)
                        await field.press("Tab", timeout=self.timeout * 1000)
                        await self.gate.wait_idle()

                async def same_day():
                    current = await self._view(frame, request, plan)
                    return current if current is not None and current["period"] == period else None

                view = await self._wait(same_day, "jilin_page_period_not_set")
        if view["pageSize"] is not None and view["pageSize"] != size:
            try:
                async with self.gate.navigation("controls", request):
                    if not await self._view(frame, request, plan, "size"):
                        raise Fault("jilin_page_size_requires_review", "local", unsent=True)

                    async def changed_size():
                        current = await self._view(frame, request, plan)
                        return current if current is not None and current["pageSize"] == size else None

                    view = await self._wait(changed_size, "jilin_page_size_not_set")
                    await asyncio.sleep(STABILITY_SECONDS)
            except Fault as fault:
                if (resume and fault.unsent and fault.category == "local" and fault.code in (
                        "jilin_page_size_requires_review", "jilin_page_size_not_set")):
                    self._reject_page_period(request, view["period"], fault.code)
                raise
        if resume:
            # The first page and a resumed page use the same native date model.
            # The binder verifies it before the formal call may click a page.
            self._prepared_period = view["period"]
            return frame
        if page > 1 and view["period"] and view["period"] != period:
            async with self.gate.navigation("controls", request):
                if not await self._view(frame, request, plan, "date"):
                    self._reject_page_period(request, view["period"], "page_date_control_refused")
                async def changed_period():
                    current = await self._view(frame, request, plan)
                    return current is not None and current["period"] == period
                try:
                    await self._wait(changed_period, "jilin_page_period_not_set")
                except Fault as fault:
                    if fault.code != "jilin_page_period_not_set":
                        raise
                    self._reject_page_period(request, view["period"], fault.code)
                await asyncio.sleep(STABILITY_SECONDS)
        return frame

    def _prepare_member_size(self, view, request):
        if not request.get("_jilin_member_first"):
            return
        pager = view.get("memberPager") or {}
        live = pager.get("total")
        hint = request.get("_jilin_member_total_hint")
        total = live if type(live) is int and live > 0 else hint
        sizes = pager.get("sizes") or []
        selected = min((size for size in sizes if type(size) is int and type(total) is int
                        and 1 <= total <= size <= 1000), default=None)
        strict = hint is not None
        if selected is None:
            if strict:
                raise Fault("jilin_member_one_page_unavailable", "local", unsent=True)
            return
        proof = {"size": selected, "total": total}
        step, = request["prepare"]
        request["prepare"] = [{**step, "args": {**step["args"], "memberOnePage": proof}}]
        request["_jilin_member_one_page"] = proof
        self.gate.record("jilin_member_native_size_selected", dataset=request["_jilin_navigation"]["dataset"],
                         page_size=selected, total=total, total_source="live" if total == live else "reviewed_original")

    async def _enter(self, request, plan, *, cold=False):
        async with self.gate.navigation("entry", request):
            if cold:
                self.gate.record("jilin_comprehensive_cold_entry", dataset=plan["dataset"])
                await self.gate.open_entry(self.page, self.origin + plan["entry"], reload=True)
            else:
                await self.gate.open_entry(self.page, self.origin + plan["entry"])
            await asyncio.sleep(STABILITY_SECONDS)
        await self._check()

    async def survey_filters(self, frame, request):
        if not request.get("_jilin_filter_survey"):
            return
        from ..production_jilin_filter_coverage import fixed_member_filter

        plan = request["_jilin_navigation"]
        if self._filter_controls is None:
            self._filter_controls = self.province.scripts()["jilin_filter_controls"]
        script = self._filter_controls
        directory = self.province.instance().resolve() / "state" / "jilin_filter_surveys" / plan["dataset"]
        key = request.get("_jilin_filter_proof", request["args"][0])
        if request.get("_jilin_filter_inventory"):
            key += "-inventory"
        marker = directory / (key + ".json")
        if marker.is_file():
            if request.get("_jilin_filter_proof"):
                raise Fault("jilin_filter_survey_already_recorded", "local", unsent=True)
            return
        found = []
        branches = None
        fixed_member_type = None
        async with self.gate.navigation("filter_survey", request):
            if not await self._selected(plan) or await self._frame(request) != frame:
                raise Fault("jilin_report_selection_changed", "local", unsent=True)
            if plan["dataset"] == "JL449" and request.get("_jilin_filter_inventory") and frame == self.page.main_frame:
                await self._diagnose(frame, ATTACHMENT_ENTRY_DIAGNOSTIC_JS, "jilin_attachment_entry_diagnostic",
                                     plan["dataset"], {"path": plan["path"]})
            before = await frame.evaluate(script, {"action": "inventory"})
            if before is None or not await frame.evaluate(script, {"action": "closed"}):
                return
            selectors = [field for field in before if not field["pagination"]]
            branch_plan = request.get("_jilin_filter_branch_plan")
            if request.get("_jilin_filter_inventory") and branch_plan is None and plan["dataset"] in MEMBER_LISTS:
                member_type = self.gate.ready_member_type()
                if fixed_member_filter(plan["dataset"], selectors, member_type) is not None:
                    fixed_member_type = member_type
                    selectors = []
            if branch_plan is not None:
                if ([f"filter_{field['position']}" for field in selectors] != branch_plan["selectors"]
                        or not 2 <= len(selectors) <= 3 or not request.get("_jilin_filter_inventory")):
                    raise Fault("jilin_filter_control_changed", "local", unsent=True)
                branches = await self._survey_filter_branches(frame, request, selectors, [branch_plan["max_paths"]])
            for field in selectors if branches is None else ():
                if field["disabled"] or field["kind"] == "cascader":
                    continue
                await self._check()
                if not await self._selected(plan) or await self._frame(request) != frame:
                    raise Fault("jilin_report_selection_changed", "local", unsent=True)
                position = field["position"]
                read = {"action": "options", "position": position}
                if field["kind"] == "select":
                    found.append({"position": position, "options": await frame.evaluate(script, read)})
                    continue
                if not await frame.evaluate(script, {"action": "open", "position": position, "expected": field}):
                    raise Fault("jilin_filter_control_changed", "local", unsent=True)
                await self.gate.wait_idle()
                await self._check()
                choices = await frame.evaluate(script, read)
                if not choices:
                    await asyncio.sleep(STABILITY_SECONDS)
                    await self.gate.wait_idle()
                    await self._check()
                    choices = await frame.evaluate(script, read)
                if not choices and plan["dataset"] == "JL300":
                    popup = await frame.evaluate(script, {"action": "popup-diagnostic", "position": position})
                    self.gate.record("jilin_filter_popup_diagnostic", dataset=plan["dataset"], position=position,
                                     popup=popup)
                if not await frame.evaluate(script, {"action": "close", "position": position}):
                    raise Fault("jilin_filter_dropdown_not_closed", "local", unsent=True)
                await self.gate.wait_idle()
                await self._wait(lambda: frame.evaluate(script, {"action": "closed"}), "jilin_filter_dropdown_not_closed")
                found.append({"position": position, "options": choices})
            after = await frame.evaluate(script, {"action": "inventory"})
            if branches is None and before != after:
                raise Fault("jilin_filter_model_changed_during_survey", "local", unsent=True)
            if fixed_member_type is not None and self.gate.ready_member_type() != fixed_member_type:
                raise Fault("jilin_filter_model_changed_during_survey", "local", unsent=True)
            if not await self._selected(plan) or await self._frame(request) != frame:
                raise Fault("jilin_report_selection_changed", "local", unsent=True)
        await self._check()
        options_read = sum(bool(row["options"]) for row in found)
        count = len(selectors)
        complete = branches is not None or options_read == count
        menu = ["综合查询", *plan["path"]] if plan["section"] else plan["path"]
        evidence = {"dataset": plan["dataset"], "period": request["args"][0], "attempt": request["_pmos_attempt"],
                    "menu_path": menu, "control_count": count, "complete": complete, "controls": before, "opened": found}
        if branches is not None:
            evidence["branches"] = branches
        if fixed_member_type is not None:
            evidence["fixed_member_type"] = fixed_member_type
        raw = canonical(evidence)
        digest = hashlib.sha256(raw).hexdigest()
        save_bytes(directory / (digest + ".json"), raw)
        if complete or request.get("_jilin_filter_inventory"):
            save_bytes(marker, canonical({"sha256": digest}))
        self.gate.record("jilin_filter_survey", dataset=plan["dataset"], sha256=digest, complete=complete,
                         controls=count, options_read=options_read)

    async def _filter_fields(self, frame, request):
        plan = request["_jilin_navigation"]
        await self._check()
        if not await self._selected(plan) or await self._frame(request) != frame:
            raise Fault("jilin_report_selection_changed", "local", unsent=True)
        return await frame.evaluate(self._filter_controls, {"action": "inventory"}) or ()

    @staticmethod
    def _matching_filters(fields, expected, *, committed=False):
        keys = ("position", "label", "kind")
        return [field for field in fields if not field["pagination"] and not field["disabled"]
                and field["multiple"] is expected["multiple"]
                and field["modelBound"] and all(field[key] == expected[key] for key in keys)
                and (field["placeholder"] == expected["placeholder"]
                     or (committed and field["multiple"] and field["placeholder"] == ""))]

    @staticmethod
    def _filter_value_matches(field, option):
        value = field["nativeValue"]
        if field["multiple"]:
            if not isinstance(value, list) or len(value) != 1:
                return False
            value = value[0]
        return type(value) is type(option["value"]) and value == option["value"]

    async def _filter_choices(self, frame, current):
        script = self._filter_controls
        position = current["position"]
        if current["kind"] == "element":
            if (not await frame.evaluate(script, {"action": "closed"})
                    or not await frame.evaluate(script, {"action": "open", "position": position, "expected": current})):
                raise Fault("jilin_filter_control_changed", "local", unsent=True)
            await self.gate.wait_idle()
            await self._check()
        return await frame.evaluate(script, {"action": "options", "position": position})

    async def _choose_filter(self, frame, request, selection, *, validate_options):
        script = self._filter_controls
        expected, option = selection["field"], selection["option"]
        position = expected["position"]
        matches = self._matching_filters(await self._filter_fields(frame, request), expected)
        if len(matches) != 1:
            raise Fault("jilin_filter_control_changed", "local", unsent=True)
        current = matches[0]
        selected = self._filter_value_matches(current, option)
        multiple = current["multiple"]
        if multiple and not selected and current["nativeValue"] != []:
            raise Fault("jilin_filter_option_not_committed", "local", unsent=True)
        if validate_options or not selected:
            choices = await self._filter_choices(frame, current)

            def choice_keys(entries):
                return sorted(canonical([entry["label"], entry["value"], entry["disabled"]]) for entry in entries)

            if not choices or choice_keys(choices) != choice_keys(selection["options"]):
                raise Fault("jilin_filter_options_changed", "local", unsent=True)
            if (not (multiple and selected) and not await frame.evaluate(
                    script, {"action": "choose", "position": position, "expected": current, "choice": option,
                             "allowMultiple": multiple})):
                raise Fault("jilin_filter_option_unavailable", "local", unsent=True)
            await self.gate.wait_idle()
            if multiple and not await frame.evaluate(script, {"action": "closed"}):
                if not await frame.evaluate(script, {"action": "close", "position": position}):
                    raise Fault("jilin_filter_dropdown_not_closed", "local", unsent=True)
                await self.gate.wait_idle()
            await self._wait(lambda: frame.evaluate(script, {"action": "closed"}), "jilin_filter_dropdown_not_closed")

        async def matched():
            fields = await frame.evaluate(script, {"action": "inventory"})
            return any(self._filter_value_matches(field, option)
                       for field in self._matching_filters(fields or (), expected, committed=True))

        try:
            await self._wait(matched, "jilin_filter_option_not_committed")
        except Fault as fault:
            if fault.code == "jilin_filter_option_not_committed" and multiple:
                fields = await self._filter_fields(frame, request)
                matches = self._matching_filters(fields, expected, committed=True)
                value = matches[0]["nativeValue"] if len(matches) == 1 else None
                self.gate.record("jilin_filter_multiple_selection_diagnostic", position=position,
                                 matched_controls=len(matches), native_type=type(value).__name__,
                                 selections=len(value) if isinstance(value, list) else None)
            raise

    async def _survey_filter_branches(self, frame, request, selectors, remaining_paths):
        from ..production_jilin_filter_coverage import _native_options, option_id

        dataset = request["_jilin_navigation"]["dataset"]
        expected, *downstream = selectors
        matches = self._matching_filters(await self._filter_fields(frame, request), expected)
        if len(matches) != 1 or matches[0]["multiple"] or matches[0]["kind"] not in ("element", "select"):
            raise Fault("jilin_filter_control_changed", "local", unsent=True)
        field = matches[0]
        position = field["position"]
        choices = await self._filter_choices(frame, field)
        if not choices:
            await asyncio.sleep(STABILITY_SECONDS)
            await self.gate.wait_idle()
            choices = await frame.evaluate(self._filter_controls, {"action": "options", "position": position})
        if field["kind"] == "element":
            if not await frame.evaluate(self._filter_controls, {"action": "close", "position": position}):
                raise Fault("jilin_filter_dropdown_not_closed", "local", unsent=True)
            await self._wait(lambda: frame.evaluate(self._filter_controls, {"action": "closed"}),
                             "jilin_filter_dropdown_not_closed")
        try:
            identities = _native_options(dataset, position, choices)
        except ValueError as error:
            raise Fault("jilin_filter_options_unverified", "local", unsent=True) from error
        if len(identities) > remaining_paths[0]:
            raise Fault("jilin_filter_trial_budget_exhausted", "local", unsent=True)
        children = {}
        if downstream:
            for option in choices:
                if option["disabled"]:
                    continue
                await self._choose_filter(frame, request, {"field": field, "option": option, "options": choices},
                                          validate_options=True)
                children[option_id(dataset, position, option)] = await self._survey_filter_branches(
                    frame, request, downstream, remaining_paths)
                current = self._matching_filters(await self._filter_fields(frame, request), field)
                if len(current) != 1 or not self._filter_value_matches(current[0], option):
                    raise Fault("jilin_filter_model_changed_during_survey", "local", unsent=True)
        else:
            remaining_paths[0] -= len(identities)
        return {"field": field, "options": choices, "children": children}

    async def prepare_filters(self, frame, request):
        selection = request.get("_jilin_filter_selection")
        if selection is None:
            await self.survey_filters(frame, request)
            if request.get("_jilin_filter_inventory"):
                raise Fault("jilin_filter_inventory_finished", "local", unsent=True)
            return
        if self._filter_controls is None:
            self._filter_controls = self.province.scripts()["jilin_filter_controls"]
        selections = [selection] if isinstance(selection, dict) else selection
        async with self.gate.navigation("filter_survey", request):
            for item in selections:
                await self._choose_filter(frame, request, item, validate_options=request["args"][1] == 1)
            fields = await self._filter_fields(frame, request)
            if not all(any(self._filter_value_matches(field, item["option"])
                           for field in self._matching_filters(fields, item["field"], committed=True)) for item in selections):
                raise Fault("jilin_filter_option_not_committed", "local", unsent=True)

    async def filter_empty_view(self, spec, request):
        plan = navigation_plan(spec)
        if plan is None or self.gate.closed or self.gate.refusal:
            return None
        native = request["_jilin_filter_selection"]
        selections = [native] if isinstance(native, dict) else native

        async def capture():
            frame = await self._frame(request)
            while frame is not None and not frame.is_detached() and not self.gate.closed and not self.gate.refusal:
                table = await frame.evaluate(FILTER_EMPTY_VIEW_JS)
                if table:
                    fields = await self._filter_fields(frame, {**request, "_jilin_navigation": plan})
                    if all(any(self._filter_value_matches(field, item["option"])
                               for field in self._matching_filters(fields, item["field"], committed=True)) for item in selections):
                        return table
                    return None
                await asyncio.sleep(STABILITY_SECONDS)

        try:
            return await asyncio.wait_for(capture(), timeout=2)
        except (TimeoutError, Fault):
            return None

    async def ensure_frame(self, request):
        from ..production_jilin_attachment import HOME_PREPARE, MARKER

        plan = request.get("_jilin_navigation")
        if plan is None:
            from .ui import ensure_frame
            return await ensure_frame(self.page, request, self.timeout)
        cold = request.get("_jilin_cold_menu_retry") is True
        at_entry = same_route(self.page.url, plan["entry"], self.origin)
        if (cold and at_entry and plan["entry"] == COMPREHENSIVE
                and plan["binding"].get("component") == "operationOrganizationQuery"
                and request.get("_jilin_filter_inventory") is True
                and not request.get("_jilin_filter_branch_plan")):
            target = await self._menu(plan["path"])
            if target["count"] == 1 and target.get("selected") is False:
                cold = False
                self.gate.record("jilin_filter_inventory_reuse_section", dataset=plan["dataset"])
        if cold or not at_entry:
            await self._enter(request, plan, cold=cold)
        await self._check()
        if request.get(HOME_PREPARE) is True:
            if (plan["dataset"] != "JL449" or not request.get(MARKER)
                    or not same_route(self.page.url, COMPREHENSIVE, self.origin)):
                raise Fault("jilin_attachment_home_preparation_unverified", "local", unsent=True)
            await self.inspect_initialized_attachment_home(request, plan)
        await self.page.evaluate(ARM_JS)
        try:
            await self._section(request, plan, **({"force": True} if cold else {}))
            if comprehensive_snapshot_page(request):
                async with self.gate.navigation("leaf", request):
                    if request.get("_jilin_snapshot_resize") is not None:
                        await self._snapshot_resize(plan, request)
                    elif comprehensive_leaf_first_page(request):
                        await self._leaf(plan, request)
                    else:
                        await self._snapshot_next_page(plan, request)
                    await self._wait(lambda: self.gate.comprehensive_leaf_reply(), LEAF_QUERY_MISSING)
                return self.page.main_frame
            selected = await self._selected(plan)
            frame = await self._frame(request)
            if not selected and frame and plan["dataset"] in READINESS_DIAGNOSTICS:
                await self._enter(request, plan, cold=True)
                await self.page.evaluate(ARM_JS)
                await self._section(request, plan, force=True)
                selected = await self._selected(plan)
                frame = await self._frame(request)
            if selected and plan["dataset"] in MEMBER_LISTS and frame:
                selected = bool(await self._view(frame, request, plan))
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
            if not request.get("_jilin_filter_inventory") or request.get("_jilin_filter_branch_plan"):
                await self._setup(frame, view, request, plan)
            if not await self._selected(plan) or await self._frame(request) != frame:
                raise Fault("jilin_report_selection_changed", "local", unsent=True)
            self._prepare_member_size(view, request)
        finally:
            if not self.page.is_closed():
                await self.page.evaluate(DISARM_JS)
        if request.get("_jilin_page_identity") is not None:
            self._prepared_frame = frame
        return frame
