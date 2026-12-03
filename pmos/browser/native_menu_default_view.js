// Read and recheck one active native form without preparing its filters.
({node, phase, entry, origin, opening, marker, expected}, reportFrame) => {
  const visible = el => el?.nodeType === 1 && el.isConnected && el.getClientRects().length > 0 &&
    !el.closest('[hidden],[inert],[aria-hidden="true"]') && getComputedStyle(el).visibility === 'visible';
  const label = value => String(value ?? '').trim().replace(/\s+/g, ' ');
  const text = el => label(el.innerText || el.textContent);
  const onEntry = doc => {
    const here = doc.location;
    const route = new URL(entry, origin);
    return here.origin === origin && here.pathname === route.pathname && here.hash.split('?')[0] === route.hash;
  };
  const vueViews = (doc, visibleOnly) => {
    const views = new Set();
    const visit = vm => {
      if (!vm || views.has(vm) || views.size >= 4000) return;
      views.add(vm);
      for (const child of vm.$children || []) visit(child);
    };
    for (const el of doc.querySelectorAll('*')) visit(el.__vue__?.$root || el.__vue__);
    return views.size < 4000 ? [...views].filter(vm => !vm._isDestroyed && vm.$el?.isConnected &&
      (!visibleOnly || visible(vm.$el))) : [];
  };
  const number = value => Number.isSafeInteger(value) && value > 0 ? value : null;
  const checkedPage = (page, size) => ({page: number(page), size: number(size)});
  const frameElement = window.frameElement;
  const parent = frameElement?.ownerDocument;
  if (!onEntry(parent || document) || (parent && document.location.origin !== origin)) return null;

  let root, component, menuModel, pager;
  if (node.kind === 'report') {
    if (!frameElement || reportFrame({...node, opening: false}, parent) !== frameElement) return null;
    root = document.body;
  } else if (node.kind === 'directory') {
    if (frameElement || !node.component) return null;
    const views = vueViews(document, true);
    const owners = views.filter(vm => vm.$options?.name === node.component);
    if (owners.length !== 1) return null;
    [component] = owners;
    let viewId = component.viewId ?? component.$props?.viewId ?? component.$data?.viewId;
    if (viewId == null || viewId === '') {
      const trees = views.filter(vm => vm.$options?.name === 'chAside').map(vm => vm.$refs?.tree)
        .filter(tree => typeof tree?.getCurrentNode === 'function');
      if (trees.length !== 1) return null;
      viewId = trees[0].getCurrentNode()?.guid;
    }
    if (String(viewId ?? '') !== node.id) return null;
    if (phase === 'configuration') return true;
    const model = component.$data?.queryParam ?? component.queryParam;
    if (model?.data?.menuId !== node.id) return null;
    menuModel = model.data.menuId;
    pager = checkedPage(model.pageInfo?.pageNum, model.pageInfo?.pageSize);
    if (!pager.page || !pager.size) return null;
    root = component.$el;
  } else if (node.kind === 'portal') {
    const doc = parent || document;
    const selected = [...doc.querySelectorAll('[role="tab"][aria-selected="true"]')].filter(visible);
    if (selected.length !== 1 || text(selected[0]) !== label(node.path.at(-1))) return null;
    const tab = selected[0];
    const tabId = tab.dataset.menuId || tab.__vue__?.menuId;
    if (tabId != null && String(tabId) !== node.id) return null;
    const panelId = tab.getAttribute('aria-controls');
    const panels = [...doc.querySelectorAll('[role="tabpanel"]')].filter(visible);
    const panel = panelId ? doc.getElementById(panelId) : panels.length === 1 ? panels[0] : null;
    if (panelId && !visible(panel)) return null;
    // If the portal does not provide a panel relation, require one visible
    // native child frame and a document admitted under this tab's selection.
    const pool = panel || doc;
    const frames = [...pool.querySelectorAll('iframe')].filter(el => !el.id.startsWith('pmos-') &&
      (opening && panel ? el.isConnected : visible(el)));
    if (phase === 'portal_frame') return frames.length === 1 ? frames[0] : null;
    if (frameElement) {
      if (frames.length !== 1 || frames[0] !== frameElement) return null;
      root = document.body;
    } else {
      if (!panel || frames.length) return null;
      root = panel;
    }
    component = tab;
  }
  if (!visible(root)) return null;
  if (phase === 'active') return pager ?? true;

  const key = Symbol.for('pmos.nativeMenu.defaultConditions');
  const saved = document[key];
  const sameMount = saved && saved.marker === marker && saved.root === root && saved.component === component &&
    saved.menuModel === menuModel;

  const pagination = [...root.querySelectorAll('.el-pagination,[aria-label="Pagination"]')].filter(visible);
  if (pagination.length === 1) {
    const bar = pagination[0];
    const vm = vueViews(document, false).find(view => view.$options?.name === 'ElPagination' && view.$el === bar);
    const selected = bar.querySelector('[aria-current="page"],.el-pager .active,.el-pager .is-active');
    const ui = checkedPage(vm?.internalCurrentPage ?? vm?.currentPage ?? Number(selected?.textContent),
      vm?.internalPageSize ?? vm?.pageSize);
    if (pager && (ui.page && ui.page !== pager.page || ui.size && ui.size !== pager.size)) return null;
    pager ??= ui;
  }
  if (phase === 'wire') return !!(sameMount && saved.clicked &&
    saved.snapshot.pager?.page === pager?.page && saved.snapshot.pager?.size === pager?.size);
  if (document.readyState !== 'complete' || [...document.querySelectorAll('.el-loading-mask')].some(visible)) return null;

  const safeValue = (value, array = true) => {
    if (Array.isArray(value) && array && value.length <= 40) return value.map(v => safeValue(v, false));
    if (value instanceof Date && Number.isFinite(value.valueOf())) return value.toISOString();
    if (typeof value === 'string' && value.length <= 200 && !/[\x00-\x1f\x7f]/.test(value)) return value;
    if (Number.isFinite(value) || typeof value === 'boolean') return value;
    return null;
  };
  const filters = [];
  const inputSelector = 'input:not([type="hidden"]):not([type="password"]), select, .el-select';
  for (const el of root.querySelectorAll(inputSelector)) {
    if (!visible(el) || el.closest('.el-pagination,.el-table,table') ||
        (el.tagName === 'INPUT' && el.closest('.el-select'))) continue;
    const editor = el.closest('.el-date-editor');
    const vm = (editor || el).__vue__;
    const title = label(el.closest('.el-form-item')?.querySelector('.el-form-item__label')?.textContent ||
      el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name);
    const kind = editor ? editor.className.match(/el-date-editor--(\w+)/)?.[1] || 'date' :
      el.matches('.el-select') || el.tagName === 'SELECT' ? 'select' : el.type;
    const option = ['select', 'checkbox', 'radio', 'select-one', 'select-multiple'].includes(kind);
    const date = /date|month|week|time|year/i.test(kind) || /日期|时间|月份|年度|date/i.test(title);
    const multiple = el.tagName === 'SELECT' && el.multiple;
    const value = vm?.value ?? (multiple ? [...el.selectedOptions].map(item => item.value) : el.value);
    filters.push({label: title.slice(0, 120), kind, tag: el.tagName, disabled: !!(el.disabled || vm?.disabled),
      readonly: !!el.readOnly, value: option || date ? safeValue(value) : null,
      display: date ? safeValue(el.value) : el.tagName === 'SELECT' ?
        safeValue([...el.selectedOptions].map(item => item.label)) : el.matches('.el-select') ?
          safeValue(el.querySelector('input')?.value) : null,
      option_count: el.tagName === 'SELECT' ? el.options.length :
        option && Array.isArray(vm?.options ?? vm?.cachedOptions) ? (vm.options ?? vm.cachedOptions).length : null,
      checked: kind === 'checkbox' || kind === 'radio' ? el.checked : null});
  }
  const buttons = [...root.querySelectorAll('button,a,[role="button"]')].filter(el =>
    visible(el) && !el.closest('.el-table,table,.el-pagination') && /^(查\s*询|搜索|检索)$/.test(text(el)));
  const usable = el => !el.matches(':disabled,.is-disabled,.is-loading,[disabled]') &&
    !el.closest('[aria-disabled="true"]') && getComputedStyle(el).pointerEvents !== 'none' &&
    (el.tagName !== 'A' || (!el.hasAttribute('download') && !el.hasAttribute('target') &&
      /^(?:#|javascript:void\(0\);?)?$/i.test(el.getAttribute('href') || ''))) &&
    !(el.tagName === 'BUTTON' && el.form && el.type === 'submit');
  const available = buttons.filter(usable);
  const button = available.length === 1 ? available[0] : null;
  if (filters.length > 128 || buttons.length > 32) return null;
  const snapshot = {filters, pager: pager ?? null, pagination_controls: pagination.length,
    query_buttons: buttons.map(el => ({label: text(el), enabled: usable(el)})), query_button: button !== null};
  if (phase === 'snapshot') {
    document[key] = {marker, snapshot, root, component, menuModel, button, clicked: false};
    return snapshot;
  }
  if (phase !== 'click' || !sameMount || saved.clicked || button === null || button !== saved.button ||
      JSON.stringify(snapshot) !== JSON.stringify(expected) || !/^pmosMenuQuery_[0-9a-f]{32}$/.test(marker)) return false;
  saved.clicked = true;
  ({[marker]() { HTMLElement.prototype.click.call(button); }})[marker]();
  return true;
}
